"""The predicted-latency-routing TPU overlays must document the model they serve.

They reuse the optimized-baseline TPU model servers unchanged, so when optimized-baseline
switches a TPU model the guide's support table (and the MODEL users export from it)
silently goes stale. Pin the table to what kustomize renders.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "guides/predicted-latency-routing"
OVERLAYS = [
    pytest.param(accelerator, provider, id=f"{accelerator}-{provider}")
    for accelerator in ["tpu/v6", "tpu/v7"]
    for provider in ["base", "gke"]
]


def served_model(accelerator: str, provider: str) -> str:
    kubectl = shutil.which("kubectl")
    if not kubectl:
        pytest.skip("kubectl is required for the kustomize render regression")
    result = subprocess.run(
        [kubectl, "kustomize", str(GUIDE / f"modelserver/{accelerator}/vllm/{provider}")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    for doc in yaml.safe_load_all(result.stdout):
        if doc and doc.get("kind") == "Deployment":
            for container in doc["spec"]["template"]["spec"]["containers"]:
                if container.get("command") == ["vllm", "serve"]:
                    return container["args"][0]
    raise AssertionError("no Deployment with a `vllm serve` container")


@pytest.mark.parametrize(("accelerator", "provider"), OVERLAYS)
def test_support_table_names_the_served_tpu_model(accelerator: str, provider: str) -> None:
    guide_yaml = yaml.safe_load((GUIDE / "guide.yaml").read_text())
    assert served_model(accelerator, provider) == guide_yaml["support"]["accelerators"][accelerator]["model"]
