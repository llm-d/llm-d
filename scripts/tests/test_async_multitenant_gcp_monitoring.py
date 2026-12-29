"""The multitenant GCP monitoring path keeps one ownership-aware contract."""

from __future__ import annotations

import json
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]
MULTITENANT = ROOT / "guides/batch-serving/asynchronous-processing/multitenant"
DASHBOARD_PATH = MULTITENANT / "dashboards/cloud-monitoring.json"
POD_MONITORING_PATH = MULTITENANT / "manifests/gmp-podmonitoring.yaml"
README_PATH = MULTITENANT / "README.md"


def _dashboard() -> dict:
    return json.loads(DASHBOARD_PATH.read_text())


def _widgets() -> dict[str, dict]:
    widgets = (tile["widget"] for tile in _dashboard()["mosaicLayout"]["tiles"])
    return {widget["title"]: widget for widget in widgets if "title" in widget}


def _queries(title: str) -> list[str]:
    return [
        data_set["timeSeriesQuery"]["prometheusQuery"]
        for data_set in _widgets()[title]["xyChart"]["dataSets"]
    ]


def test_shared_queue_snapshots_are_deduplicated() -> None:
    [backlog] = _queries("Broker backlog by queue")
    assert "max by (queue_id, queue_name, pool_name)" in backlog
    assert "llm_d_async_async_broker_backlog_source_available == 1" in backlog
    assert "and on (pod, queue_id, queue_name, pool_name)" in backlog
    assert "sum by" not in backlog

    deadlines = _queries("Deadline proximity by queue (p10 / p50 / p90 / p99) (s)")
    assert len(deadlines) == 4
    for expression in deadlines:
        assert "max by (le, queue_id, queue_name, pool_name)" in expression
        assert "sum by" not in expression


def test_replica_local_budget_preserves_identity() -> None:
    title = "Dispatch budget by team (gate openness 0–1)  [#290]"
    [budget] = _queries(title)
    assert budget == "llm_d_async_async_dispatch_budget"
    legend = _widgets()[title]["xyChart"]["dataSets"][0]["legendTemplate"]
    for label in ("pod", "pool_name", "queue_name", "queue_id"):
        assert f"${{metric.labels.{label}}}" in legend


def test_gmp_scrape_attaches_async_release_identity() -> None:
    [processor, coordinator] = yaml.safe_load_all(POD_MONITORING_PATH.read_text())
    assert processor["metadata"]["name"] == "llm-d-async"
    assert processor["spec"]["targetLabels"]["fromPod"] == [
        {"from": "app.kubernetes.io/instance", "to": "llm_d_async_instance"}
    ]
    assert "targetLabels" not in coordinator["spec"]


def test_deadline_support_text_matches_the_transport_contract() -> None:
    readme = README_PATH.read_text()
    assert readme.count("supported by Redis Sorted Set and SQL") == 1
    assert "available for Redis Sorted Set and SQL transports" in readme
    assert "deadline proximity only works when Redis" not in readme

    notes = [
        tile["widget"]["text"]["content"]
        for tile in _dashboard()["mosaicLayout"]["tiles"]
        if "text" in tile["widget"]
    ]
    assert any("available for Redis Sorted Set and SQL queues" in note for note in notes)
