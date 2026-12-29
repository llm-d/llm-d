"""Regression tests for the uncached-concurrency KEDA guide's Prometheus auth."""

import os
from pathlib import Path
import subprocess

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
GUIDE = REPO_ROOT / "guides/workload-autoscaling/keda-epp-uncached-concurrency"
BASE = GUIDE / "pd-disaggregation/base"


@pytest.mark.parametrize("role", ["prefill", "decode"])
def test_every_prometheus_trigger_enables_auth_mode(role: str) -> None:
    """KEDA ignores the TriggerAuthentication CA unless authModes is set."""
    scaled_object = yaml.safe_load((BASE / f"{role}-scaledobject.yaml").read_text())
    triggers = scaled_object["spec"]["triggers"]

    assert triggers
    for trigger in triggers:
        assert trigger["authenticationRef"]["name"] == "prometheus-auth"
        assert trigger["metadata"]["authModes"] == "bearer", trigger["name"]


def _run_prometheus_auth(tmp_path: Path, ca_crt: str) -> tuple[subprocess.CompletedProcess, str]:
    # Stub kubectl: this test must never contact a cluster.
    calls = tmp_path / "calls"
    script = """kubectl() {
  echo "$*" >> "$CALLS"
  case "$1 $2" in
    'create token') echo test-token ;;
    'get configmap') printf '%s' "$CA_CRT" ;;
    *) cat > /dev/null ;;
  esac
}
""" + yaml.safe_load((GUIDE / "guide.yaml").read_text())["deploy"]["prometheus_auth"][0]["run"]
    env = {**os.environ, "CALLS": str(calls), "CA_CRT": ca_crt,
           "NAMESPACE": "test-ns", "MONITORING_NAMESPACE": "test-monitoring"}
    result = subprocess.run(["bash", "--noprofile", "--norc"], input=script,
                            text=True, capture_output=True, env=env, timeout=10)
    return result, calls.read_text() if calls.exists() else ""


def test_prometheus_ca_comes_from_installer_tls_configmap(tmp_path: Path) -> None:
    """The CA must be the one that signed Prometheus's serving cert, not the cluster CA."""
    result, calls = _run_prometheus_auth(tmp_path, "test-ca")

    assert result.returncode == 0, result.stderr
    assert "get configmap prometheus-web-tls-ca -n test-monitoring" in calls
    assert "serviceaccount prometheus" not in calls
    assert "apply -f - -n test-ns" in calls


def test_prometheus_auth_aborts_on_empty_ca(tmp_path: Path) -> None:
    """An empty CA would silently recreate the x509 failure, so no Secret may be applied."""
    result, calls = _run_prometheus_auth(tmp_path, "")

    assert result.returncode != 0
    assert "CA_CRT" in result.stderr
    assert "apply" not in calls
