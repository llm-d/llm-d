"""Accelerator / model-server guard in guides/env.sh.

The guard rejects a MODEL_SERVER that a guide has no overlay for and names the
values the accelerator does support. Two kinds of caller source the file: an
interactive shell following a README, and a script emitted by
`scripts/guide.py emit`, which runs under `set -euo pipefail`. The message has
to reach stderr in both.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_SH = REPO_ROOT / "guides" / "env.sh"
GUIDE_PY = REPO_ROOT / "scripts" / "guide.py"

SHELL_MODES = pytest.mark.parametrize("prelude", ["", "set -euo pipefail; "], ids=["interactive", "errexit"])


def _source(prelude: str, guide: str, accelerator: str, model_server: str) -> subprocess.CompletedProcess:
    script = (
        f"{prelude}export REPO_ROOT='{REPO_ROOT}' GUIDE_NAME='{guide}' "
        f"ACCELERATOR_TYPE='{accelerator}' MODEL_SERVER='{model_server}'; "
        f"source '{ENV_SH}'"
    )
    return subprocess.run(["bash", "-c", script], cwd=REPO_ROOT, capture_output=True, text=True)


def _declared_pairings() -> list[tuple[str, str, list[str]]]:
    """(GUIDE_NAME, accelerator, engines) for every guide the guard applies to.

    The guard resolves GUIDE_NAME to guides/<name> or guides/models/<name> and
    acts on guides that have a support matrix and a top-level modelserver/.
    """
    guides = REPO_ROOT / "guides"
    pairings = []
    for guide_yaml in sorted([*guides.glob("*/guide.yaml"), *guides.glob("models/*/guide.yaml")]):
        support = (yaml.safe_load(guide_yaml.read_text(encoding="utf-8")) or {}).get("support")
        if not support or not (guide_yaml.parent / "modelserver").is_dir():
            continue
        for accelerator, spec in support["accelerators"].items():
            pairings.append((guide_yaml.parent.name, accelerator, list(spec["engines"])))
    return pairings


@SHELL_MODES
def test_unsupported_model_server_names_the_supported_ones(prelude: str) -> None:
    proc = _source(prelude, "optimized-baseline", "gpu", "no-such-engine")
    assert proc.returncode == 1
    assert "does not support MODEL_SERVER=no-such-engine on ACCELERATOR_TYPE=gpu" in proc.stderr
    assert "supported MODEL_SERVER values on gpu: vllm sglang trtllm" in proc.stderr


@SHELL_MODES
def test_unknown_accelerator_points_at_the_support_table(prelude: str) -> None:
    proc = _source(prelude, "optimized-baseline", "no-such-accelerator", "vllm")
    assert proc.returncode == 1
    assert "no-such-accelerator has no configuration in this guide" in proc.stderr
    assert "guides/optimized-baseline/README.md" in proc.stderr


@SHELL_MODES
def test_supported_pairing_is_accepted(prelude: str) -> None:
    proc = _source(prelude, "optimized-baseline", "gpu", "vllm")
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""


def test_emitted_env_script_reports_an_unsupported_pairing() -> None:
    emitted = subprocess.run(
        [sys.executable, str(GUIDE_PY), "emit", str(REPO_ROOT / "guides" / "optimized-baseline"), "env",
         "--var", f"REPO_ROOT={REPO_ROOT}", "--var", "ACCELERATOR_TYPE=amd", "--var", "MODEL_SERVER=trtllm"],
        cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    ).stdout
    assert "set -euo pipefail" in emitted
    proc = subprocess.run(["bash", "-c", emitted], cwd=REPO_ROOT, capture_output=True, text=True)
    assert proc.returncode == 1
    assert "does not support MODEL_SERVER=trtllm on ACCELERATOR_TYPE=amd" in proc.stderr


@pytest.mark.parametrize(
    ("guide", "accelerator", "engines"),
    _declared_pairings(),
    ids=[f"{guide}:{accelerator}" for guide, accelerator, _ in _declared_pairings()],
)
def test_message_lists_every_engine_the_guide_declares(guide: str, accelerator: str, engines: list[str]) -> None:
    proc = _source("", guide, accelerator, "no-such-engine")
    assert proc.returncode == 1
    listed = proc.stderr.split(f"supported MODEL_SERVER values on {accelerator}:")[-1].split()
    assert sorted(listed) == sorted(engines), proc.stderr
