"""Regression coverage for Qwen3 tool calling on the CPU vLLM overlays.

The overlays serve Qwen/Qwen3-1.7B on vllm-openai-cpu. Without vLLM's tool and
reasoning flags, a chat request with tools and ``tool_choice: auto`` gets a 400,
and thinking text comes back inside ``content``. The precise-prefix tokenizer
pool must start with the same flags as the servers it tokenizes for.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
MODEL = "Qwen/Qwen3-1.7B"
FLAGS = ("--enable-auto-tool-choice", "--tool-call-parser=hermes", "--reasoning-parser=qwen3")
VLLM_COMMANDS = (["vllm", "serve"], ["vllm", "launch", "render"])
OVERLAYS = [
    pytest.param("optimized-baseline/modelserver/cpu/vllm", id="optimized-baseline"),
    pytest.param("optimized-baseline/modelserver/cpu/vllm/base", id="optimized-baseline-base"),
    pytest.param("optimized-baseline/modelserver/cpu/vllm/gke", id="optimized-baseline-gke"),
    pytest.param("precise-prefix-cache-routing/modelserver/cpu/vllm", id="precise-prefix-cache-routing"),
    pytest.param("precise-prefix-cache-routing/modelserver/cpu/vllm/base", id="precise-prefix-cache-routing-base"),
    pytest.param("precise-prefix-cache-routing/modelserver/cpu/vllm/gke", id="precise-prefix-cache-routing-gke"),
    pytest.param(
        "precise-prefix-cache-routing/modelserver/cpu/vllm/tokenizer", id="precise-prefix-cache-routing-tokenizer"
    ),
]


def render(path: str) -> str:
    kubectl = shutil.which("kubectl")
    if not kubectl:
        pytest.skip("kubectl is required for the kustomize render regression")
    result = subprocess.run(
        [kubectl, "kustomize", str(ROOT / "guides" / path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def vllm_container(rendered: str) -> dict:
    for doc in yaml.safe_load_all(rendered):
        if doc and doc.get("kind") == "Deployment":
            for container in doc["spec"]["template"]["spec"]["containers"]:
                if container.get("command") in VLLM_COMMANDS:
                    return container
    raise AssertionError("no Deployment with a `vllm serve` or `vllm launch render` container")


@pytest.mark.parametrize("path", OVERLAYS)
def test_cpu_vllm_overlay_enables_qwen3_tool_and_reasoning_parsers(path: str) -> None:
    args = vllm_container(render(path))["args"]

    assert args[0] == MODEL
    # vLLM's argparse keeps the last value, so a second parser arg would override ours.
    for flag in FLAGS:
        values = [arg for arg in args if arg.split("=", 1)[0] == flag.split("=", 1)[0]]
        assert values == [flag], f"{flag} must appear exactly once in the vLLM args, got {values}"
