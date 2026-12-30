"""Option parsing of the nightly E2E validators (.github/scripts/e2e/e2e-validate*.sh).

An option a validator does not know must fail the validation step: a mistyped
or misplaced flag in a workflow's e2e_validate_args would otherwise pass the
step without running any check. Each script parses its arguments before its
first kubectl call, so these tests need no cluster.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
E2E_DIR = ROOT / ".github/scripts/e2e"
SCRIPTS = sorted(p.name for p in E2E_DIR.glob("e2e-validate*.sh"))


def _run(script: str, arg: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    # A bare PATH and an empty HOME (no kubeconfig): a script that got past its
    # argument parsing fails here instead of reaching a cluster.
    return subprocess.run(
        ["bash", str(E2E_DIR / script), arg],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_validators_are_found():
    assert "e2e-validate.sh" in SCRIPTS


@pytest.mark.parametrize("script", SCRIPTS)
def test_unknown_option_fails(script, tmp_path):
    result = _run(script, "--bogus-flag", tmp_path)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "--bogus-flag" in result.stderr
    assert "Usage:" in result.stderr


@pytest.mark.parametrize("script", SCRIPTS)
def test_help_exits_zero(script, tmp_path):
    result = _run(script, "--help", tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Usage:" in result.stdout
