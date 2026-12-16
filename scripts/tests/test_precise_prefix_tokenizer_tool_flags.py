"""Regression coverage for tool flags on the precise-prefix tokenizer pools.

The tokenizer pool renders prompts for the router. A pool started without the
tool flags answers 400 to every request that carries tools, so those requests
are routed without prefix-cache scores. For SGLang servers the pool is still
vLLM, so it uses vLLM's parser names (hermes for Qwen3's tool format).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
OVERLAY_ROOT = ROOT / "guides/precise-prefix-cache-routing/modelserver"
FLAGS = (
    "--enable-auto-tool-choice",
    "--tool-call-parser=hermes",
    "--reasoning-parser=qwen3",
)


def render(overlay: str) -> str:
    kubectl = shutil.which("kubectl")
    if not kubectl:
        pytest.skip("kubectl is required for the kustomize render regression")
    result = subprocess.run(
        [kubectl, "kustomize", str(OVERLAY_ROOT / overlay / "tokenizer")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def render_args(rendered: str) -> list[str]:
    for doc in yaml.safe_load_all(rendered):
        if doc and doc.get("kind") == "Deployment":
            for c in doc["spec"]["template"]["spec"]["containers"]:
                if c.get("command") == ["vllm", "launch", "render"]:
                    return c["args"]
    raise AssertionError("no container runs `vllm launch render`")


@pytest.mark.parametrize(
    ("overlay", "model"),
    [
        pytest.param("gpu/vllm", "Qwen/Qwen3-32B", id="gpu-vllm"),
        pytest.param("gpu/sglang", "Qwen/Qwen3-32B", id="gpu-sglang"),
    ],
)
def test_tokenizer_pool_enables_tool_and_reasoning_parsers(
    overlay: str, model: str
) -> None:
    args = render_args(render(overlay))

    assert args[0] == model
    for flag in FLAGS:
        assert args.count(flag) == 1, f"tokenizer pool args must carry {flag} once"
