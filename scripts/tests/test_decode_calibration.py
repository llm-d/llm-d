"""Exercise decode calibration with local SSE streams and a deterministic clock."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread

import pytest
import yaml


CAL = Path(__file__).resolve().parents[2] / "guides/recipes/router/calibration"
SCRIPT = next(yaml.safe_load_all((CAL / "calibration-peak-decode.yaml").read_text()))["data"]["calibrate_decode.py"]
TEXT = {"choices": [{"text": "hello", "finish_reason": None}]}
STOP = {"choices": [{"text": "", "finish_reason": "length"}], "delay": 0.01}
USAGE = {"choices": None, "usage": {"completion_tokens": 6764}, "delay": 0.29}
ERROR = {"error": {"message": "backend failure"}}
DONE = "[DONE]"
# Per-worker clocks keep overlapping streams independent of host scheduling.
CLOCK = """
import json, random, threading, time
loads, clock = json.loads, threading.local()
time.perf_counter = lambda: getattr(clock, "now", 0)
def parse(data):
    event = loads(data)
    clock.now = time.perf_counter() + event.pop("delay", 0)
    return event
json.loads = parse
random.Random.expovariate = lambda self, rate: 1 / rate
"""


def run(*streams, **options):
    requests, responses = [], iter(streams)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            events = next(responses, None)
            if events is None:
                return self.send_error(500, "unexpected request")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for event in events:
                data = DONE if event == DONE else json.dumps(event)
                self.wfile.write(f"data: {data}\n\n".encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        env = dict(VLLM_ENDPOINT=f"http://127.0.0.1:{server.server_port}", MODEL_NAME="test",
                   ISL="8", OSL="6764", NUM_WARMUP="0", DECODE_REPLICAS="2", no_proxy="127.0.0.1",
                   RATES="1", STAGE_SECONDS="0.1", TPOT_TARGET="0.00004", WORKLOAD_ISL="5000", WORKLOAD_OSL="250")
        try:
            result = subprocess.run([sys.executable, "-c", CLOCK + SCRIPT], env=env | options,
                                    capture_output=True, text=True, timeout=10)
        finally:
            server.shutdown()
            thread.join()
    assert len(requests) == len(streams)
    for req in requests:
        assert req["ignore_eos"] is True and req["skip_special_tokens"] is False
        assert req["stream"] and req["stream_options"]["include_usage"] and req["max_tokens"] == 6764
        assert len(req["prompt"]) == 8 and all(100 <= t <= 10000 for t in req["prompt"])
    return result


@pytest.mark.parametrize("events, diagnostic", [
    ([ERROR], "backend failure"),
    ([TEXT, ERROR], "backend failure"),
    ([TEXT, STOP, ERROR], "backend failure"),
    ([DONE], "no streamed tokens"),
    ([TEXT, TEXT, USAGE], "stream ended before"),
    ([TEXT, USAGE, DONE], "single buffered chunk"),
    ([TEXT, DONE], "at least two tokens"),
    ([TEXT, TEXT, {"usage": {"completion_tokens": 1}}, DONE], "at least two tokens"),
    ([TEXT, dict(TEXT, delay=0.5), USAGE, DONE], "Lowest p90 TPOT"),
])
def test_reject_invalid_or_over_target(events, diagnostic):
    result = run(events, RATES="2,1", PEAK_PREFILL_THROUGHPUT="33821")
    assert result.returncode != 0 and diagnostic in result.stderr
    assert "PEAK_DECODE_THROUGHPUT=" not in result.stdout and "P_D_RATIO=" not in result.stdout


@pytest.mark.parametrize("options", [
    {"OSL": "1"}, {"NUM_WARMUP": "-1"}, {"RATES": "1,0"},
    *[{"PEAK_PREFILL_THROUGHPUT": v} for v in ("-1", "0", "inf", "nan")],
])
def test_invalid_before_dispatch(options):
    result = run(**options)
    assert result.returncode != 0 and not result.stdout


@pytest.mark.parametrize("delay, winner", [(0.6, 1), (0.49, 1), (0.4, 1), (0.1, 2)])
def test_knee_and_sizing(delay, winner):
    low = [TEXT, dict(TEXT, delay=0.2), STOP, USAGE]  # finish_reason without [DONE]
    high = [TEXT, dict(TEXT, delay=delay), dict(USAGE, choices=[], delay=0.01), DONE]
    result = run(low, high, RATES="10,1,2" if winner == 1 else "1,2", PEAK_PREFILL_THROUGHPUT="33821")
    assert result.returncode == 0, result.stderr
    assert [line.split()[0] for line in result.stdout.splitlines() if " req/s:" in line] == ["1", "2"]
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    assert fields["WINNING_RATE_RPS"] == str(winner)
    assert fields["SATURATED"] == ("true" if winner == 1 else "false")
    assert ("Raise RATES" in result.stderr) == (winner == 2)
    if winner == 1:
        assert fields["MEASURED_P90_TPOT_MS"] == "0.03"
        assert fields["PEAK_DECODE_THROUGHPUT"] == "6764.0"
        assert fields["P_D_RATIO"] == "3.9999"
        assert fields["RECOMMENDED_P_D_RATIO"] == "4 prefill : 1 decode"


@pytest.mark.parametrize("usage, expected", [([], "300.00"), ([{"usage": {"completion_tokens": 4}}], "100.00")])
def test_tpot_uses_tokens_after_the_first(usage, expected):
    result = run([TEXT, dict(TEXT, delay=0.3), STOP, *usage, DONE], TPOT_TARGET="1", PEAK_PREFILL_THROUGHPUT="260")
    assert result.returncode == 0 and f"MEASURED_P90_TPOT_MS={expected}" in result.stdout
    ratio = "2" if usage else "4.06"
    assert f"RECOMMENDED_P_D_RATIO=1 prefill : {ratio} decode" in result.stdout


def test_multiple_arrivals():
    streams = [[TEXT, dict(TEXT, delay=d), DONE] for d in (0.1, 0.3)]
    result = run(*streams, RATES="20", TPOT_TARGET="1")
    assert result.returncode == 0 and "MEASURED_P90_TPOT_MS=280.00" in result.stdout
    assert "P_D_RATIO=" not in result.stdout and "STAGE_SECONDS" in result.stderr


KUBECTL = """#!/bin/sh
echo "$*" >> "$TMPDIR/calls"
case "$*" in
  *Ready*) echo True; echo False; [ "$DRIFT" = yes ] && [ -f "$TMPDIR/seen" ] || echo True; touch "$TMPDIR/seen" ;;
  wait*metadata.uid*) echo job-uid ;;
  *controller-uid=job-uid*phase=Succeeded*'items[0].metadata.name'*) echo winner ;;
  logs*winner) echo PEAK_DECODE_THROUGHPUT=42 ;;
  apply*|delete*) ;;
  *) exit 1 ;;
esac
"""


@pytest.mark.parametrize("replicas, drift", [("", "no"), ("", "yes"), ("5", "yes")])
def test_decode_job(tmp_path, replicas, drift):
    stub = tmp_path / "kubectl"
    stub.write_text(KUBECTL)
    stub.chmod(0o755)
    env = dict(PATH=f"{tmp_path}:{os.environ['PATH']}", TMPDIR=str(tmp_path), DRIFT=drift,
               VLLM_ENDPOINT="http://test", DECODE_REPLICAS=replicas)
    result = subprocess.run([CAL / "calibrate-decode.sh"], env=env, capture_output=True, text=True, timeout=10)
    calls = (tmp_path / "calls").read_text()
    assert calls.count("Ready") == (0 if replicas else 2) and calls.count("logs ") == 1
    _, job = yaml.safe_load_all(next(tmp_path.glob("*.yaml")).read_text())
    values = {e["name"]: e["value"] for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert values["DECODE_REPLICAS"] == (replicas or "2") and values["STAGE_SECONDS"] == "300"
    if not replicas and drift == "yes":
        assert result.returncode and "changed from 2 to 1" in result.stderr and not result.stdout
    else:
        assert result.returncode == 0 and "PEAK_DECODE_THROUGHPUT=42" in result.stdout
