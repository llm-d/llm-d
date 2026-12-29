"""Run the calibration scripts against a fake kubectl to check how they read Job logs."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "guides/recipes/router/calibration/calibrate.sh"
FAILED_POD = "Traceback (most recent call last):\nRuntimeError: HTTP 503 Service Unavailable\n"
GOOD_POD = "warmup done\nPEAK_PREFILL_THROUGHPUT=12345\n"
RESULT = "Measured peakPrefillThroughput = 12345 tokens/sec"
NO_RESULT = "ERROR: Job completed but didn't emit a PEAK_PREFILL_THROUGHPUT= line"
NO_SUCCEEDED_POD = "ERROR: Job completed but no Succeeded pod was found for Job UID uid-1"

# Pods are calibrate-peak-throughput-<index into FAKE_POD_LOGS>, oldest first.
# `logs job/<name>` reads the oldest pod, as real kubectl does once every pod has
# finished. `get pods` answers only the Job's controller-uid plus phase=Succeeded
# query. A pod whose log file is missing fails to read, like a pod on a lost node.
# A log without a final newline was cut off mid-line: it prints, then exits 1.
FAKE_KUBECTL = """#!/bin/bash
IFS=: read -ra pods <<< "$FAKE_POD_LOGS"
case "$1 $2" in
  "wait --for=condition=complete") echo uid-1 ;;
  "get pods")
    [[ "$*" == *"-l batch.kubernetes.io/controller-uid=uid-1"* && "$*" == *"--field-selector=status.phase=Succeeded"* ]] || exit 3
    if [[ -n "$FAKE_SUCCEEDED" ]]; then echo "pod/calibrate-peak-throughput-$FAKE_SUCCEEDED"; fi ;;
  logs*)
    target="${@: -1}"
    case "$target" in
      pod/calibrate-peak-throughput-*)
        log="${pods[${target##*-}]}"
        cat "$log" && [[ -z $(tail -c1 "$log") ]] || exit 1 ;;
      job/calibrate-peak-throughput) cat "${pods[0]}" ;;
      *) exit 3 ;;
    esac ;;
esac
"""


@pytest.mark.parametrize(
    "pod_logs, succeeded, returncode, expected",
    [
        ([FAILED_POD, GOOD_POD], "1", 0, RESULT),
        ([None, GOOD_POD], "1", 0, RESULT),
        ([GOOD_POD], "0", 0, RESULT),
        ([GOOD_POD], "", 1, NO_SUCCEEDED_POD),
        ([FAILED_POD], "0", 1, NO_RESULT),
        (["PEAK_PREFILL_THROUGHPUT=123"], "0", 1, "Waiting for Job to complete"),
    ],
    ids=[
        "retry-after-failed-pod",
        "failed-pod-logs-unreadable",
        "single-successful-pod",
        "no-succeeded-pod-fails",
        "succeeded-pod-without-result",
        "succeeded-pod-log-read-cut-off",
    ],
)
def test_calibrate_reads_result_from_succeeded_pod(
    tmp_path: Path, pod_logs: list[str | None], succeeded: str, returncode: int, expected: str
) -> None:
    if shutil.which("envsubst") is None:
        pytest.skip("envsubst not installed")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    kubectl = bin_dir / "kubectl"
    kubectl.write_text(FAKE_KUBECTL)
    kubectl.chmod(0o755)
    paths = []
    for i, log in enumerate(pod_logs):
        path = tmp_path / f"pod-{i}.log"
        if log is not None:
            path.write_text(log)
        paths.append(str(path))

    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_POD_LOGS": ":".join(paths),
        "FAKE_SUCCEEDED": succeeded,
        "VLLM_ENDPOINT": "http://127.0.0.1:1",
        "NAMESPACE": "test-ns",
        "GUIDE_NAME": tmp_path.name,
        "TMPDIR": str(tmp_path),
    }
    result = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30
    )

    assert result.returncode == returncode, result.stdout + result.stderr
    assert expected in result.stdout, result.stdout + result.stderr
    if returncode != 0:
        assert "Measured peakPrefillThroughput" not in result.stdout


DELTA_SCRIPT = ROOT / "guides/recipes/router/calibration/calibrate-min-cached-token-delta.sh"
# The first `logs` call prints FAKE_LOG, and exits 1 if it has no final newline,
# like a log stream cut off mid-line. If FAKE_LOG_LATER is set, every later call
# prints it and exits 1.
FAKE_DELTA_KUBECTL = """#!/bin/bash
case "$1" in
  get) printf 'pod-a 10.0.0.1 True\\npod-b 10.0.0.2 True\\n' ;;
  logs)
    echo x >> "$FAKE_LOG_CALLS"
    if [[ $(wc -l < "$FAKE_LOG_CALLS") -gt 1 && -n "${FAKE_LOG_LATER+set}" ]]; then
      printf '%b' "$FAKE_LOG_LATER"; exit 1
    fi
    printf '%b' "$FAKE_LOG"
    [[ "$FAKE_LOG" == *'\\n' ]] || exit 1 ;;
esac
"""


@pytest.mark.parametrize(
    "log, later_log, returncode, expected",
    [
        ("sweep done\\nMIN_CACHED_TOKEN_DELTA=4096\\n", None, 0, "minCachedTokenDelta: 4096\n"),
        ("sweep done\\n", None, 1, "ERROR: Job completed but emitted no MIN_CACHED_TOKEN_DELTA= line"),
        ("sweep done\\nMIN_CACHED_TOKEN_DELTA=409", None, 1, "Waiting for"),
        (
            "sweep done\\nMIN_CACHED_TOKEN_DELTA=4096\\n",
            "sweep done\\nMIN_CACHED_TOKEN_DELTA=409",
            0,
            "minCachedTokenDelta: 4096\n",
        ),
    ],
    ids=["result-line-present", "result-line-missing", "first-log-read-truncated", "second-log-read-truncated"],
)
def test_delta_calibration_reports_missing_result_line(
    tmp_path: Path, log: str, later_log: str | None, returncode: int, expected: str
) -> None:
    if shutil.which("envsubst") is None:
        pytest.skip("envsubst not installed")
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(FAKE_DELTA_KUBECTL)
    kubectl.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "FAKE_LOG": log,
        "FAKE_LOG_CALLS": str(tmp_path / "log-calls"),
        "NAMESPACE": "test-ns",
        "POD_SELECTOR": "app=test",
        "MODEL_NAME": "test-model",
        "TMPDIR": str(tmp_path),
        **({"FAKE_LOG_LATER": later_log} if later_log is not None else {}),
    }
    result = subprocess.run(
        ["bash", str(DELTA_SCRIPT)], env=env, capture_output=True, text=True, timeout=30
    )

    assert result.returncode == returncode, result.stdout + result.stderr
    assert expected in result.stdout, result.stdout + result.stderr
    assert (tmp_path / "calibrate-min-cached-token-delta.yaml").is_file()
    if returncode != 0:
        assert "minCachedTokenDelta:" not in result.stdout
