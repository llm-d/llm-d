"""Regression tests for the SLO-aware scored-run plot/score script."""

import importlib.util
import json
import math
from pathlib import Path
import re
import subprocess
import sys
from unittest.mock import MagicMock
import urllib.parse

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "guides/workload-autoscaling/slo-aware/benchmark-templates/plot_run.py"


def _vector(*values: str) -> bytes:
    return json.dumps({"data": {"result": [{"value": [0, v]} for v in values]}}).encode()


def _fake_prometheus(cmd, **_kwargs):
    if cmd[:2] == ["kubectl", "logs"]:
        raise subprocess.CalledProcessError(1, cmd)
    url = re.search(r"wget -qO- '([^']*)'", cmd[-1]).group(1)
    if "/api/v1/query_range?" in url:
        return json.dumps({"data": {"result": []}}).encode()
    query = urllib.parse.unquote(re.search(r"query=([^&]*)", url).group(1))
    # Like Prometheus: an unaggregated increase() returns one sample per series.
    if query.startswith("increase(llm_d_epp_request_ttft_seconds_count"):
        return _vector("40", "60")
    if query.startswith("sum(increase(llm_d_epp_request_ttft_seconds_count"):
        return _vector("100")
    if 'type="ttft"' in query:
        return _vector("10")
    if 'type="tpot"' in query:
        return _vector("0")
    if query.startswith("avg_over_time("):
        return _vector("4")
    raise AssertionError(f"unexpected query: {query}")


@pytest.fixture
def plot_run(monkeypatch):
    plt = MagicMock()
    plt.subplots.return_value = (MagicMock(), MagicMock())
    mpl = MagicMock()
    mpl.pyplot = plt
    monkeypatch.setitem(sys.modules, "matplotlib", mpl)
    monkeypatch.setitem(sys.modules, "matplotlib.pyplot", plt)

    spec = importlib.util.spec_from_file_location("slo_aware_plot_run", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("saturation", "replicas", "ready", "expected"),
    [
        (0.60, 8, 3, 8),
        (1.10, 8, 3, 8),
        (0.56, 6, 1, 6),
        (0.90, 5, 4, 7),
        (0.60, 4, 4, 5),
        (0.60, 4, 0, 5),
        (0.60, 4, 5, 5),
        (0.55, 5, 5, 5),
        (0.40, 6, 2, 6),
        (0.20, 8, 3, 4),
        (0.00, 6, 6, 3),
        (2.00, 4, 4, 8),
    ],
)
def test_desired_replicas(plot_run, saturation, replicas, ready, expected):
    assert plot_run.formula(saturation, replicas, ready) == expected


@pytest.mark.parametrize(
    "inputs", [(math.nan, 5, 3), (0.6, math.nan, 3), (0.6, 5, math.nan), (0.6, 0, 0)]
)
def test_missing_capacity_or_signal_leaves_a_gap_in_the_plot(plot_run, inputs):
    assert math.isnan(plot_run.formula(*inputs))


def test_score_counts_requests_across_all_ttft_series(tmp_path, monkeypatch, capsys, plot_run) -> None:
    (tmp_path / "scored-run-start.txt").write_text("2026-11-30T10:00:00Z\n")
    monkeypatch.setattr(plot_run, "DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["plot_run.py", "1796036400"])  # start + 1h
    monkeypatch.setattr(plot_run.subprocess, "check_output", _fake_prometheus)

    plot_run.main()

    out = capsys.readouterr().out
    assert re.search(r"^requests:\s+100$", out, re.MULTILINE), out
    assert re.search(r"^combined attainment:\s+90\.0%", out, re.MULTILINE), out
