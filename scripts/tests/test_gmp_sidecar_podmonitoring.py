"""Managed Prometheus scraping of the routing sidecar on the GKE P/D paths.

guides/recipes/modelserver/components/monitoring-pd/gmp-podmonitoring.yaml
scrapes the routing sidecar on decode pods. A PodMonitoring whose selector or
port does not match the pods scrapes nothing and reports no error, so these
tests build the overlays and compare the manifest with their pods.
"""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
GUIDES = REPO_ROOT / "guides"
PODMONITORING = GUIDES / "recipes/modelserver/components/monitoring-pd/gmp-podmonitoring.yaml"
GKE_OVERLAYS = sorted(
    str(path.parent.relative_to(GUIDES))
    for guide in ("pd-disaggregation", "wide-ep")
    for path in (GUIDES / guide / "modelserver").rglob("kustomization.yaml")
    if "gke" in path.parent.parts
)
# Serves the sidecar's metrics on the port the PodMonitoring names.
SIDECAR_METRICS_OVERLAY = "wide-ep/modelserver/amd/vllm/base"


def _spec() -> dict:
    return yaml.safe_load(PODMONITORING.read_text())["spec"]


def _role_templates(overlay: str) -> dict[str, dict]:
    """Worker pod template per role of the overlay's DisaggregatedSet."""
    kubectl, kustomize = shutil.which("kubectl"), shutil.which("kustomize")
    if kubectl:
        cmd = [kubectl, "kustomize", str(GUIDES / overlay)]
    elif kustomize:
        cmd = [kustomize, "build", str(GUIDES / overlay)]
    else:
        pytest.skip("kubectl or kustomize is required to build the guide's overlays")
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    [ds] = [d for d in yaml.safe_load_all(result.stdout) if d and d["kind"] == "DisaggregatedSet"]
    templates = {}
    for role in ds["spec"]["roles"]:
        lwt = role["spec"]["leaderWorkerTemplate"]
        templates[role["name"]] = lwt.get("leaderTemplate") or lwt["workerTemplate"]
    return templates


def _selected_roles(templates: dict[str, dict]) -> list[str]:
    selector = _spec()["selector"]["matchLabels"]
    return [
        role
        for role, template in templates.items()
        if all(template["metadata"]["labels"].get(k) == v for k, v in selector.items())
    ]


@pytest.mark.parametrize("overlay", GKE_OVERLAYS)
def test_podmonitoring_selects_the_pods_with_a_routing_sidecar(overlay):
    templates = _role_templates(overlay)
    with_sidecar = [
        role
        for role, template in templates.items()
        if any(c["name"] == "routing-proxy" for c in template["spec"].get("initContainers", []))
    ]
    assert with_sidecar == ["decode"]
    assert _selected_roles(templates) == with_sidecar


def test_podmonitoring_scrapes_the_sidecar_metrics_port():
    templates = _role_templates(SIDECAR_METRICS_OVERLAY)
    assert _selected_roles(templates) == ["decode"]
    [sidecar] = [c for c in templates["decode"]["spec"]["initContainers"] if c["name"] == "routing-proxy"]
    [endpoint] = _spec()["endpoints"]
    [port] = [p["containerPort"] for p in sidecar["ports"] if p["name"] == endpoint["port"]]
    assert f"--metrics-port={port}" in sidecar["args"]
