"""Contract tests for the pd-disaggregation llm-d-inference-sim (ACCELERATOR_TYPE=sim) path."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
GUIDE_DIR = REPO_ROOT / "guides" / "pd-disaggregation"
GUIDE_PY = REPO_ROOT / "scripts" / "guide.py"
SIM_BASE_DIR = GUIDE_DIR / "modelserver" / "sim" / "vllm" / "base"
SIM_GKE_DIR = GUIDE_DIR / "modelserver" / "sim" / "vllm" / "gke"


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
        "deploy.modelserver.sim",
        "verify.tests",
        "cleanup.modelserver",
        "cleanup.rest",
    )
    assert "export ACCELERATOR_TYPE=sim" in out
    assert "export MODEL_SERVER=vllm" in out
    assert "llm-d-hf-token" not in out
    assert "lws/crds" not in out
    assert 'recipes/router/features/sim.values.yaml"' in out
    assert "modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/" in out
    assert "external_kv_transfer" in out
    assert "FAIL: simulator did not record a KV transfer" in out
    assert "recipes/modelserver/components/monitoring-pd" not in out


def test_secrets_allowlist_covers_all_non_sim_accelerators() -> None:
    guide = yaml.safe_load((GUIDE_DIR / "guide.yaml").read_text(encoding="utf-8"))
    declared = [str(v) for v in guide["env"]["static"]["ACCELERATOR_TYPE"]["values"]]
    expected = [v for v in declared if v != "sim"]
    allowlist = [str(v) for v in guide["prerequisites"]["secrets"][0]["when"]["ACCELERATOR_TYPE"]]
    assert allowlist == expected


def test_env_sh_accepts_sim_vllm() -> None:
    cmd = (
        f"export REPO_ROOT={REPO_ROOT} GUIDE_NAME=pd-disaggregation "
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
    by_role = {}
    for dep in deployments:
        role = dep["spec"]["template"]["metadata"]["labels"]["llm-d.ai/role"]
        by_role[role] = dep
    assert set(by_role) == {"prefill", "decode"}

    prefill = by_role["prefill"]
    assert prefill["metadata"]["name"] == "pd-disaggregation-sim-vllm-prefill"
    assert prefill["spec"]["replicas"] == 1
    prefill_spec = prefill["spec"]["template"]["spec"]
    assert prefill_spec["automountServiceAccountToken"] is False
    prefill_c = prefill_spec["containers"][0]
    assert prefill_c["image"].startswith("ghcr.io/llm-d/llm-d-inference-sim:")
    assert "--port=8000" in prefill_c["args"]
    assert prefill_c["resources"]["requests"]["cpu"] == "100m"
    prefill_env = {e["name"] for e in prefill_c.get("env", [])}
    assert {"POD_NAME", "POD_NAMESPACE", "POD_IP"} <= prefill_env
    assert "HF_TOKEN" not in prefill_env

    decode = by_role["decode"]
    assert decode["metadata"]["name"] == "pd-disaggregation-sim-vllm-decode"
    spec = decode["spec"]["template"]["spec"]
    assert spec["automountServiceAccountToken"] is False
    sidecar = spec["initContainers"][0]
    assert sidecar["name"] == "routing-proxy"
    assert sidecar["image"].startswith("ghcr.io/llm-d/llm-d-router-disagg-sidecar:")
    assert "--kv-connector=nixlv2" in sidecar["args"]
    assert sidecar["ports"][0]["containerPort"] == 8000
    engine = spec["containers"][0]
    assert engine["image"].startswith("ghcr.io/llm-d/llm-d-inference-sim:")
    assert "--port=8200" in engine["args"]
    assert "--kv-cache-transfer-time-per-token=10us" in engine["args"]
    assert engine["ports"][0]["containerPort"] == 8200
    decode_env = {e["name"] for e in engine.get("env", [])}
    assert {"POD_NAME", "POD_NAMESPACE", "POD_IP"} <= decode_env
