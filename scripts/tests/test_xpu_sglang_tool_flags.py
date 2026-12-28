"""Regression coverage for Qwen3 tool calling on the Intel XPU SGLang overlays.

The XPU SGLang model servers serve Qwen/Qwen3-0.6B from a bash script that
ends in ``exec python3 -m sglang.launch_server``. They need SGLang's
``--tool-call-parser=qwen`` and ``--reasoning-parser=qwen3``; SGLang has no
``--enable-auto-tool-choice`` flag. The precise-prefix tokenizer pool is a vLLM
render server and needs vLLM's auto tool choice with the hermes parser.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SGLANG_ARGS = ("--tool-call-parser=qwen", "--reasoning-parser=qwen3")
VLLM_ARGS = ("--enable-auto-tool-choice", "--tool-call-parser=hermes", "--reasoning-parser=qwen3")


def render(overlay: str) -> str:
    kubectl = shutil.which("kubectl")
    if not kubectl:
        pytest.skip("kubectl is required for the kustomize render regression")
    result = subprocess.run(
        [kubectl, "kustomize", str(ROOT / "guides" / overlay)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def launch_argv(container: dict) -> list[str]:
    if container["command"][0] != "/bin/bash":
        return container["args"]
    script = container["args"][0]
    syntax = subprocess.run(
        ["bash", "-n"], input=script, capture_output=True, text=True, check=False, timeout=60
    )
    assert syntax.returncode == 0, syntax.stderr
    lines = [line.strip() for line in script.replace("\\\n", " ").splitlines()]
    return shlex.split(next(line for line in lines if line.startswith("exec ")))


@pytest.mark.parametrize(
    ("overlay", "container_name", "model_arg", "expected_args"),
    [
        pytest.param(
            "optimized-baseline/modelserver/xpu/sglang/base",
            "modelserver",
            "--model-path=Qwen/Qwen3-0.6B",
            SGLANG_ARGS,
            id="optimized-baseline-modelserver",
        ),
        pytest.param(
            "precise-prefix-cache-routing/modelserver/xpu/sglang/base",
            "modelserver",
            "--model-path=Qwen/Qwen3-0.6B",
            SGLANG_ARGS,
            id="precise-prefix-modelserver",
        ),
        pytest.param(
            "precise-prefix-cache-routing/modelserver/xpu/sglang/tokenizer",
            "tokenizer",
            "Qwen/Qwen3-0.6B",
            VLLM_ARGS,
            id="precise-prefix-tokenizer",
        ),
    ],
)
def test_xpu_sglang_overlay_enables_qwen3_tool_and_reasoning_parsers(
    overlay: str, container_name: str, model_arg: str, expected_args: tuple[str, ...]
) -> None:
    containers = [
        container
        for doc in yaml.safe_load_all(render(overlay))
        if doc and doc.get("kind") == "Deployment"
        for container in doc["spec"]["template"]["spec"]["containers"]
        if container["name"] == container_name
    ]
    assert len(containers) == 1, containers
    argv = launch_argv(containers[0])

    assert model_arg in argv, argv
    # SGLang's argparse keeps the last value, so a second parser arg would override ours.
    for expected in expected_args:
        values = [arg for arg in argv if arg.split("=", 1)[0] == expected.split("=", 1)[0]]
        assert values == [expected], (expected, values)
