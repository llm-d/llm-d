"""Contract tests for the optimized-baseline llm-d-inference-sim (ACCELERATOR_TYPE=sim) path."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
GUIDE_DIR = REPO_ROOT / "guides" / "optimized-baseline"
GUIDE_PY = REPO_ROOT / "scripts" / "guide.py"
SIM_BASE_DIR = GUIDE_DIR / "modelserver" / "sim" / "vllm" / "base"
SIM_GKE_DIR = GUIDE_DIR / "modelserver" / "sim" / "vllm" / "gke"
SIM_ROUTER_VALUES = REPO_ROOT / "guides" / "recipes" / "router" / "features" / "sim.values.yaml"


def _emit(*args: str) -> str:
    proc = subprocess.run(
        ["python3", str(GUIDE_PY), "emit", str(GUIDE_DIR), *args],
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
        "deploy.router_values",
        "deploy.accelerator_values",
        "deploy.standalone",
        "deploy.modelserver.standard",
        "verify.endpoint.standalone",
        "verify.tests",
        "cleanup.modelserver.standard",
        "cleanup.rest",
    )
    assert "export ACCELERATOR_TYPE=sim" in out
    assert "export MODEL_SERVER=vllm" in out
    assert "export MODEL=Qwen/Qwen3-32B" in out
    # Simulator does not need a HuggingFace token secret.
    assert "llm-d-hf-token" not in out
    # Router layers lightweight simulator values.
    assert 'recipes/router/features/sim.values.yaml"' in out
    # Modelserver overlay uses standard ACCELERATOR_TYPE/MODEL_SERVER/INFRA_PROVIDER path.
    assert "modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/" in out
    # Monitoring cleanup is skipped when MONITORING=false (no Prometheus CRDs required).
    assert "recipes/modelserver/components/monitoring" not in out
    # Verify steps remain present.
    assert "/v1/completions" in out
    assert "vllm:prefix_cache_" in out


def test_secrets_allowlist_covers_all_non_sim_accelerators() -> None:
    guide = yaml.safe_load((GUIDE_DIR / "guide.yaml").read_text(encoding="utf-8"))
    declared = [str(v) for v in guide["env"]["static"]["ACCELERATOR_TYPE"]["values"]]
    expected = [v for v in declared if v != "sim"]
    allowlist = [str(v) for v in guide["prerequisites"]["secrets"][0]["when"]["ACCELERATOR_TYPE"]]
    assert allowlist == expected


def test_env_sh_accepts_sim_vllm() -> None:
    cmd = (
        f"export REPO_ROOT={REPO_ROOT} GUIDE_NAME=optimized-baseline "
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


def test_sim_router_values_lightweight() -> None:
    data = yaml.safe_load(SIM_ROUTER_VALUES.read_text(encoding="utf-8"))
    epp_req = data["router"]["epp"]["resources"]["requests"]
    proxy_req = data["router"]["proxy"]["resources"]["requests"]
    assert epp_req["cpu"] == "100m"
    assert epp_req["memory"] == "256Mi"
    assert proxy_req["cpu"] == "100m"
    assert proxy_req["memory"] == "128Mi"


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

    assert dep["metadata"]["name"] == "optimized-baseline-sim-vllm-decode"
    assert dep["spec"]["replicas"] == 2
    labels = dep["spec"]["template"]["metadata"]["labels"]
    assert labels["llm-d.ai/guide"] == "optimized-baseline"
    assert labels["llm-d.ai/model"] == "Qwen3-32B"
    assert labels["llm-d.ai/accelerator-variant"] == "sim"

    containers = dep["spec"]["template"]["spec"]["containers"]
    assert len(containers) == 1
    c = containers[0]
    assert c["image"].startswith("ghcr.io/llm-d/llm-d-inference-sim:")
    assert "--model=Qwen/Qwen3-32B" in c["args"]
    assert "--port=8000" in c["args"]
    assert "--latency-calculator=per-token" in c["args"]
    assert "--enable-kvcache=true" in c["args"]
    assert c["resources"]["requests"]["cpu"] == "100m"
    assert c["resources"]["requests"]["memory"] == "128Mi"
    env_names = {e["name"] for e in c.get("env", [])}
    assert "POD_NAME" in env_names
    assert "POD_NAMESPACE" in env_names
    assert "POD_IP" in env_names
    assert "HF_TOKEN" not in env_names
