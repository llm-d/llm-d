"""Model-server monitoring for the Kimi-K3.1-Pro guide.

A PodMonitor whose selector or port does not match the pods scrapes nothing and
reports no error, so this test builds the monitoring overlay and the GPU model
servers the guide applies and checks which ports of each role are scraped.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
GUIDE_DIR = REPO_ROOT / "guides/models/kimi-k3-1"
GPU_OVERLAYS = ["gpu/vllm", "gpu/vllm/gke"]
METRICS_PORTS = {"decode": {"rank0", "rank1", "rank2", "rank3"}, "prefill": {"dp0"}}


def _build(path: Path) -> list[dict]:
    kubectl, kustomize = shutil.which("kubectl"), shutil.which("kustomize")
    if kubectl:
        cmd = [kubectl, "kustomize", str(path)]
    elif kustomize:
        cmd = [kustomize, "build", str(path)]
    else:
        pytest.skip("kubectl or kustomize is required to build the guide's overlays")
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def _podmonitors() -> list[dict]:
    """PodMonitors from the directory the guide's monitoring step applies."""
    guide = yaml.safe_load((GUIDE_DIR / "guide.yaml").read_text(encoding="utf-8"))
    [step] = guide["deploy"]["monitoring"]
    path = re.search(r"-k \$\{REPO_ROOT\}/(\S+)", step["run"]).group(1)
    docs = _build(REPO_ROOT / path.replace("${GUIDE_NAME}", "kimi-k3-1"))
    return [d for d in docs if d["kind"] == "PodMonitor"]


def _scraped_ports(template: dict, monitors: list[dict]) -> set[str]:
    spec, labels = template["spec"], template["metadata"]["labels"]
    ports = {p.get("name") for c in spec["containers"] + spec.get("initContainers", []) for p in c.get("ports", [])}
    return {
        endpoint["port"]
        for monitor in monitors
        if monitor["spec"]["selector"]["matchLabels"].items() <= labels.items()
        for endpoint in monitor["spec"]["podMetricsEndpoints"]
        if endpoint["port"] in ports
    }


@pytest.mark.parametrize("overlay", GPU_OVERLAYS)
def test_every_metrics_port_is_scraped(overlay):
    monitors = _podmonitors()
    scraped = {}
    for doc in _build(GUIDE_DIR / "modelserver" / overlay):
        if doc["kind"] == "LeaderWorkerSet":
            lwt = doc["spec"]["leaderWorkerTemplate"]
            template = lwt.get("leaderTemplate") or lwt["workerTemplate"]
            scraped[doc["metadata"]["labels"]["llm-d.ai/role"]] = _scraped_ports(template, monitors)
    assert scraped == METRICS_PORTS
