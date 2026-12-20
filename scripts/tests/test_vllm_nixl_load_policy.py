"""Check the decode policy after Kustomize applies provider-specific argument lists."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

GUIDES = Path(__file__).resolve().parents[2] / "guides"


@pytest.mark.parametrize(
    "overlay",
    [
        "pd-disaggregation/modelserver/gpu/vllm/coreweave",
        "pd-disaggregation/modelserver/gpu/vllm/gke/a4x",
        "pd-disaggregation/modelserver/gpu/vllm/gke/a4xmax",
        "pd-disaggregation/modelserver/amd/vllm/nixl/base",
        "pd-disaggregation/modelserver/xpu/vllm/base",
        "pd-disaggregation/modelserver/xpu/vllm/rdma",
        "coord-disaggregation/modelserver/gpu/vllm/base",
        "multimodal-serving/e-disaggregation/modelserver/gpu/vllm/e-p-d/base",
    ],
)
def test_nixl_load_policy_on_decode_only(overlay: str) -> None:
    if not shutil.which("kubectl"):
        pytest.skip("kubectl is required to render the overlay")
    rendered = subprocess.check_output(
        ["kubectl", "kustomize", str(GUIDES / overlay)], text=True, timeout=60
    )
    workload = next(
        doc
        for doc in yaml.safe_load_all(rendered)
        if doc and doc.get("kind") == "DisaggregatedSet"
    )
    roles = {role["name"]: role["spec"] for role in workload["spec"]["roles"]}
    for role in ("prefill", "decode"):
        pod = roles[role]["leaderWorkerTemplate"]["workerTemplate"]["spec"]
        server = next(c for c in pod["containers"] if c["name"] == "modelserver")
        args = server["args"]
        assert args.count("--kv-transfer-config") == 1
        config = json.loads(args[args.index("--kv-transfer-config") + 1])
        assert config["kv_connector"] == "NixlConnector"
        if role == "decode":
            assert config["kv_load_failure_policy"] == "recompute"
        else:
            assert "kv_load_failure_policy" not in config
