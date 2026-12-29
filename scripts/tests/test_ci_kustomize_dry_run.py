"""Tests for the exclusion handling of the CI Guide Dry Run workflow.

The "Kustomize build and dry-run all guide overlays" step of
.github/workflows/ci-kustomize-dry-run.yaml runs against a small fake guides/
tree, with fake kustomize and kubectl binaries that only log their argv, so the
tests check which overlays the step builds and dry-runs for a given
guides/.ci-dry-run-guide-exclusions file.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/ci-kustomize-dry-run.yaml"
STEP = "Kustomize build and dry-run all guide overlays"

EXCLUSIONS = """\
# Comment lines and blank lines are ignored.

no-kubernetes
recipes/modelserver
recipes/gateway/base
"""
OVERLAYS = (
    "no-kubernetes",
    "recipes/gateway/base",
    "recipes/gateway/istio",
    "recipes/modelserver/gpu",
)

FAKE_KUSTOMIZE = """#!/usr/bin/env bash
echo "$*" >> "${FAKE_CALLS}"
printf 'apiVersion: v1\\nkind: ConfigMap\\nmetadata:\\n  name: fake\\n'
"""

FAKE_KUBECTL = """#!/usr/bin/env bash
echo "kubectl $*" >> "${FAKE_CALLS}"
"""


def _bash_major_version() -> int:
    bash = shutil.which("bash")
    if bash is None:
        return 0
    out = subprocess.run(
        [bash, "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True, check=False
    ).stdout
    return int(out.strip() or 0)


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture(scope="module")
def step_run(tmp_path_factory: pytest.TempPathFactory) -> tuple[list[str], list[str]]:
    """Run the step once; return (directories built, PASS lines)."""
    if _bash_major_version() < 4:
        pytest.skip("bash 4 or newer is required to run the step (mapfile)")
    tmp = tmp_path_factory.mktemp("dry-run")
    workflow = yaml.safe_load(WORKFLOW.read_text())
    script = next(s for s in workflow["jobs"]["dry-run"]["steps"] if s.get("name") == STEP)["run"]
    # Keep the rendered manifest inside the test's temporary directory.
    script = script.replace("/tmp/rendered.yaml", str(tmp / "rendered.yaml"))

    guides = tmp / "guides"
    for overlay in OVERLAYS:
        (guides / overlay).mkdir(parents=True)
        (guides / overlay / "kustomization.yaml").write_text("resources: []\n")
    (guides / ".ci-dry-run-guide-exclusions").write_text(EXCLUSIONS)

    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    _write_executable(bin_dir / "kustomize", FAKE_KUSTOMIZE)
    _write_executable(bin_dir / "kubectl", FAKE_KUBECTL)
    calls = tmp / "calls.log"
    calls.touch()
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_CALLS": str(calls),
        "GITHUB_STEP_SUMMARY": str(tmp / "summary.md"),
    }

    # GitHub Actions runs a step without a `shell:` key as `bash -e {0}`.
    proc = subprocess.run(
        ["bash", "-e", "-c", script], cwd=tmp, env=env, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    built = [
        line.split()[1] for line in calls.read_text().splitlines() if line.startswith("build ")
    ]
    passed = [line for line in proc.stdout.splitlines() if line.startswith("PASS: ")]
    return built, passed


def test_subpath_exclusion_keeps_the_rest_of_its_guide(step_run):
    built, passed = step_run
    assert "guides/recipes/gateway/istio/" in built
    assert "PASS: recipes/gateway/istio" in passed


@pytest.mark.parametrize(
    "overlay", ["no-kubernetes", "recipes/gateway/base", "recipes/modelserver/gpu"]
)
def test_excluded_paths_are_not_built(step_run, overlay):
    built, _ = step_run
    assert f"guides/{overlay}/" not in built
