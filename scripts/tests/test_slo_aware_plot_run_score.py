"""Regression tests for the SLO-aware scored-run plot/score script."""

import importlib.util
from functools import partial
import json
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


def _fake_prometheus(cmd, *, requests, ttft, tpot, **_kwargs):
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
        return _vector(requests)
    if 'type="ttft"' in query:
        return _vector(ttft)
    if 'type="tpot"' in query:
        return _vector(tpot)
    if query.startswith("avg_over_time("):
        return _vector("4")
    raise AssertionError(f"unexpected query: {query}")


@pytest.mark.parametrize(
    "requests, ttft, tpot, expected",
    [("100", "10", "0", "90.0"), ("100", "80", "70", "0.0"), ("0", "0", "0", "nan")],
)
def test_score_counts_requests_across_all_ttft_series(
    tmp_path, monkeypatch, capsys, requests, ttft, tpot, expected
) -> None:
    plt = MagicMock()
    plt.subplots.return_value = (MagicMock(), MagicMock())
    mpl = MagicMock()
    mpl.pyplot = plt
    monkeypatch.setitem(sys.modules, "matplotlib", mpl)
    monkeypatch.setitem(sys.modules, "matplotlib.pyplot", plt)

    spec = importlib.util.spec_from_file_location("slo_aware_plot_run", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    (tmp_path / "scored-run-start.txt").write_text("2026-11-30T10:00:00Z\n")
    monkeypatch.setattr(module, "DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["plot_run.py", "1796036400"])  # start + 1h
    query = partial(_fake_prometheus, requests=requests, ttft=ttft, tpot=tpot)
    monkeypatch.setattr(module.subprocess, "check_output", query)

    module.main()

    out = capsys.readouterr().out
    assert re.search(rf"^requests:\s+{requests}$", out, re.MULTILINE), out
    assert re.search(rf"^combined attainment:\s+{re.escape(expected)}%", out, re.MULTILINE), out
