"""Contract tests for the precise-prefix-cache-routing sim (ACCELERATOR_TYPE=sim) path."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
GUIDE_DIR = REPO_ROOT / "guides" / "precise-prefix-cache-routing"
GUIDE_PY = REPO_ROOT / "scripts" / "guide.py"
SIM_BASE_DIR = GUIDE_DIR / "modelserver" / "sim" / "vllm" / "base"
SIM_GKE_DIR = GUIDE_DIR / "modelserver" / "sim" / "vllm" / "gke"
TOKENIZER_DIR = GUIDE_DIR / "modelserver" / "sim" / "vllm" / "tokenizer"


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
        "deploy.accelerator_values",
        "deploy.standalone",
        "deploy.tokenizer",
        "deploy.modelserver",
        "verify.tests",
        "cleanup.modelserver",
        "cleanup.tokenizer",
        "cleanup.rest",
    )
    assert "export ACCELERATOR_TYPE=sim" in out
    assert "export MODEL_SERVER=vllm" in out
    # The CPU render process reads the secret; the sim pods do not.
    assert "llm-d-hf-token" in out
    assert 'recipes/router/features/sim.values.yaml"' in out
    assert "modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/tokenizer/" in out
    assert "modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/" in out
    assert "FAIL: simulator prefix cache recorded no hits" in out
    assert "recipes/modelserver/components/monitoring" not in out


def test_env_sh_accepts_sim_vllm() -> None:
    cmd = (
        f"export REPO_ROOT={REPO_ROOT} GUIDE_NAME=precise-prefix-cache-routing "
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
    assert dep["metadata"]["name"] == "precise-prefix-cache-routing-sim-vllm-decode"
    assert dep["spec"]["replicas"] == 2
    labels = dep["spec"]["template"]["metadata"]["labels"]
    assert labels["llm-d.ai/guide"] == "precise-prefix-cache-routing"
    assert labels["llm-d.ai/accelerator-variant"] == "sim"
    spec = dep["spec"]["template"]["spec"]
    assert "initContainers" not in spec
    c = spec["containers"][0]
    assert c["image"].startswith("ghcr.io/llm-d/llm-d-inference-sim:")
    assert "--render-url=http://precise-prefix-cache-routing-tokenizer:8000" in c["args"]
    assert "--block-size=64" in c["args"]
    assert "--use-vllm-map-event-format=true" in c["args"]
    assert "--zmq-endpoint=tcp://*:5556" in c["args"]
    assert "--kv-events-replay-endpoint=tcp://*:5559" in c["args"]
    assert not any(arg.startswith("--zmq-topic=") for arg in c["args"])
    ports = {p["name"]: p["containerPort"] for p in c["ports"]}
    assert ports["kv-events"] == 5556
    assert ports["kv-replay"] == 5559
    assert ports["modelserver"] == 8000
    assert "HF_TOKEN" not in {e["name"] for e in c.get("env", [])}


def test_kustomize_render_sim_tokenizer() -> None:
    kubectl = shutil.which("kubectl")
    if not kubectl:
        pytest.skip("kubectl not installed")

    proc = subprocess.run(
        [kubectl, "kustomize", str(TOKENIZER_DIR)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    docs = [d for d in yaml.safe_load_all(proc.stdout) if d]
    deployments = [d for d in docs if d.get("kind") == "Deployment"]
    assert len(deployments) == 1
    dep = deployments[0]
    assert dep["spec"]["replicas"] == 1
    c = dep["spec"]["template"]["spec"]["containers"][0]
    assert "vllm-openai-cpu" in c["image"]
    assert "llm-d-inference-sim" not in c["image"]
    assert c["args"][0] == "Qwen/Qwen3-32B"
    assert "--renderer-num-workers=1" in c["args"]
    assert "--mm-processor-cache-gb=0" in c["args"]
    assert c["resources"]["requests"]["cpu"] == "500m"
    assert c["resources"]["requests"]["memory"] == "1Gi"
