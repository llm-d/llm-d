#!/usr/bin/env python3
"""Exercise a host-only prefix through the router from inside the cluster."""

import json
import os
import random
import re
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen


MODEL = os.environ["MODEL"]
PODS = os.environ["POD_IPS"].split()
ROUTER = os.environ["ROUTER_IP"]
if len(PODS) != 2:
    sys.exit(f"Expected exactly two model-server pod IPs, got {PODS}")


def request(url, data=None):
    body = json.dumps(data).encode() if data is not None else None
    headers = {"Content-Type": "application/json"} if body else {}
    try:
        with urlopen(Request(url, data=body, headers=headers), timeout=180) as res:
            return res.read().decode()
    except HTTPError as exc:
        raise RuntimeError(f"{url}: HTTP {exc.code}: {exc.read().decode()}") from exc


def complete(ip, prompt):
    result = json.loads(request(f"http://{ip}/v1/completions", {
        "model": MODEL, "prompt": prompt, "max_tokens": 1, "temperature": 0,
    }))
    if not result.get("choices"):
        raise RuntimeError(f"No completion returned: {result}")


def host_tokens(ip):
    metrics = request(f"http://{ip}:8000/metrics")
    values = []
    for line in metrics.splitlines():
        if re.match(r"sglang[:_]cached_tokens_total\{", line) and 'cache_source="host"' in line:
            values.append(float(line.split()[-1]))
    # Prometheus creates a host-labelled series on the first host hit; before
    # that an absent series means zero, not that metrics are unavailable.
    if not values and not re.search(r"^# HELP sglang[:_]cached_tokens_total\b", metrics, re.M):
        raise RuntimeError(f"{ip} does not expose cached_tokens_total")
    return sum(values)


def prompt(seed):
    # Distinct prefixes do not share their first cache page. Reproducible random
    # numbers make each pressure prompt long without depending on an external dataset.
    rng = random.Random(seed)
    return " ".join(str(rng.randrange(10**8, 10**9)) for _ in range(200))


target = PODS[0]
prefix = prompt(0)
print(f"Priming {target} directly", flush=True)
complete(f"{target}:8000", prefix)
print("Applying distinct prefixes to the same pod to evict the target from GPU", flush=True)
for seed in range(1, 13):
    complete(f"{target}:8000", prompt(seed))
    print(f"  pressure request {seed}/12", flush=True)

# Wait for asynchronous host backups and KV event delivery. A successful host
# metric delta, rather than this delay alone, is the offload proof.
time.sleep(5)
before = {ip: host_tokens(ip) for ip in PODS}
print(f"Host-hit tokens before routed request: {before}", flush=True)
complete(ROUTER, prefix)
time.sleep(3)
after = {ip: host_tokens(ip) for ip in PODS}
deltas = {ip: after[ip] - before[ip] for ip in PODS}
print(f"Host-hit token deltas: {deltas}", flush=True)
if deltas[target] <= 0:
    sys.exit("FAIL: the target pod reported no host hit. Check GPU eviction, host capacity, events, and routing.")
if any(deltas[ip] > 0 for ip in PODS[1:]):
    sys.exit("FAIL: another pod also reported host hits; rerun without concurrent traffic.")
print("PASS: the routed request produced a host hit on the pod holding the prefix.")
