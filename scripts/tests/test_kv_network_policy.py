"""Check KV ingress on the model pods produced by each guide overlay."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

GUIDES = Path(__file__).resolve().parents[2] / "guides"
PRECISE = "precise-prefix-cache-routing"
P2P = "p2p-kv-cache-sharing"
OVERLAYS = sorted(
    manifest.parent.relative_to(GUIDES)
    for guide in (PRECISE, P2P)
    for manifest in (GUIDES / guide / "modelserver").rglob("kustomization.yaml")
    if manifest.parent.name in {"base", "gke", "ocp", "rdma"}
)


def _render(overlay: Path) -> list[dict]:
    if kubectl := shutil.which("kubectl"):
        cmd = [kubectl, "kustomize"]
    elif kustomize := shutil.which("kustomize"):
        cmd = [kustomize, "build"]
    else:
        pytest.skip("kubectl or kustomize is required for the render regression")
    result = subprocess.run([*cmd, GUIDES / overlay], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


@pytest.mark.parametrize("overlay", OVERLAYS, ids=str)
def test_kv_ingress(overlay: Path) -> None:
    guide = overlay.parts[0]
    docs = _render(overlay)
    (pod,) = (doc["spec"]["template"] for doc in docs if doc["kind"] == "Deployment")
    (policy,) = (doc["spec"] for doc in docs if doc["kind"] == "NetworkPolicy")
    assert policy["policyTypes"] == ["Ingress"]
    labels = policy["podSelector"]["matchLabels"]
    assert labels["llm-d.ai/guide"] == guide
    assert labels["llm-d.ai/role"] == "decode"
    assert labels.items() <= pod["metadata"]["labels"].items()

    containers = pod["spec"]["containers"] + pod["spec"].get("initContainers", [])
    ports = {p["name"]: p["containerPort"] for c in containers for p in c.get("ports", [])}
    rules = policy["ingress"]
    assert all(rule.get("ports") for rule in rules)
    public = [p for rule in rules if "from" not in rule for p in rule["ports"]]
    http = {ports.get(p["port"], p["port"]) for p in public}
    if "npu" in overlay.parts:
        assert http == {8000, 8001, 8002, 8003, 8200}
    elif guide == P2P:
        assert http == {8000, 8200}
    else:
        assert http == {8000}
    assert all(set(p) == {"port"} for p in public)
    assert sum("from" in rule for rule in rules) == (2 if guide == P2P else 1)

    # Kustomize must not inject the model's labels into the router selectors.
    (router,) = (rule for rule in rules if {"port": "kv-events"} in rule["ports"])
    assert len(router["from"]) == 2
    for mode in ("standalone", "gateway"):
        expression = {"key": f"llm-d-router-{mode}", "operator": "In", "values": [f"{guide}-epp"]}
        assert {"podSelector": {"matchExpressions": [expression]}} in router["from"]

    # Named ports absent from a backend's pod have no effect on that backend.
    assert all(set(p) == {"port"} and isinstance(p["port"], str) for p in router["ports"])
    allowed = {ports[p["port"]] for p in router["ports"] if p["port"] in ports}
    if "npu" in overlay.parts:
        assert allowed == set(range(5556, 5564))
    elif guide == P2P or "sglang" in overlay.parts:
        assert allowed == {5556}
    else:
        assert allowed == {5556, 5559}

    if guide == P2P:
        (peer,) = (rule for rule in rules if {"port": "p2p"} in rule["ports"])
        assert peer["from"] == [{"podSelector": policy["podSelector"]}]
        assert ports["p2p"] == 7777
        assert peer["ports"] == [
            {"port": "p2p"},
            {"port": 5600},
            {"port": 20000, "endPort": 20063},
        ]
        engine = next(c for c in containers if c["name"] == "modelserver")
        assert {"name": "UCX_TCP_PORT_RANGE", "value": "20000-20063"} in engine["env"]
