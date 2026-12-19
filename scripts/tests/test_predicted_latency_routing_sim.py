"""Contract tests for the predicted-latency-routing sim (ACCELERATOR_TYPE=sim) path."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
GUIDE_DIR = REPO_ROOT / "guides" / "predicted-latency-routing"
GUIDE_PY = REPO_ROOT / "scripts" / "guide.py"
SIM_BASE_DIR = GUIDE_DIR / "modelserver" / "sim" / "vllm" / "base"
SIM_GKE_DIR = GUIDE_DIR / "modelserver" / "sim" / "vllm" / "gke"
SIM_ROUTER_VALUES = GUIDE_DIR / "router" / "sim.values.yaml"


def _emit(*args: str) -> str:
    proc = subprocess.run(
        [sys.executable, str(GUIDE_PY), "emit", str(GUIDE_DIR), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def test_guide_emit_sim_end_to_end() -> None:
    out = _emit(
        "--var",
        "ACCELERATOR_TYPE=sim",
        "env",
        "prerequisites",
        "deploy.router_values.routing",
        "deploy.accelerator_values",
        "deploy.standalone",
        "deploy.modelserver",
        "verify.tests.predictor",
        "cleanup.modelserver",
        "cleanup.rest",
    )
    assert "export ACCELERATOR_TYPE=sim" in out
    assert "export MODEL_SERVER=vllm" in out
    assert "llm-d-hf-token" not in out
    assert "recipes/router/features/sim.values.yaml" in out
    assert "router/sim.values.yaml" in out
    assert "modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/" in out
    assert "FAIL: latency predictor recorded no TTFT samples" in out
    assert "recipes/modelserver/components/monitoring" not in out


def test_secrets_allowlist_covers_all_non_sim_accelerators() -> None:
    guide = yaml.safe_load((GUIDE_DIR / "guide.yaml").read_text(encoding="utf-8"))
    declared = [str(v) for v in guide["env"]["static"]["ACCELERATOR_TYPE"]["values"]]
    expected = [v for v in declared if v != "sim"]
    allowlist = [str(v) for v in guide["prerequisites"]["secrets"][0]["when"]["ACCELERATOR_TYPE"]]
    assert allowlist == expected


def test_env_sh_accepts_sim_vllm() -> None:
    cmd = (
        f"export REPO_ROOT={REPO_ROOT} GUIDE_NAME=predicted-latency-routing "
        "ACCELERATOR_TYPE=sim MODEL_SERVER=vllm && "
        f"source {REPO_ROOT}/guides/env.sh"
    )
    proc = subprocess.run(
        ["bash", "-c", cmd],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_sim_predictor_values_fit_kind() -> None:
    data = yaml.safe_load(SIM_ROUTER_VALUES.read_text(encoding="utf-8"))
    training = data["router"]["latencyPredictor"]["trainingServer"]["resources"]["requests"]
    prediction = data["router"]["latencyPredictor"]["predictionServers"]["resources"]["requests"]
    assert training["cpu"] == "200m"
    assert training["memory"] == "512Mi"
    assert prediction["cpu"] == "100m"
    assert prediction["memory"] == "256Mi"
    workers = data["router"]["latencyPredictor"]["predictionServers"]["config"]["UVICORN_WORKERS"]
    assert workers == "1"


@pytest.mark.parametrize("overlay_dir", [SIM_BASE_DIR, SIM_GKE_DIR])
def test_kustomize_render_sim_overlays(overlay_dir: Path) -> None:
    kubectl = shutil.which("kubectl")
    if not kubectl:
        pytest.skip("kubectl not installed")

    proc = subprocess.run(
        [kubectl, "kustomize", str(overlay_dir)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    docs = [d for d in yaml.safe_load_all(proc.stdout) if d]
    deployments = [d for d in docs if d.get("kind") == "Deployment"]
    assert len(deployments) == 1
    dep = deployments[0]
    # The latency guide selects the optimized-baseline pool label.
    assert dep["metadata"]["name"] == "optimized-baseline-sim-vllm-decode"
    labels = dep["spec"]["template"]["metadata"]["labels"]
    assert labels["llm-d.ai/guide"] == "optimized-baseline"
    assert labels["llm-d.ai/accelerator-variant"] == "sim"
    c = dep["spec"]["template"]["spec"]["containers"][0]
    assert c["image"].startswith("ghcr.io/llm-d/llm-d-inference-sim:")
    assert "--latency-calculator=per-token" in c["args"]
    rendered = proc.stdout
    assert "disable-gke-nccl" not in rendered
