"""Regression coverage for Qwen3 tool calling on the AMD SGLang overlays.

The AMD SGLang model servers serve Qwen3-32B and need SGLang's
``--tool-call-parser=qwen`` and ``--reasoning-parser=qwen3``. SGLang's argparse
keeps the last value, so a second value would silently win. The precise-prefix
tokenizer pool runs ``vllm launch render`` and needs vLLM's tool flags, or it
answers 400 to any request carrying tools.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SGLANG_FLAGS = ("--tool-call-parser=qwen", "--reasoning-parser=qwen3")
VLLM_RENDER_FLAGS = (
    "--enable-auto-tool-choice",
    "--tool-call-parser=hermes",
    "--reasoning-parser=qwen3",
)
SGLANG_MODEL = "--model-path=Qwen/Qwen3-32B"


def render(overlay: str) -> str:
    kubectl = shutil.which("kubectl")
    if not kubectl:
        pytest.skip("kubectl is required for the kustomize render regression")
    result = subprocess.run(
        [kubectl, "kustomize", str(ROOT / "guides" / overlay)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


# fmt: off
CASES = [
    ("optimized-baseline/modelserver/amd/sglang", "modelserver", SGLANG_MODEL, SGLANG_FLAGS),
    ("optimized-baseline/modelserver/amd/sglang/base", "modelserver", SGLANG_MODEL, SGLANG_FLAGS),
    ("optimized-baseline/modelserver/amd/sglang/amd-ci", "modelserver", SGLANG_MODEL, SGLANG_FLAGS),
    ("precise-prefix-cache-routing/modelserver/amd/sglang/base", "modelserver", SGLANG_MODEL, SGLANG_FLAGS),
    ("predicted-latency-routing/modelserver/amd/sglang/base", "modelserver", SGLANG_MODEL, SGLANG_FLAGS),
    ("precise-prefix-cache-routing/modelserver/amd/sglang/tokenizer", "tokenizer", "Qwen/Qwen3-32B", VLLM_RENDER_FLAGS),
]
# fmt: on


@pytest.mark.parametrize(
    ("overlay", "container", "model", "expected"), CASES, ids=[c[0] for c in CASES]
)
def test_amd_sglang_overlay_enables_qwen3_tool_and_reasoning_parsers(
    overlay: str, container: str, model: str, expected: tuple[str, ...]
) -> None:
    containers = [
        c
        for doc in yaml.safe_load_all(render(overlay))
        if doc and doc.get("kind") == "Deployment"
        for c in doc["spec"]["template"]["spec"]["containers"]
    ]
    args = next(c for c in containers if c["name"] == container)["args"]

    assert model in args
    for flag in expected:
        name = flag.split("=", 1)[0]
        found = [a for a in args if a.split("=", 1)[0] == name]
        assert found == [flag], f"{name}: expected [{flag!r}], got {found}"
