#!/usr/bin/env python3
"""Drive a fleet of split-harness bug-fix tasks.

For each task i in 1..N it creates one Agent Substrate actor (the Hands
sandbox, from the `hands` ActorTemplate) and one Codex harness Job bound to that
actor, waits for the Jobs, and scores each task from the Codex JSONL event
stream: a task passes when the verification pass ran VERIFY_CMD in the sandbox
and the command's own exit code was 0.

  fleet_driver.py run      --tasks 100   # create actors + Jobs, wait, report
  fleet_driver.py verify   --tasks 100   # verification-only Jobs (e.g. after suspend)
  fleet_driver.py suspend  --tasks 100   # suspend every actor (snapshot + release worker)
  fleet_driver.py report   --tasks 100   # re-score existing Jobs
  fleet_driver.py cleanup  --tasks 100   # delete Jobs and actors

Requires kubectl with the kubectl-ate plugin, and envsubst. Standard library only.
"""
import argparse
import concurrent.futures as cf
import json
import os
import subprocess
import sys
import time

BUGS = ["bug-01", "bug-02", "bug-03", "bug-04", "bug-05"]
PROMPT = (
    "The repository in the current directory has a failing pytest suite. "
    "Run the tests, find the bug in the source under src/, fix it without "
    "changing the tests, and re-run the tests until they all pass. "
    "There is no apply_patch tool: to edit a file, run apply_patch through the "
    "shell tool with a heredoc, for example "
    "apply_patch <<'EOF'\\n*** Begin Patch\\n*** Update File: src/x.py\\n@@\\n-old\\n+new\\n*** End Patch\\nEOF"
)
VERIFY_CMD = "pytest -q"
MARKER = "=== split-harness verify ==="


def sh(args, check=True, stdin=None, env=None):
    r = subprocess.run(args, input=stdin, capture_output=True, text=True, env=env)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(args)}: {r.stderr.strip()}")
    return r


def task_id(i):
    return f"{i:03d}"


def render_job(a, i, prompt, job_suffix=""):
    env = dict(os.environ)
    env.update(
        NAMESPACE=a.namespace,
        ATESPACE=a.atespace,
        TASK_ID=task_id(i) + job_suffix,
        ACTOR=f"task-{task_id(i)}",
        TASK_DIR=f"/workspace/{BUGS[(i - 1) % len(BUGS)]}",
        TASK_PROMPT=prompt,
        VERIFY_CMD=VERIFY_CMD,
        HARNESS_IMAGE=a.harness_image,
    )
    with open(a.job_template) as f:
        tmpl = f.read()
    return sh(["envsubst"], stdin=tmpl, env=env).stdout


def create_actor(a, i):
    r = sh(["kubectl", "ate", "create", "actor", f"task-{task_id(i)}",
            "-a", a.atespace, "--template", a.template], check=False)
    if r.returncode != 0 and "already exists" not in (r.stderr + r.stdout).lower():
        raise RuntimeError(r.stderr.strip())


def apply_job(a, i, prompt, suffix):
    sh(["kubectl", "apply", "-n", a.namespace, "-f", "-"], stdin=render_job(a, i, prompt, suffix))


def suspend_actor(a, job):
    # codex-<id> or codex-<id>-verify -> task-<id>
    tid = job.split("-")[1]
    sh(["kubectl", "ate", "suspend", "actor", f"task-{tid}", "-a", a.atespace], check=False)


def wait_jobs(a, names, timeout):
    """Wait for Jobs; suspend each task's actor as soon as its Job finishes.

    An actor keeps its worker while RUNNING. Suspending it snapshots the
    repository and the exec-server process and returns the worker to the pool,
    so the pool only needs to cover concurrently active tasks.
    """
    deadline = time.time() + timeout
    pending = set(names)
    with cf.ThreadPoolExecutor(8) as ex:
        while pending and time.time() < deadline:
            out = sh(["kubectl", "get", "jobs", "-n", a.namespace, "-l", "app=codex-harness",
                      "-o", "json"]).stdout
            for j in json.loads(out)["items"]:
                n = j["metadata"]["name"]
                st = j.get("status", {})
                if n in pending and (st.get("succeeded") or st.get("failed")):
                    pending.discard(n)
                    if a.suspend_after:
                        ex.submit(suspend_actor, a, n)
            print(f"  jobs finished: {len(names) - len(pending)}/{len(names)}", flush=True)
            if pending:
                time.sleep(15)
    return pending


def score(a, job):
    logs = sh(["kubectl", "logs", "-n", a.namespace, f"job/{job}", "-c", "codex"], check=False).stdout
    phase, usage, verified, commands = "task", [], None, 0
    for line in logs.splitlines():
        if line.strip() == MARKER:
            phase = "verify"
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") == "turn.completed":
            usage.append(e.get("usage") or {})
        item = e.get("item") or {}
        if e.get("type") == "item.completed" and item.get("type") == "command_execution":
            if phase == "task":
                commands += 1
            elif VERIFY_CMD in (item.get("command") or "") and verified is None:
                # Score the first run only: the verification session must not
                # get credit for edits it makes after seeing a failure.
                verified = item.get("exit_code")
    return {"job": job, "passed": verified == 0, "verify_exit": verified,
            "task_commands": commands, "usage": usage}


def report(a, jobs):
    with cf.ThreadPoolExecutor(16) as ex:
        results = list(ex.map(lambda j: score(a, j), jobs))
    passed = sum(r["passed"] for r in results)
    inp = sum(u.get("input_tokens", 0) for r in results for u in r["usage"])
    cached = sum(u.get("cached_input_tokens", 0) for r in results for u in r["usage"])
    out = sum(u.get("output_tokens", 0) for r in results for u in r["usage"])
    print(f"tasks passed: {passed}/{len(results)}")
    print(f"input tokens: {inp}  cached (prefix-cache hits reported by the model server): "
          f"{cached} ({100 * cached / max(inp, 1):.1f}%)  output tokens: {out}")
    for r in results:
        if not r["passed"]:
            print(f"  FAILED {r['job']}: verify exit={r['verify_exit']} task commands={r['task_commands']}")
    return passed == len(results)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["run", "verify", "suspend", "report", "cleanup"])
    p.add_argument("--tasks", type=int, default=100)
    p.add_argument("--namespace", default=os.environ.get("NAMESPACE", "llm-d-split-harness"))
    p.add_argument("--atespace", default=os.environ.get("ATESPACE", "split-harness"))
    p.add_argument("--template", default="hands")
    p.add_argument("--harness-image", default=os.environ.get("HARNESS_IMAGE", ""))
    p.add_argument("--job-template", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "manifests", "harness-job.yaml.tmpl"))
    p.add_argument("--concurrency", type=int, default=32)
    p.add_argument("--timeout", type=int, default=3600)
    p.add_argument("--no-suspend-after", dest="suspend_after", action="store_false",
                   help="keep each actor RUNNING after its Job finishes")
    a = p.parse_args()
    ids = range(1, a.tasks + 1)

    if a.action in ("run", "verify") and not a.harness_image:
        sys.exit("--harness-image (or HARNESS_IMAGE) is required")

    if a.action == "run":
        with cf.ThreadPoolExecutor(a.concurrency) as ex:
            list(ex.map(lambda i: create_actor(a, i), ids))
            list(ex.map(lambda i: apply_job(a, i, PROMPT, ""), ids))
        jobs = [f"codex-{task_id(i)}" for i in ids]
    elif a.action == "verify":
        with cf.ThreadPoolExecutor(a.concurrency) as ex:
            list(ex.map(lambda i: apply_job(a, i, "", "-verify"), ids))
        jobs = [f"codex-{task_id(i)}-verify" for i in ids]
    elif a.action == "suspend":
        with cf.ThreadPoolExecutor(a.concurrency) as ex:
            list(ex.map(lambda i: sh(["kubectl", "ate", "suspend", "actor", f"task-{task_id(i)}",
                                      "-a", a.atespace], check=False), ids))
        out = sh(["kubectl", "ate", "get", "actors", "-a", a.atespace]).stdout
        print(f"suspended actors: {out.count('ACTOR_STATE_SUSPENDED')}/{a.tasks}")
        return
    elif a.action == "cleanup":
        sh(["kubectl", "delete", "jobs", "-n", a.namespace, "-l", "app=codex-harness",
            "--ignore-not-found"], check=False)
        with cf.ThreadPoolExecutor(a.concurrency) as ex:
            list(ex.map(lambda i: sh(["kubectl", "ate", "delete", "actor", f"task-{task_id(i)}",
                                      "-a", a.atespace], check=False), ids))
        return
    else:
        jobs = [f"codex-{task_id(i)}" for i in ids]

    if a.action != "report":
        left = wait_jobs(a, jobs, a.timeout)
        if left:
            print(f"timed out waiting for {len(left)} jobs")
    sys.exit(0 if report(a, jobs) else 1)


if __name__ == "__main__":
    main()
