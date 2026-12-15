# Copyright 2026 The llm-d Authors.
# SPDX-License-Identifier: Apache-2.0
"""Check routing, worker identity and IRO incident history in a dedicated test group."""

import argparse
import json
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

PODS = ["iro-qwen-0", "iro-qwen-0-1", "iro-qwen-0-2", "iro-qwen-0-3"]
REQUESTS = 32
SHARED = os.getenv("LAYOUT", "distributed") == "shared"
if SHARED:
    PODS = PODS[:1]
ALL = set(range(4))


def kube(*args, stdin=None):
    cmd = [
        "kubectl",
        "--kubeconfig",
        os.environ["KUBECONFIG"],
        "--context",
        os.environ["CTX"],
        "-n",
        os.environ["NAMESPACE"],
        "--request-timeout=150s",
        *args,
    ]
    try:
        return subprocess.run(
            cmd, input=stdin, text=True, check=True, stdout=subprocess.PIPE
        ).stdout
    except subprocess.CalledProcessError:
        sys.exit(
            f"kubectl {args[0]} failed. Check the error above and the current Pod state."
        )


def snapshot():
    data = kube(
        "get", "pods", "-l", "llm-d.ai/guide=inference-resiliency", "-o", "json"
    )
    pods = {p["metadata"]["name"]: p for p in json.loads(data)["items"]}
    if not set(pods).issubset(PODS):
        sys.exit("Unexpected Pods in the guide namespace.")
    identity, ports = {}, set()
    for i, name in enumerate(PODS):
        if name not in pods:
            continue
        meta, status = pods[name]["metadata"], pods[name]["status"]
        labels = meta["labels"]
        if labels.get("leaderworkerset.sigs.k8s.io/name") != "iro-qwen" or labels.get(
            "leaderworkerset.sigs.k8s.io/worker-index"
        ) != str(i):
            sys.exit(f"Unexpected Pod {name}.")
        c = next(
            (x for x in status.get("containerStatuses", []) if x["name"] == "vllm"),
            None,
        )
        if (
            meta.get("deletionTimestamp")
            or not c
            or "running" not in c["state"]
            or not status.get("podIP")
        ):
            continue
        identity[i] = (
            meta["uid"],
            c["containerID"],
            c["restartCount"],
            status["podIP"],
        )
        active = meta.get("annotations", {}).get("llm-d.ai/active-ports", "").split(",")
        for r in ALL if SHARED else [i]:
            if str(port(r)) in active:
                ports.add(r)
    return identity, ports


def port(rank):
    return 8000 + rank if SHARED else 8000


def client(action, pods, index=0):
    return kube(
        "exec",
        "-i",
        PODS[index],
        "-c",
        "vllm",
        "--",
        "python3",
        "-",
        action,
        pods[index][0],
        str(REQUESTS),
        pods[0][3],
        stdin=Path(__file__).with_name("client.py").read_text(),
    ).strip()


def journal():
    raw = kube("get", "configmap/iro-qwen-ft-state", "--ignore-not-found", "-o", "json")
    return json.loads(json.loads(raw)["data"]["state.json"]) if raw else {}


def workers(pods):
    starts = {}
    for i in pods:
        starts.update(json.loads(client("identity", pods, i)))
    if set(starts) != {"0", "1", "2", "3"}:
        sys.exit("Expected four GPU workers.")
    return starts


def group_ready(state):
    return (
        state.get("phase") == "serving"
        and not any(state.get(k) for k in ("incident", "reconfig", "verifying"))
        and list(state.get("members", {}).values()).count("admitted") == 4
    )


def check_incident(record, failed):
    changes = record.get("reconfigs", [])
    if record.get("outcome") != "Recovered" or not record.get("serving_restored"):
        sys.exit(f"Expected recovery, saw {record.get('outcome')}. Check the IRO logs.")

    def ranks(ids):
        return [item.split("@")[0].split(".")[0] for item in ids or []]

    steps = [
        (ranks(c["reconfig"].get("Remove")), ranks(c["reconfig"].get("Add")))
        for c in changes
    ]
    expected = [(["dp3"], []), ([], ["dp3"])] if failed else [([], [])]
    if steps != expected or any(c["progress"]["State"] != "Succeeded" for c in changes):
        sys.exit(f"Unexpected recovery steps: {steps}")
    if failed and (
        record.get("target_members") != 4 or not record.get("capacity_restored")
    ):
        sys.exit("Full capacity was not verified.")


def wait_for_group(original=None, previous=None, failed=False, bootstrap=False):
    deadline = time.monotonic() + 3000
    last = None
    sampled = False
    while time.monotonic() < deadline:
        pods, ports = snapshot()
        state = journal()
        full = len(pods) == len(PODS)
        if bootstrap and full:
            if (
                state.get("members")
                or state.get("incident")
                or state.get("last_incident")
            ):
                sys.exit("Bootstrap is only for a new group.")
            for i in pods:
                client("bootstrap", pods, i)
            bootstrap = False
        incident = state.get("incident") or {}
        record = state.get("last_incident") or {}
        view = (state.get("phase"), sorted(ports), incident.get("serving_restored"))
        if view != last:
            print("Phase, active ranks, service restored:", *view, flush=True)
            last = view
        if original is not None:
            for i, identity in original.items():
                if failed and not SHARED and i == 3:
                    continue
                if pods.get(i) != identity:
                    sys.exit(f"Survivor Pod {i} changed or stopped.")
            if (
                failed
                and not sampled
                and incident.get("serving_restored")
                and ports == {0, 1, 2}
            ):
                print("Checking traffic at reduced capacity.", flush=True)
                batch(original, ports)
                sampled = True
            if not record or record["id"] == previous:
                time.sleep(2)
                continue
            check_incident(record, failed)
            if failed and not sampled:
                print(
                    "Missed the three-rank window. Only the journal confirms reduced service."
                )
        if full and ports == ALL and group_ready(state):
            return pods, record
        time.sleep(2)
    sys.exit("Timed out. Check the launcher, active ports and incident log.")


def access_log():
    raw = kube(
        "logs", "deployment/inference-resiliency-epp", "-c", "envoy-proxy", "--tail=-1"
    )
    rows = [json.loads(line) for line in raw.splitlines() if line.startswith("{")]
    return [row for row in rows if row.get("method") == "POST"]


def count_routes(rows, original, live):
    ranks = {}
    for rank in ALL:
        ip = original[0 if SHARED else rank][3]
        host = f"[{ip}]" if ":" in ip else ip
        ranks[f"{host}:{port(rank)}"] = rank
    counts = Counter()
    if len(rows) != REQUESTS:
        sys.exit(
            f"Expected {REQUESTS} requests, found {len(rows)}. Run the test without other traffic."
        )
    for row in rows:
        rank = ranks.get(row.get("upstream"))
        if (
            str(row.get("status")) != "200"
            or row.get("cluster") != "original_destination_cluster"
        ):
            sys.exit(
                "A request failed or bypassed the endpoint picker. Check the router logs."
            )
        if rank not in live:
            sys.exit("The router sent a request to an unexpected endpoint.")
        counts[rank] += 1
    print("  ".join(f"dp{i}={counts[i]}" for i in sorted(ALL)), flush=True)
    if set(counts) != live:
        sys.exit(
            "A ready rank received no requests. Check the router and repeat the batch."
        )
    return counts


def wait_for_log(before, expected):
    for _ in range(20):
        rows = access_log()
        if rows[: len(before)] != before:
            sys.exit(
                "The router log changed during the test. Repeat in an idle namespace."
            )
        received = len(rows) - len(before)
        if received == expected:
            return rows
        if received > expected:
            sys.exit("The router logged extra requests. Use an idle namespace.")
        time.sleep(1)
    sys.exit(f"Expected {expected} new router log entries, found {received}.")


def batch(pods, live=ALL):
    before = access_log()
    client("batch", pods)
    after = wait_for_log(before, REQUESTS)
    count_routes(after[len(before) :], pods, live)
    observed, ports = snapshot()
    if ports != live or any(pods[i] != observed.get(i) for i in pods if i in live):
        sys.exit("Group changed during the batch.")
    return after


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    options = parser.add_mutually_exclusive_group()
    for option in ("bootstrap", "stall", "fail-dp3"):
        options.add_argument("--" + option, action="store_true")
    args = parser.parse_args()
    for key in ("KUBECONFIG", "CTX", "NAMESPACE", "NS_UID"):
        if not os.getenv(key):
            sys.exit(f"Set {key} in the test shell.")
    uid = kube(
        "get", "namespace", os.environ["NAMESPACE"], "-o", "jsonpath={.metadata.uid}"
    )
    if uid != os.environ["NS_UID"]:
        sys.exit("The test namespace changed.")
    if os.getenv("LAYOUT", "distributed") not in ("distributed", "shared"):
        sys.exit("Choose distributed or shared.")
    pods, prior = wait_for_group(bootstrap=args.bootstrap)
    starts = workers(pods)
    before = batch(pods)
    if not (args.stall or args.fail_dp3):
        return
    if not group_ready(journal()):
        sys.exit("Group is no longer ready.")
    print(
        client("stall" if args.stall else "fail-dp3", pods, 0 if SHARED else 3),
        flush=True,
    )
    wait_for_log(before, 1)
    current, record = wait_for_group(pods, prior.get("id"), args.fail_dp3)
    if args.fail_dp3 and not SHARED and pods[3][0] == current[3][0]:
        sys.exit("Expected a new worker Pod UID.")
    changed = {k for k, v in workers(current).items() if starts[k] != v}
    if changed != ({"3"} if args.fail_dp3 else set()):
        sys.exit(f"Unexpected GPU worker changes: {changed}")
    print("Service restored:", record["serving_restored"])
    if args.fail_dp3:
        print("Capacity restored:", record["capacity_restored"])
    batch(current)


if __name__ == "__main__":
    main()
