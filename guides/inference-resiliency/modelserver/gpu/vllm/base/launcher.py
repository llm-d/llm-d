# Copyright 2026 The llm-d Authors.
# SPDX-License-Identifier: Apache-2.0
"""Launch the externally managed vLLM ranks of one test Pod and restart one of them in place."""

import hmac
import ipaddress
import json
import os
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UID = os.environ["POD_UID"]
PER_POD = int(os.environ.get("RANKS_PER_POD", "1"))
FIRST = int(os.environ["LWS_WORKER_INDEX"]) * PER_POD
SIZE = int(os.environ["DP_SIZE"])
KEY = Path("/auth/token").read_text().strip()
LISTEN_ADDRESS = "0.0.0.0"  # The Pod serves peers and the loopback bootstrap.
if not KEY:
    raise ValueError("launcher requires a nonempty API key")


class Rank:
    """One rank. A restart moves it to the next generation, which IRO admits as a new member."""

    def __init__(self, number):
        self.number = number
        self.lock = threading.Lock()
        self.process = None
        self.request = None
        self.generation = 0


RANKS = {FIRST + local: Rank(FIRST + local) for local in range(PER_POD)}


def launch(rank, request):
    if request["pod_uid"] != UID:
        raise ValueError("wrong Pod UID")
    if rank.request is not None:
        if request == rank.request:
            return
        raise ValueError("rank already launched")
    if not isinstance(request["request_id"], str) or not request["request_id"]:
        raise ValueError("invalid request ID")
    if type(request["rpc_port"]) is not int or not 1 <= request["rpc_port"] <= 65535:
        raise ValueError("invalid launch request")
    master = str(ipaddress.ip_address(request["master_ip"]))
    env = {**os.environ, "VLLM_API_KEY": KEY}
    local = rank.number - FIRST
    if PER_POD > 1:
        env["CUDA_VISIBLE_DEVICES"] = str(local)
        # The EPLB NIXL agent keeps UCX CUDA IPC mappings of a dead peer after scale-down, which holds about
        # 15 GiB of its GPU, and the restarted rank cannot start. Without the cache the memory is freed when the
        # rank exits. Remove this once vLLM closes the agent on scale-down.
        env.setdefault("UCX_CUDA_IPC_CACHE", "n")
    if not request.get("initial", False):
        env["VLLM_ELASTIC_EP_SCALE_UP_LAUNCH"] = "1"
    command = [
        sys.executable,
        "-m",
        "vllm.entrypoints.cli.main",
        "serve",
        os.environ["MODEL"],
        "--host",
        LISTEN_ADDRESS,
        "--port",
        str(8000 + local),
        "--data-parallel-size",
        str(SIZE),
        "--data-parallel-size-local",
        "1",
        "--data-parallel-rank",
        str(rank.number),
        "--data-parallel-external-lb",
        "--data-parallel-address",
        master,
        "--data-parallel-rpc-port",
        str(request["rpc_port"]),
        "--enable-expert-parallel",
        "--all2all-backend",
        "nixl_ep",
        "--enable-eplb",
        "--eplb-config.num_redundant_experts",
        "64",
        "--eplb-config.use_async",
        "false",
        "--eplb-config.step_interval",
        "32",
        "--enable-elastic-ep",
        "--elastic-ep-max-dp-size",
        str(SIZE),
        "--enable-fault-tolerance",
        "--fault-tolerance-config",
        '{"engine_recovery_timeout_sec":600}',
        "--cpu-distributed-timeout-seconds",
        "30",
        "--disable-nccl-for-dp-synchronization",
        "--no-async-scheduling",
        "--enforce-eager",
        "--dtype",
        "bfloat16",
        "--max-model-len",
        "2048",
        "--max-num-seqs",
        "16",
        "--kv-cache-memory-bytes",
        "536870912",
    ]
    rank.process = subprocess.Popen(command, env=env, start_new_session=True)
    rank.request = request
    Path(f"/cache/vllm-{rank.number}.pid").write_text(str(rank.process.pid))


def kill(process, signum=signal.SIGKILL):
    try:
        os.killpg(process.pid, signum)
        process.wait(timeout=10)
    except ProcessLookupError:
        pass
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def restart(rank, request):
    """Stop the rank's whole process group and wait in standby. A generation already left is ignored."""
    if request["pod_uid"] != UID:
        raise ValueError("wrong Pod UID")
    if type(request["generation"]) is not int:
        raise ValueError("invalid generation")
    if request["generation"] != rank.generation:
        return
    if rank.process is not None:
        kill(rank.process)
    rank.process, rank.request = None, None
    rank.generation += 1


class Handler(BaseHTTPRequestHandler):
    def authorized(self):
        """Return the rank and action the path names, or None after an error reply."""
        parts = self.path.split("/")
        number = parts[2] if len(parts) in (3, 4) and parts[1] == "ranks" else ""
        rank = None
        if number.isascii() and number.isdigit() and parts[3:] in ([], ["restart"]):
            rank = RANKS.get(int(number))
        if rank is None:
            self.send_error(404)
            return None
        if not hmac.compare_digest(
            self.headers.get("Authorization", ""), f"Bearer {KEY}"
        ):
            self.send_error(401)
            return None
        return rank, "restart" if len(parts) == 4 else "launch"

    def do_GET(self):
        target = self.authorized()
        if target is None or target[1] != "launch":
            if target is not None:
                self.send_error(405)
            return
        rank = target[0]
        with rank.lock:
            state = "standby" if rank.process is None else "started"
            if rank.process is not None and rank.process.poll() is not None:
                state = "dead"
            data = {
                "pod_uid": UID,
                "rank": rank.number,
                "size": SIZE,
                "local_dp_size": PER_POD,
                "state": state,
                "request_id": rank.request["request_id"] if rank.request else "",
                "generation": rank.generation,
            }
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_POST(self):
        target = self.authorized()
        if target is None:
            return
        rank, action = target
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 2048:
                raise ValueError("invalid request size")
            request = json.loads(self.rfile.read(length))
            if not isinstance(request, dict):
                raise TypeError("expected a launch object")
            if request.get("initial") and self.client_address[0] != "127.0.0.1":
                raise ValueError("initial launch requires loopback")
            with rank.lock:
                (restart if action == "restart" else launch)(rank, request)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            self.send_error(409, str(exc))
            return
        self.send_response(200 if action == "restart" else 202)
        self.end_headers()


def stop(signum, _frame):
    for rank in RANKS.values():
        if rank.process is not None:
            kill(rank.process, signum)
    sys.exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    ThreadingHTTPServer((LISTEN_ADDRESS, 9256), Handler).serve_forever()
