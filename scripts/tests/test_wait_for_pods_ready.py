"""Run guides/scripts/wait-for-pods-ready.sh against a fake kubectl executable."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "guides/scripts/wait-for-pods-ready.sh"

# PODS holds one "<name> <phase> <Ready condition>" line per pod. Like the API
# server, the fake drops the phases that a status.phase!= selector excludes.
FAKE_KUBECTL = """#!/usr/bin/env bash
pods="$PODS"
for arg in "$@"; do
  case "$arg" in
    --field-selector=*)
      for term in $(tr ',' ' ' <<<"${arg#--field-selector=}"); do
        pods=$(grep -v " ${term#status.phase!=} " <<<"$pods")
      done ;;
  esac
done
case "$*" in
  *jsonpath*) awk 'NF {print $3}' <<<"$pods" ;;
  *) awk 'NF {print $1, $2}' <<<"$pods" ;;
esac
"""


@pytest.mark.parametrize(
    ("pods", "code", "count"),
    [
        (["web-1 Running True", "web-2 Running True"], 0, "2/2"),
        (["web-0 Failed False", "web-1 Running True", "web-2 Running True"], 0, "2/2"),
        (["job-0 Succeeded False", "web-1 Running True"], 0, "1/1"),
        (["web-0 Failed False", "web-1 Running False"], 1, "0/1"),
        (["web-1 Pending False", "web-2 Running True"], 1, "1/2"),
        (["web-0 Failed False"], 1, "0/0"),
    ],
)
def test_only_unfinished_pods_have_to_be_ready(tmp_path, pods, code, count):
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(FAKE_KUBECTL)
    kubectl.chmod(0o755)

    # With -t 0 the script looks once and does not sleep.
    result = subprocess.run(
        ["bash", str(SCRIPT), "-l", "app=web", "-n", "ns", "-t", "0"],
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "PODS": "\n".join(pods)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert f"Ready: {count}\n" in result.stdout
    assert result.returncode == code, result.stdout + result.stderr
