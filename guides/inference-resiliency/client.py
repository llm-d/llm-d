# Copyright 2026 The llm-d Authors.
# SPDX-License-Identifier: Apache-2.0
"""Send test traffic from a model Pod. Called by verify.py through kubectl exec."""

import json
import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil
import requests

HEADERS = {"Authorization": "Bearer " + Path("/auth/token").read_text().strip()}
URL = "http://inference-resiliency-epp/v1/completions"
BODY = {
    "model": os.environ["MODEL"],
    "prompt": "The capital of France is",
    "temperature": 0,
    "max_tokens": 8,
    "ignore_eos": True,
}


def complete(_):
    body = dict(BODY, prompt=f"{uuid.uuid4()} {BODY['prompt']}")
    response = requests.post(URL, headers=HEADERS, json=body, timeout=30)
    response.raise_for_status()
    reply = response.json()
    choice = reply["choices"][0]
    if (
        not choice["text"]
        or choice["finish_reason"] != "length"
        or reply["usage"]["completion_tokens"] != 8
    ):
        sys.exit("The router did not return eight tokens.")


def process(name):
    matches = [
        p
        for p in psutil.process_iter(["cmdline"])
        if (p.info["cmdline"] or [])[:1] == [name]
    ]
    if len(matches) != 1:
        sys.exit(f"Expected one {name} process. Found {len(matches)}.")
    return matches[0]


def bootstrap():
    for rank in ranks:
        payload = {
            "initial": True,
            "request_id": "initial",
            "pod_uid": uid,
            "master_ip": sys.argv[4],
            "rpc_port": 13345,
        }
        for _ in range(90):
            try:
                result = requests.post(
                    f"http://127.0.0.1:9256/ranks/{rank}",
                    headers=HEADERS,
                    json=payload,
                    timeout=5,
                )
                result.raise_for_status()
                if result.status_code != 202:
                    sys.exit("Launcher did not accept initial request.")
                break
            except requests.ConnectionError:
                time.sleep(2)
        else:
            sys.exit("Launcher did not start.")


def inject():
    if 3 not in ranks:
        sys.exit("Wrong Pod for dp3.")
    stall = action == "stall"
    target = process("VLLM::EngineCore_DP3" if stall else "VLLM::Worker_DP3_EP3")
    body = dict(BODY, stream=True, max_tokens=128)
    with requests.post(
        URL, headers=HEADERS, json=body, stream=True, timeout=15
    ) as reply:
        reply.raise_for_status()
        for line in reply.iter_lines(chunk_size=1):
            if line.startswith(b"data: ") and line != b"data: [DONE]":
                choices = json.loads(line[6:])["choices"]
                if (
                    choices
                    and choices[0].get("text")
                    and choices[0].get("finish_reason") is None
                ):
                    if stall:
                        # Keep the stream open past the 30-second collective timeout.
                        try:
                            target.suspend()
                            time.sleep(40)
                        finally:
                            target.resume()
                        print("Resumed dp3 after a 40-second stall.")
                        return
                    target.kill()
                    print(
                        "Stopped the dp3 worker while the router was streaming a reply."
                    )
                    return
    sys.exit("The router did not stream a token. No signal sent.")


if __name__ == "__main__":
    action, uid, count = sys.argv[1:4]
    if os.environ["POD_UID"] != uid:
        sys.exit("The Pod changed before the test.")
    size = int(os.environ["RANKS_PER_POD"])
    start = int(os.environ["LWS_WORKER_INDEX"]) * size
    ranks = range(start, start + size)
    if action == "bootstrap":
        bootstrap()
    elif action == "identity":
        print(
            json.dumps(
                {
                    rank: process(f"VLLM::Worker_DP{rank}_EP{rank}").create_time()
                    for rank in ranks
                }
            )
        )
    elif action == "batch":
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(complete, range(int(count))))
    elif action in ("stall", "fail-dp3"):
        inject()
    else:
        sys.exit("Unknown action.")
