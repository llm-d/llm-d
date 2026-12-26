"""Ownership-aware queries in the Async Processor dashboard stay aligned."""

from __future__ import annotations

import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
DASHBOARD_PATH = (
    ROOT / "guides/recipes/observability/grafana/dashboards/llm-d-async-processor.json"
)
ASYNC_METRIC = re.compile(r"\bllm_d_async_async_[A-Za-z0-9_:]+\b")
ASYNC_SELECTOR = re.compile(r"\b(llm_d_async_async_[A-Za-z0-9_:]+)\s*\{([^{}]*)\}")
INSTANCE_MATCHER = re.compile(
    r'(?:^|,)\s*llm_d_async_instance\s*=~\s*"\$instance"\s*(?:,|$)'
)


def _dashboard() -> dict:
    return json.loads(DASHBOARD_PATH.read_text())


def _panels() -> dict[str, dict]:
    return {panel["title"]: panel for panel in _dashboard()["panels"]}


def _targets(title: str) -> list[dict]:
    return _panels()[title]["targets"]


def test_every_async_processor_query_has_release_scope() -> None:
    expressions = [
        target["expr"]
        for panel in _dashboard()["panels"]
        for target in panel.get("targets", [])
        if "expr" in target
    ]
    assert expressions
    for expression in expressions:
        metrics = ASYNC_METRIC.findall(expression)
        selectors = ASYNC_SELECTOR.findall(expression)
        assert len(selectors) == len(metrics), (
            f"every Async metric must have an explicit selector: {expression}"
        )
        for metric, matchers in selectors:
            assert INSTANCE_MATCHER.search(matchers), (
                f"{metric} is not scoped by llm_d_async_instance: {expression}"
            )


def test_shared_queue_snapshots_are_deduplicated() -> None:
    deadline = _targets("Deadline Proximity by Queue (p10 / p50 / p90 / p99)")
    assert len(deadline) == 4
    for target in deadline:
        expression = target["expr"]
        assert "max by (le, queue_id, queue_name, pool_name)" in expression
        assert "sum by" not in expression

    backlog = _targets("Broker backlog by queue")
    assert len(backlog) == 1
    expression = backlog[0]["expr"]
    assert "max by (queue_id, queue_name, pool_name)" in expression
    assert "llm_d_async_async_broker_backlog_source_available" in expression
    assert "and on (pod, queue_id, queue_name, pool_name)" in expression
    assert "sum by" not in expression


def test_process_local_state_is_summed() -> None:
    queue_depth = _targets("In-process queue depth by queue")[0]["expr"]
    assert queue_depth.startswith("sum by (queue_name)")

    utilization = _targets("In-flight requests vs worker limit by pool")
    assert len(utilization) == 2
    assert all(target["expr"].startswith("sum by (pool_name)") for target in utilization)


def test_replica_local_gate_state_preserves_identity() -> None:
    budget = _targets("Dispatch budget by queue (queue gates)")
    assert len(budget) == 1
    assert budget[0]["expr"].startswith("llm_d_async_async_dispatch_budget{")
    for label in ("pod", "queue_id", "queue_name", "pool_name"):
        assert f"{{{{ {label} }}}}" in budget[0]["legendFormat"]

    gate_targets = _targets("Metric gate reading vs threshold")
    assert len(gate_targets) == 3
    for target in gate_targets:
        assert target["expr"].startswith("llm_d_async_async_gate_metric_")
        for label in ("pod", "queue_id", "queue_name", "pool_name", "inference_pool"):
            assert f"{{{{ {label} }}}}" in target["legendFormat"]


def test_release_variable_matches_the_bundled_dashboard_contract() -> None:
    variables = {variable["name"]: variable for variable in _dashboard()["templating"]["list"]}
    instance = variables["instance"]
    assert instance["includeAll"] is True
    assert instance["allValue"] == ".*"
    assert instance["query"] == (
        'label_values(llm_d_async_async_pool_worker_limit{namespace="$namespace"}, '
        "llm_d_async_instance)"
    )
