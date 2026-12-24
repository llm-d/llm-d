#!/usr/bin/env bash
# Verifies how install-prometheus-grafana.sh sizes the stack when a Prometheus
# operator already runs in another namespace. The installer reads the
# operator's version from its image tag and falls back to Prometheus v2.54.1
# and chart 62.7.0 when the tag carries no vX.Y.Z version.
#
# The installer runs for real against the stub binaries in tests/bin, so no
# cluster is required. STUB_OPERATOR_IMAGE makes the kubectl stub report an
# operator pod with that image.

set -euo pipefail

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPOSITORY="$(cd "${TEST_DIR}/../../../.." && pwd)"
INSTALLER="${REPOSITORY}/guides/recipes/observability/install-prometheus-grafana.sh"
STUB_DIR="${TEST_DIR}/bin"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/llm-d-existing-operator-test.XXXXXX")"
trap 'rm -rf "$WORK_DIR"' EXIT

FAILURES=0

check_contains() { # description file text
  if grep -F -- "$3" "$2" >/dev/null; then
    printf '  ok   %s\n' "$1"
  else
    printf '  FAIL %s: [%s] not in %s\n' "$1" "$3" "$2"
    FAILURES=$((FAILURES + 1))
  fi
}

check_lacks() { # description file text
  if grep -F -- "$3" "$2" >/dev/null; then
    printf '  FAIL %s: [%s] unexpectedly in %s\n' "$1" "$3" "$2"
    FAILURES=$((FAILURES + 1))
  else
    printf '  ok   %s\n' "$1"
  fi
}

check_exit_zero() { # description name
  local status
  status="$(cat "${WORK_DIR}/$2.status")"
  if [[ "$status" == 0 ]]; then
    printf '  ok   %s\n' "$1"
  else
    printf '  FAIL %s: installer exited %s\n' "$1" "$status"
    FAILURES=$((FAILURES + 1))
  fi
}

# render NAME IMAGE runs the installer against an operator running IMAGE and
# leaves its output in NAME.log, the commands that changed the cluster in
# NAME.mutations and the values file helm received in NAME.yaml.
render() {
  local name="$1" image="$2" status=0
  : > "${WORK_DIR}/${name}.stub"
  : > "${WORK_DIR}/${name}.mutations"
  env \
    PATH="${STUB_DIR}:/usr/bin:/bin" \
    STUB_COMMAND=unused \
    STUB_LOG="${WORK_DIR}/${name}.stub" \
    STUB_MUTATIONS="${WORK_DIR}/${name}.mutations" \
    STUB_CAPTURE_VALUES="${WORK_DIR}/${name}.yaml" \
    STUB_OPERATOR_IMAGE="$image" \
    bash "$INSTALLER" >"${WORK_DIR}/${name}.log" 2>&1 || status=$?
  echo "$status" > "${WORK_DIR}/${name}.status"
  : >> "${WORK_DIR}/${name}.yaml"
}

echo "operator image tag without a vX.Y.Z version"
render untagged "quay.io/prometheus-operator/prometheus-operator:latest"
check_exit_zero "installer succeeds" untagged
check_lacks "installer does not abort" "${WORK_DIR}/untagged.log" "unbound variable"
check_contains "says the version is unknown" "${WORK_DIR}/untagged.log" "Could not detect operator version"
check_contains "installs the stack" "${WORK_DIR}/untagged.mutations" "args=[install][llmd]"
check_contains "pins chart 62.7.0" "${WORK_DIR}/untagged.mutations" "[--version][62.7.0]"
check_contains "pins Prometheus v2.54.1" "${WORK_DIR}/untagged.yaml" "tag: v2.54.1"
check_contains "disables the bundled operator" "${WORK_DIR}/untagged.yaml" "prometheusOperator:"

echo "operator image pinned by digest"
render digest "quay.io/prometheus-operator/prometheus-operator@sha256:$(printf '%064d' 0)"
check_exit_zero "installer succeeds" digest
check_contains "says the version is unknown" "${WORK_DIR}/digest.log" "Could not detect operator version"
check_contains "pins chart 62.7.0" "${WORK_DIR}/digest.mutations" "[--version][62.7.0]"

echo "operator older than v0.77"
render old "quay.io/prometheus-operator/prometheus-operator:v0.75.0"
check_exit_zero "installer succeeds" old
check_contains "reads the version" "${WORK_DIR}/old.log" "Operator v0.75.0 detected"
check_contains "pins chart 62.7.0" "${WORK_DIR}/old.mutations" "[--version][62.7.0]"
check_contains "pins Prometheus v2.54.1" "${WORK_DIR}/old.yaml" "tag: v2.54.1"

echo "operator at v0.77 or later"
render new "quay.io/prometheus-operator/prometheus-operator:v0.80.0"
check_exit_zero "installer succeeds" new
check_contains "reads the version" "${WORK_DIR}/new.log" "Operator v0.80.0 supports Prometheus v3.x"
check_contains "installs the stack" "${WORK_DIR}/new.mutations" "args=[install][llmd]"
check_lacks "keeps the default chart version" "${WORK_DIR}/new.mutations" "[--version]"
check_lacks "keeps the default Prometheus image" "${WORK_DIR}/new.yaml" "tag: v2.54.1"

echo
if ((FAILURES > 0)); then
  echo "${FAILURES} assertion(s) failed"
  exit 1
fi
echo "all assertions passed"
