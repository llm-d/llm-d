#!/usr/bin/env bash

set -euo pipefail

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPOSITORY="$(cd "${TEST_DIR}/../../../.." && pwd)"
INSTALLER="${REPOSITORY}/guides/recipes/observability/install-prometheus-grafana.sh"
TLS_HELPER="${REPOSITORY}/guides/recipes/observability/generate-prometheus-tls-certs.sh"
OPENCOST_INSTALLER="${REPOSITORY}/guides/recipes/observability/inferencecost/install-opencost.sh"
STUB_DIR="${TEST_DIR}/bin"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/llm-d-kubeconfig-test.XXXXXX")"
WORK_DIR="$(cd "$WORK_DIR" && pwd)"
trap 'rm -rf "$WORK_DIR"' EXIT

SELECTED_KUBECONFIG="${WORK_DIR}/selected kubeconfig"
AMBIENT_KUBECONFIG="${WORK_DIR}/ambient kubeconfig"
touch "$SELECTED_KUBECONFIG" "$AMBIENT_KUBECONFIG"

assert_contains() {
  local file="$1"
  local expected="$2"
  grep -F -- "$expected" "$file" >/dev/null || {
    printf 'FAIL: expected [%s] in %s\n' "$expected" "$file" >&2
    exit 1
  }
}

assert_all_selected() {
  local file="$1"
  local line
  local count=0
  while IFS= read -r line; do
    [[ "$line" == command=* ]] || continue
    count=$((count + 1))
    [[ "$line" == *"kubeconfig=[${SELECTED_KUBECONFIG}]"* ]] || {
      printf 'FAIL: wrong selected kubeconfig: %s\n' "$line" >&2
      exit 1
    }
  done < "$file"
  [[ "$count" -gt 0 ]] || { printf 'FAIL: no client command recorded\n' >&2; exit 1; }
}

run_installer() {
  local mode="$1"
  local log_file="$2"
  local mutation_file="$3"
  shift 3
  env \
    PATH="${STUB_DIR}:/usr/bin:/bin" \
    STUB_COMMAND=unused \
    STUB_MODE="$mode" \
    STUB_LOG="$log_file" \
    STUB_MUTATIONS="$mutation_file" \
    SELECTED_KUBECONFIG="$SELECTED_KUBECONFIG" \
    KUBECONFIG="$AMBIENT_KUBECONFIG" \
    bash "$INSTALLER" "$@"
}

# A selected target that fails reachability must stop before any mutation.
selected_failure_log="${WORK_DIR}/selected-failure.log"
selected_failure_mutations="${WORK_DIR}/selected-failure.mutations"
: > "$selected_failure_log"
: > "$selected_failure_mutations"
set +e
run_installer selected-fails "$selected_failure_log" "$selected_failure_mutations" \
  -g "$SELECTED_KUBECONFIG" -c >/dev/null 2>&1
status=$?
set -e
[[ "$status" -ne 0 ]] || { printf 'FAIL: selected reachability unexpectedly succeeded\n' >&2; exit 1; }
assert_contains "$selected_failure_log" "command=kubectl kubeconfig=[${SELECTED_KUBECONFIG}] args=[cluster-info]"
[[ ! -s "$selected_failure_mutations" ]] || { printf 'FAIL: mutation after reachability failure\n' >&2; exit 1; }
printf '%s\n' 'PASS selected target controls validation and prevents mutation.'

# CRD-only uses the selected file for both clients, including a path with spaces.
selected_log="${WORK_DIR}/selected.log"
selected_mutations="${WORK_DIR}/selected.mutations"
: > "$selected_log"
: > "$selected_mutations"
run_installer success "$selected_log" "$selected_mutations" -g "$SELECTED_KUBECONFIG" -c >/dev/null 2>&1
assert_all_selected "$selected_log"
assert_contains "$selected_log" "command=helm kubeconfig=[${SELECTED_KUBECONFIG}] args=[show][crds][prometheus-community/kube-prometheus-stack]"
assert_contains "$selected_log" "command=kubectl kubeconfig=[${SELECTED_KUBECONFIG}] args=[apply][--server-side][--validate=false][-f][-]"
printf '%s\n' 'PASS selected kubeconfig is inherited by helm and kubectl.'

# Without -g, an ambient KUBECONFIG remains effective.
ambient_log="${WORK_DIR}/ambient.log"
ambient_mutations="${WORK_DIR}/ambient.mutations"
: > "$ambient_log"
: > "$ambient_mutations"
run_installer success "$ambient_log" "$ambient_mutations" -c >/dev/null 2>&1
assert_contains "$ambient_log" "command=kubectl kubeconfig=[${AMBIENT_KUBECONFIG}] args=[cluster-info]"
assert_contains "$ambient_log" "command=helm kubeconfig=[${AMBIENT_KUBECONFIG}] args=[repo][list]"
printf '%s\n' 'PASS ambient kubeconfig is preserved without -g.'

# The TLS helper changes directory before Kubernetes calls; its selected target
# must still be inherited, and certificate paths may contain spaces.
tls_log="${WORK_DIR}/tls.log"
tls_mutations="${WORK_DIR}/tls.mutations"
openssl_log="${WORK_DIR}/openssl.log"
cert_dir="${WORK_DIR}/tls certs"
: > "$tls_log"
: > "$tls_mutations"
: > "$openssl_log"
env \
  PATH="${STUB_DIR}:/usr/bin:/bin" \
  STUB_MODE=tls \
  STUB_LOG="$tls_log" \
  STUB_MUTATIONS="$tls_mutations" \
  STUB_OPENSSL_LOG="$openssl_log" \
  KUBECONFIG="$AMBIENT_KUBECONFIG" \
  bash "$TLS_HELPER" -g "$SELECTED_KUBECONFIG" -d "$cert_dir" >/dev/null 2>&1
assert_all_selected "$tls_log"
assert_contains "$tls_log" "command=kubectl kubeconfig=[${SELECTED_KUBECONFIG}] args=[create][secret][generic][prometheus-web-tls]"
assert_contains "$tls_log" "command=kubectl kubeconfig=[${SELECTED_KUBECONFIG}] args=[create][configmap][prometheus-web-tls-ca]"
printf '%s\n' 'PASS TLS helper retains the selected target after changing directory.'

for directory_case in relative environment cdpath absolute; do
  case_dir="${WORK_DIR}/${directory_case}"
  mkdir -p "$case_dir"
  case_dir="$(cd "$case_dir" && pwd)"
  case_log="${case_dir}/commands.log"
  case_mutations="${case_dir}/mutations.log"
  : > "$case_log"
  : > "$case_mutations"
  (
    cd "$case_dir"
    export PATH="${STUB_DIR}:/usr/bin:/bin"
    export STUB_MODE=tls STUB_LOG="$case_log" STUB_MUTATIONS="$case_mutations"
    export STUB_OPENSSL_LOG="$openssl_log" KUBECONFIG="$AMBIENT_KUBECONFIG"
    export STUB_CERT_DIR="${case_dir}/cert files"
    export STUB_TLS_EXISTING=false
    unset CDPATH
    case "$directory_case" in
      environment)
        CERT_DIR='cert files' bash "$TLS_HELPER" >/dev/null
        ;;
      cdpath)
        CDPATH="$case_dir" bash "$TLS_HELPER" -d 'cert files' >/dev/null
        ;;
      absolute)
        bash "$TLS_HELPER" -d "$STUB_CERT_DIR" >/dev/null
        ;;
      relative)
        STUB_TLS_EXISTING=true bash "$TLS_HELPER" -d 'cert files' >/dev/null
        ;;
    esac
  )
  assert_contains "$case_mutations" 'args=[create][secret][generic][prometheus-web-tls]'
  assert_contains "$case_mutations" 'args=[create][configmap][prometheus-web-tls-ca]'
  assert_contains "$case_log" "[--from-file=tls.crt=${case_dir}/cert files/tls.crt]"
  assert_contains "$case_log" "[--from-file=tls.key=${case_dir}/cert files/tls.key]"
  assert_contains "$case_log" "[--from-file=ca.crt=${case_dir}/cert files/ca.crt]"
  if [[ "$directory_case" == relative ]]; then
    assert_contains "$case_mutations" 'args=[delete][secret][prometheus-web-tls]'
    assert_contains "$case_mutations" 'args=[delete][configmap][prometheus-web-tls-ca]'
  elif grep -F 'args=[delete]' "$case_mutations" >/dev/null; then
    printf 'FAIL: unexpected deletion for %s\n' "$directory_case" >&2
    exit 1
  fi
  printf 'PASS TLS certificate directory: %s\n' "$directory_case"
done

# A relative selection must remain usable after the helper changes directory.
relative_log="${WORK_DIR}/relative.log"
relative_mutations="${WORK_DIR}/relative.mutations"
: > "$relative_log"
: > "$relative_mutations"
(
  cd "$WORK_DIR"
  env \
    PATH="${STUB_DIR}:/usr/bin:/bin" \
    STUB_MODE=tls \
    STUB_LOG="$relative_log" \
    STUB_MUTATIONS="$relative_mutations" \
    STUB_OPENSSL_LOG="$openssl_log" \
    KUBECONFIG="$AMBIENT_KUBECONFIG" \
    bash "$TLS_HELPER" -g 'selected kubeconfig' -d "${WORK_DIR}/relative certs" >/dev/null 2>&1
)
assert_all_selected "$relative_log"
assert_contains "$relative_log" "args=[create][secret][generic][prometheus-web-tls]"
assert_contains "$relative_log" "args=[create][configmap][prometheus-web-tls-ca]"
printf '%s\n' 'PASS relative kubeconfig remains usable after changing directory.'

# The OpenCost installer and the Prometheus install it delegates to must both
# use the selected file. A curl stub answers the Prometheus readiness queries,
# and an lsof stub keeps the stale port-forward cleanup off real host ports.
opencost_bin="${WORK_DIR}/opencost-bin"
opencost_log="${WORK_DIR}/opencost.log"
opencost_mutations="${WORK_DIR}/opencost.mutations"
mkdir -p "$opencost_bin"
printf '%s\n' '#!/usr/bin/env bash' "echo '{\"data\":{\"result\":[{\"value\":[0,\"1\"]}]}}'" > "${opencost_bin}/curl"
printf '%s\n' '#!/usr/bin/env bash' > "${opencost_bin}/lsof"
chmod +x "${opencost_bin}/curl" "${opencost_bin}/lsof"
: > "$opencost_log"
: > "$opencost_mutations"
env \
  PATH="${opencost_bin}:${STUB_DIR}:/usr/bin:/bin" \
  STUB_LOG="$opencost_log" \
  STUB_MUTATIONS="$opencost_mutations" \
  KUBECONFIG="$AMBIENT_KUBECONFIG" \
  bash "$OPENCOST_INSTALLER" -g "$SELECTED_KUBECONFIG" --install-prometheus -y >/dev/null 2>&1
assert_all_selected "$opencost_log"
assert_contains "$opencost_mutations" "command=helm kubeconfig=[${SELECTED_KUBECONFIG}] args=[install][llmd]"
assert_contains "$opencost_mutations" "command=helm kubeconfig=[${SELECTED_KUBECONFIG}] args=[install][opencost-llm-d-monitoring]"
printf '%s\n' 'PASS OpenCost installer installs Prometheus on the selected target.'

printf '%s\n' 'All kubeconfig-targeting tests passed.'
