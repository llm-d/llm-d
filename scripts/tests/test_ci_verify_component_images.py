"""Tests for the image check in .github/workflows/ci-verify-component-images.yaml.

The verify step runs as-is from the workflow file against a fixture images
directory, with a stub `docker` that resolves only the references in
STUB_PULLABLE.
"""

import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci-verify-component-images.yaml"
LIST_SCRIPT = REPO_ROOT / ".github" / "scripts" / "list-component-images.py"
IMAGES_DIR = "guides/recipes/modelserver/components/images"
EXCLUSIONS_NAME = ".ci-image-pull-exclusions"

STEP_NAME = "Verify each component image resolves"


def _verify_script() -> str:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text())
    steps = workflow["jobs"]["verify-component-images"]["steps"]
    return next(s["run"] for s in steps if s.get("name") == STEP_NAME)


def _run_verify(
    tmp_path: Path,
    images: list[str],
    pullable: list[str],
    exclusions: str,
    base_exclusions: str | None = None,
    event: str = "pull_request",
):
    (tmp_path / ".github" / "scripts").mkdir(parents=True)
    shutil.copy(LIST_SCRIPT, tmp_path / ".github" / "scripts" / LIST_SCRIPT.name)
    images_dir = tmp_path / IMAGES_DIR
    for i, ref in enumerate(images):
        name, tag = ref.rsplit(":", 1)
        comp = images_dir / f"img{i}" / "release"
        comp.mkdir(parents=True)
        (comp / "kustomization.yaml").write_text(
            yaml.safe_dump({"images": [{"name": "placeholder", "newName": name, "newTag": tag}]})
        )
    (images_dir / EXCLUSIONS_NAME).write_bytes(textwrap.dedent(exclusions).encode())
    if base_exclusions is None:
        event = "workflow_dispatch"
    else:
        # A pull request or merge group: the step finds the base commit under .base/.
        base_dir = tmp_path / ".base" / IMAGES_DIR
        base_dir.mkdir(parents=True)
        # "" means the base commit has no exclusions file, as before this list existed.
        if base_exclusions:
            (base_dir / EXCLUSIONS_NAME).write_text(textwrap.dedent(base_exclusions))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    # Called as: docker buildx imagetools inspect <ref>
    docker.write_text('#!/usr/bin/env bash\n[[ " $STUB_PULLABLE " == *" $4 "* ]]\n')
    docker.chmod(0o755)
    script = tmp_path / "verify.sh"
    script.write_text(_verify_script())

    summary = tmp_path / "summary.md"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "STUB_PULLABLE": " ".join(pullable),
        "GITHUB_STEP_SUMMARY": str(summary),
        "EVENT_NAME": event,
    }
    proc = subprocess.run(
        # GitHub runs a `run:` step without `shell:` as `bash -e {0}`.
        ["bash", "-e", str(script)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
    )
    return proc, summary.read_text() if summary.exists() else ""


VENDOR = "registry.vendor.example.cn/ai/vllm-vendor:1.0"
OTHER = "registry.other.example.com/ai/vllm:2.0"
EXCLUDE_VENDOR = """\
    # comment lines and blank lines are ignored

    registry.vendor.example.cn/ai/ Pull needs a mainland China IP
    """


@pytest.mark.parametrize(
    "images, pullable, exclusions, want_rc, want_out",
    [
        pytest.param(
            [VENDOR], [], EXCLUDE_VENDOR, 0,
            f"::warning::Excluded image not pullable: {VENDOR} (Pull needs a mainland China IP)",
            id="listed-unpullable-image-is-skipped-with-reason",
        ),
        pytest.param(
            [VENDOR, OTHER], [], EXCLUDE_VENDOR, 1,
            f"::error::Image not pullable: {OTHER}",
            id="unlisted-unpullable-image-still-fails",
        ),
        pytest.param(
            [VENDOR], [VENDOR], EXCLUDE_VENDOR, 0,
            f"OK: {VENDOR}",
            id="listed-image-is-still-checked-when-pullable",
        ),
        pytest.param(
            ["registry.vendor.example.cn/ai-other/vllm:1.0"], [], EXCLUDE_VENDOR, 1,
            "::error::Image not pullable: registry.vendor.example.cn/ai-other/vllm:1.0",
            id="prefix-match-respects-path-boundary",
        ),
        pytest.param(
            [VENDOR], [], "registry.vendor.example.cn/ai/\n", 1,
            "::error::Image pull exclusion has no reason: registry.vendor.example.cn/ai/",
            id="exclusion-without-reason-is-rejected",
        ),
        pytest.param(
            [VENDOR], [], "registry.vendor.example.cn/ai Pull needs a mainland China IP\n", 1,
            "::error::Image pull exclusion must be a registry path ending in '/': "
            "registry.vendor.example.cn/ai",
            id="exclusion-without-trailing-slash-is-rejected",
        ),
        pytest.param(
            [VENDOR], [], "registry.vendor.example.cn/ai/ Pull needs a mainland China IP", 0,
            f"::warning::Excluded image not pullable: {VENDOR} (Pull needs a mainland China IP)",
            id="last-line-without-newline-is-read",
        ),
        pytest.param(
            [VENDOR], [], "# crlf\r\nregistry.vendor.example.cn/ai/ Pull needs a mainland China IP\r\n", 0,
            f"::warning::Excluded image not pullable: {VENDOR} (Pull needs a mainland China IP)",
            id="crlf-line-endings-are-stripped",
        ),
        pytest.param(
            [VENDOR], [], "registry.vendor.example.cn/ai/\r\n", 1,
            "::error::Image pull exclusion has no reason: registry.vendor.example.cn/ai/",
            id="crlf-entry-without-reason-is-rejected",
        ),
    ],
)
def test_verify_step(tmp_path, images, pullable, exclusions, want_rc, want_out):
    proc, _ = _run_verify(tmp_path, images, pullable, exclusions)
    assert proc.returncode == want_rc, proc.stdout + proc.stderr
    assert want_out in proc.stdout.splitlines(), proc.stdout + proc.stderr


@pytest.mark.parametrize(
    "pullable, head_exclusions, base_exclusions, want_rc, want_out",
    [
        pytest.param(
            [], EXCLUDE_VENDOR, "", 1,
            f"::error::Image not pullable: {VENDOR}",
            id="exclusion-added-by-the-pull-request-is-not-applied",
        ),
        pytest.param(
            [], "", EXCLUDE_VENDOR, 0,
            f"::warning::Excluded image not pullable: {VENDOR} (Pull needs a mainland China IP)",
            id="exclusion-on-the-base-commit-is-applied",
        ),
        pytest.param(
            [], "registry.vendor.example.cn/ai/\n", EXCLUDE_VENDOR, 1,
            "::error::Image pull exclusion has no reason: registry.vendor.example.cn/ai/",
            id="bad-line-added-by-the-pull-request-is-rejected",
        ),
        pytest.param(
            [VENDOR], EXCLUDE_VENDOR, "registry.vendor.example.cn/ai/\n", 0,
            "::warning::Image pull exclusion has no reason: registry.vendor.example.cn/ai/",
            id="bad-line-on-the-base-commit-can-be-repaired",
        ),
    ],
)
def test_pull_request_reads_exclusions_from_base(
    tmp_path, pullable, head_exclusions, base_exclusions, want_rc, want_out
):
    proc, _ = _run_verify(tmp_path, [VENDOR], pullable, head_exclusions, base_exclusions)
    assert proc.returncode == want_rc, proc.stdout + proc.stderr
    assert want_out in proc.stdout.splitlines(), proc.stdout + proc.stderr


def test_merge_group_reads_exclusions_from_base(tmp_path):
    proc, _ = _run_verify(tmp_path, [VENDOR], [], "", EXCLUDE_VENDOR, event="merge_group")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (
        f"::warning::Excluded image not pullable: {VENDOR} (Pull needs a mainland China IP)"
        in proc.stdout.splitlines()
    ), proc.stdout + proc.stderr


def test_shipped_exclusions_are_well_formed(tmp_path):
    # Runs the workflow's own validation. No check that a prefix matches a current
    # image: a new vendor's exclusion has to merge before the PR that adds its image.
    shipped = (REPO_ROOT / IMAGES_DIR / EXCLUSIONS_NAME).read_text()
    proc, _ = _run_verify(tmp_path, [VENDOR], [VENDOR], shipped)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.mark.parametrize(
    "merge_group_base, depth, want_rc, want",
    [
        pytest.param("", 2, 0, "base", id="pull-request-uses-first-parent-of-merge"),
        pytest.param("abc123", 2, 0, "abc123", id="merge-group-uses-base-sha"),
        pytest.param("", 1, 128, None, id="missing-parent-fails"),
    ],
)
def test_resolve_base_commit(tmp_path, merge_group_base, depth, want_rc, want):
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q", "-b", "main")
    _git(src, "commit", "-q", "--allow-empty", "-m", "root")
    _git(src, "checkout", "-q", "-b", "pr")
    _git(src, "commit", "-q", "--allow-empty", "-m", "head")
    _git(src, "checkout", "-q", "main")
    _git(src, "commit", "-q", "--allow-empty", "-m", "base")
    base = _git(src, "rev-parse", "HEAD")
    _git(src, "merge", "-q", "--no-ff", "-m", "merge", "pr")
    _git(tmp_path, "clone", "-q", f"--depth={depth}", src.as_uri(), "co")

    steps = yaml.safe_load(WORKFLOW_PATH.read_text())["jobs"]["verify-component-images"]["steps"]
    script = next(s["run"] for s in steps if s.get("id") == "base")
    out = tmp_path / "out"
    proc = subprocess.run(
        ["bash", "-e", "-c", script], cwd=tmp_path / "co", capture_output=True, text=True,
        env={**os.environ, "MERGE_GROUP_BASE": merge_group_base, "GITHUB_OUTPUT": str(out)},
    )
    assert proc.returncode == want_rc, proc.stderr
    if want:
        assert out.read_text() == f"sha={base if want == 'base' else want}\n"
