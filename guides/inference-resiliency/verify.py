# Copyright 2026 The llm-d Authors.
# SPDX-License-Identifier: Apache-2.0
"""Check both replicas through the router. With --fail-worker, stop one worker and check the repair."""

import argparse
import collections
import concurrent.futures
import contextlib
import json
import os
import re
import select
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

KUBECTL = ["kubectl", "--context", os.environ["CTX"], "-n", os.environ["NAMESPACE"]]
GROUP, DAMAGED, HEALTHY = "iro-qwen", "iro-qwen-0", "iro-qwen-1"
ROUTER = "service/inference-resiliency-epp"
MODEL = "Qwen/Qwen3-30B-A3B"
# IRO allows up to 18 minutes each to drop the worker, replace its Pod and add the new one.
TIMEOUT = 55 * 60
BLOCKED_LIMIT = 5 * 60

# Runs inside the worker. IRO's launcher is PID 1 and must survive. IRO treats the
# worker as dead only when vLLM and everything it started are gone.
KILL = """
import os, signal
procs = {}
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        ppid, group = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[1:3]
        procs[int(pid)] = int(ppid), int(group), open(f"/proc/{pid}/cmdline").read()
    except OSError:
        pass
vllm = [p for p, (ppid, group, cmd) in procs.items() if ppid == 1 and group == p and "vllm" in cmd]
if "launcher.py" not in procs[1][2] or len(vllm) != 1:
    raise SystemExit("unexpected processes in the engine container, nothing was stopped")
tree = {1}
while more := {p for p, (ppid, _, _) in procs.items() if ppid in tree} - tree:
    tree |= more
for pid in tree - {1}:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
"""


def fail(message):
    raise SystemExit(f"FAIL  {message}")


def replica(group, name):
    rows = group.get("status", {}).get("replicas", [])
    return next((row for row in rows if row["leaderPodName"] == name), {})


def condition(obj, kind):
    return next(
        (c for c in obj.get("conditions", []) if c["type"] == kind),
        {"status": "", "reason": "no status"},
    )


def true(obj, kind):
    return condition(obj, kind)["status"] == "True"


def members(row):
    """Who serves each slot. IRO's launcher starts vLLM once, so the same launcher means the same process."""
    return {
        m["slot"]: (
            m["pod"]["uid"],
            m["containerID"],
            m.get("restartCount", 0),
            m.get("launcherID"),
        )
        for m in row.get("admitted", [])
    }


def serving(row, slots):
    return (
        true(row, "Available")
        and bool(row.get("routeID"))
        and set(members(row)) == set(slots)
    )


def ready(group):
    return true(group.get("status", {}), "FullCapacity") and all(
        serving(replica(group, name), range(4)) for name in (DAMAGED, HEALTHY)
    )


def describe(group):
    for name in (DAMAGED, HEALTHY):
        row = replica(group, name)
        blocked, action = (
            condition(row, "Blocked"),
            row.get("pendingAction", {}).get("kind", "none"),
        )
        print(f"      {name}: {len(members(row))} workers, action={action}")
        print(f"      {name}: blocked={blocked['status']} reason={blocked['reason']}")


@contextlib.contextmanager
def running(*args):
    process = subprocess.Popen([*KUBECTL, *args], stdout=subprocess.PIPE)
    try:
        yield process
    finally:
        process.kill()
        process.wait()


def watch(deadline):
    """Yield every EngineGroup update, or the last one again each second. A poll could miss a short stage."""
    group, decoder = {}, json.JSONDecoder()
    while time.monotonic() < deadline:
        with running("get", "enginegroup", GROUP, "-o", "json", "--watch") as process:
            buffer = b""
            while time.monotonic() < deadline:
                if select.select([process.stdout], [], [], 1)[0]:
                    data = os.read(process.stdout.fileno(), 1 << 16)
                    if not data:
                        break
                    buffer += data
                    # kubectl prints one JSON object after another.
                    while buffer.strip():
                        try:
                            text = buffer.decode().lstrip()
                            group, end = decoder.raw_decode(text)
                        except ValueError:
                            break
                        buffer = text[end:].encode()
                        yield group
                elif group:
                    yield group
        print("      The status watch ended, reconnecting.")
        time.sleep(1)


@contextlib.contextmanager
def router():
    with running("port-forward", ROUTER, ":80") as process:
        ready_line = process.stdout.readline().decode()
        port = re.search(r"127\.0\.0\.1:(\d+)", ready_line)
        if not port:
            fail("could not open a port-forward to the router")
        threading.Thread(target=process.stdout.read, daemon=True).start()
        yield f"http://127.0.0.1:{port[1]}/v1/completions"
        if process.poll() is not None:
            fail("the port-forward stopped, so the request results are incomplete")


def ask(url):
    """Send one short request. Return when it started, the Pod that answered and any error."""
    started = time.monotonic()
    body = json.dumps(
        {"model": MODEL, "prompt": "The capital of France is", "max_tokens": 8}
    ).encode()
    request = urllib.request.Request(url, body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            if not json.load(response)["choices"]:
                return started, None, "empty reply"
            return started, response.headers["X-Iro-Pod-Uid"], None
    except urllib.error.HTTPError as error:
        return started, None, f"HTTP {error.code}"
    except (OSError, ValueError, KeyError) as error:
        return started, None, type(error).__name__


def owners(group):
    return {
        m[0]: name
        for name in (DAMAGED, HEALTHY)
        for m in members(replica(group, name)).values()
    }


def wait_ready():
    group = {}
    for group in watch(time.monotonic() + 60):
        if ready(group):
            return group
    describe(group)
    fail("both replicas must serve on four workers first")


def check_requests():
    group = wait_ready()
    with router() as url, concurrent.futures.ThreadPoolExecutor(4) as pool:
        results = list(pool.map(ask, [url] * 24))
    errors = [error for _, _, error in results if error]
    if errors:
        fail(
            f"{len(errors)} of {len(results)} requests failed: {', '.join(sorted(set(errors)))}"
        )
    names = owners(group)
    if unknown := {uid for _, uid, _ in results} - set(names):
        fail(f"replies came from Pods IRO has not admitted: {unknown}")
    counts = collections.Counter(names[uid] for _, uid, _ in results)
    print(
        f"All {len(results)} requests were answered: "
        + ", ".join(f"{name} {counts[name]}" for name in (DAMAGED, HEALTHY))
    )


def repair(before):
    """Follow the repair. Return its stages with their times, the last status and problems on replica 1."""
    steady, stages, problems, names, group = (
        replica(before, HEALTHY),
        {},
        set(),
        owners(before),
        before,
    )
    old, blocked_since, start = (
        members(replica(before, DAMAGED)),
        None,
        time.monotonic(),
    )

    def stage(key, text):
        if key not in stages:
            stages[key] = time.monotonic()
            print(f"{stages[key] - start:5.0f}s  {text}", flush=True)

    for group in watch(start + TIMEOUT):
        row, other = replica(group, DAMAGED), replica(group, HEALTHY)
        names |= owners(group)
        if other.get("routeID") != steady["routeID"]:
            problems.add("its route changed")
        if members(other) != members(steady):
            problems.add("its workers changed")
        if condition(other, "Available")["status"] == "False":
            problems.add("it stopped serving")
        if row.get("faulted") or not true(row, "Available"):
            stage("fault", "IRO saw the fault")
        if serving(row, range(3)):
            stage("three", f"{DAMAGED} serves on three workers")
            if {s: old[s] for s in range(3)} != members(row):
                fail(f"a healthy worker of {DAMAGED} was replaced")
        if "three" in stages and row.get("pendingAction", {}).get("kind") == "ScaleUp":
            stage("joining", "The replacement is joining")
        if ready(group) and members(row)[3][0] != old[3][0]:
            stage("four", f"{DAMAGED} serves on four workers")
            return stages, group, problems, names
        blocked_since = (
            (blocked_since or time.monotonic()) if true(row, "Blocked") else None
        )
        if blocked_since and time.monotonic() - blocked_since > BLOCKED_LIMIT:
            break
    describe(group)
    fail("IRO is blocked" if blocked_since else "the repair did not finish in time")


def fail_worker():
    before = wait_ready()
    results, sent, stop = [], [], threading.Event()

    def background(target):
        # Daemon threads, so Ctrl-C doesn't wait for a request that hangs.
        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread

    def traffic():
        while not stop.wait(0.5):
            sent.append(background(lambda: results.append(ask(url))))

    with router() as url:
        sender = background(traffic)
        time.sleep(5)
        command = [
            *KUBECTL,
            "exec",
            "-i",
            f"{DAMAGED}-3",
            "-c",
            "engine",
            "--",
            "python3",
            "-",
        ]
        killed = time.monotonic()
        if subprocess.run(command, input=KILL.encode(), check=False).returncode:
            fail("could not stop the worker")
        print(f"   0s  Stopped vLLM on {DAMAGED}-3", flush=True)
        stages, after, problems, names = repair(before)
        time.sleep(5)
        stop.set()
        for thread in [sender, *sent]:
            thread.join()

    old, new = members(replica(before, DAMAGED)), members(replica(after, DAMAGED))
    during = [
        names.get(uid)
        for start, uid, error in results
        if not error and killed <= start <= stages["four"]
    ]
    checks = [
        (
            f"{HEALTHY} kept its route and its workers"
            + "".join(f", but {p}" for p in sorted(problems)),
            not problems,
        ),
        (
            f"{HEALTHY} answered {during.count(HEALTHY)} requests during the repair",
            HEALTHY in during,
        ),
        (
            f"{DAMAGED} served on three workers before the replacement joined",
            "three" in stages,
        ),
        (
            "The three healthy workers were never restarted",
            all(old[s] == new[s] for s in range(3)),
        ),
    ]
    print()
    for text, passed in checks:
        print(f"{'ok  ' if passed else 'FAIL'}  {text}")
    errors = sorted((start - killed, error) for start, _, error in results if error)
    print(f"\n{len(results) - len(errors)} requests answered, {len(errors)} failed")
    if errors:
        kinds = ", ".join(
            f"{count}x {kind}"
            for kind, count in collections.Counter(e for _, e in errors).items()
        )
        print(
            f"Failures started between {errors[0][0]:.0f}s and {errors[-1][0]:.0f}s: {kinds}"
        )
    if not all(passed for _, passed in checks):
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fail-worker",
        action="store_true",
        help=f"stop vLLM on {DAMAGED}-3 and check the repair",
    )
    try:
        fail_worker() if parser.parse_args().fail_worker else check_requests()
    except KeyboardInterrupt:
        sys.exit(130)
