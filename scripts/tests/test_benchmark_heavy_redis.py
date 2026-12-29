"""Exercise the Redis benchmark without a cluster."""

import importlib.util
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest


SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "guides/batch-serving/asynchronous-processing/multitenant/scripts/benchmark-heavy-redis.py"
)


@pytest.fixture
def benchmark(monkeypatch):
    spec = importlib.util.spec_from_file_location("benchmark_heavy_redis", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "QUEUES_SPEC", [("team", "standard", 51)])
    return module


@pytest.mark.parametrize("status, reply", [(1, ""), (0, "ERR failure"), (0, "49")])
def test_enqueue_rejects_failed_or_short_batch(benchmark, monkeypatch, status, reply):
    result = subprocess.CompletedProcess([], status, stdout=reply, stderr="failed")
    monkeypatch.setattr(benchmark.subprocess, "run", Mock(return_value=result))
    with pytest.raises(SystemExit):
        benchmark.enqueue_all()


def test_enqueue_counts_partial_last_batch(benchmark, monkeypatch):
    replies = [subprocess.CompletedProcess([], 0, stdout=n) for n in ("50\n", "1\n")]
    monkeypatch.setattr(benchmark.subprocess, "run", Mock(side_effect=replies))
    assert benchmark.enqueue_all() == 51


def test_timeout_exits_unsuccessfully_and_stops_forwarding(benchmark, monkeypatch):
    forward = Mock()
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--prom-url", "http://localhost:9090"])
    monkeypatch.setattr(benchmark, "start_prom_port_forward", lambda: forward)
    monkeypatch.setattr(benchmark, "clear_existing_results", Mock())
    monkeypatch.setattr(benchmark, "enqueue_all", Mock(return_value=51))
    monkeypatch.setattr(benchmark, "monitor_drain", Mock(return_value=False))
    with pytest.raises(SystemExit) as exc:
        benchmark.main()
    assert exc.value.code != 0
    forward.terminate.assert_called_once()
