"""Regression coverage for Qwen3 tool calling on the Intel XPU vLLM overlays.

The XPU model servers serve Qwen/Qwen3-0.6B. Without ``--enable-auto-tool-choice``,
``--tool-call-parser`` and ``--reasoning-parser``, vLLM rejects ``tool_choice=auto``
and returns thinking text as plain content. The precise-prefix tokenizer pool is a
``vllm launch render`` server, so it needs the same flags or it answers 400 to any
request carrying tools.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
MODEL = "Qwen/Qwen3-0.6B"
EXPECTED = (
    "--enable-auto-tool-choice",
    "--tool-call-parser=hermes",
    "--reasoning-parser=qwen3",
)


def render(overlay: str) -> str:
    kubectl = shutil.which("kubectl")
    if not kubectl:
        pytest.skip("kubectl is required for the kustomize render regression")
    result = subprocess.run(
        [kubectl, "kustomize", str(ROOT / "guides" / overlay)],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize(
    ("overlay", "container"),
    [
        ("optimized-baseline/modelserver/xpu/vllm", "modelserver"),
        ("optimized-baseline/modelserver/xpu/vllm/base", "modelserver"),
        ("precise-prefix-cache-routing/modelserver/xpu/vllm", "modelserver"),
        ("precise-prefix-cache-routing/modelserver/xpu/vllm/base", "modelserver"),
        ("predicted-latency-routing/modelserver/xpu/vllm", "modelserver"),
        ("predicted-latency-routing/modelserver/xpu/vllm/base", "modelserver"),
        ("precise-prefix-cache-routing/modelserver/xpu/vllm/tokenizer", "tokenizer"),
    ],
    ids=lambda v: v.replace("/modelserver/xpu/vllm", "-xpu").replace("/", "-"),
)
def test_xpu_vllm_overlay_enables_qwen3_tool_and_reasoning_parsers(
    overlay: str, container: str
) -> None:
    deployments = [
        d
        for d in yaml.safe_load_all(render(overlay))
        if d and d.get("kind") == "Deployment"
    ]
    args = next(
        c["args"]
        for d in deployments
        for c in d["spec"]["template"]["spec"]["containers"]
        if c["name"] == container
    )

    assert args[0] == MODEL
    for expected in EXPECTED:
        values = [a for a in args if a.split("=", 1)[0] == expected.split("=", 1)[0]]
        assert values == [expected], f"{expected}: got {values}"
