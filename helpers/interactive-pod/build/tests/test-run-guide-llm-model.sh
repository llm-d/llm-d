#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK_DIR="$(mktemp -d)"
trap 'rm -rf "${WORK_DIR}"' EXIT
export GUIDELLM_LOG="${WORK_DIR}/guidellm.log"

kubectl() {
  case "${1-} ${2-}" in
    'get gateway') printf '%s\n' '10.0.0.1' ;;
    *) return 1 ;;
  esac
}
export -f kubectl

curl() {
  printf '%s\n' "${CURL_BODY-}"
  # real curl reports its own failures on stderr
  [[ "${CURL_RC:-0}" -eq 0 ]] || echo "curl: (${CURL_RC}) request failed" >&2
  return "${CURL_RC:-0}"
}
export -f curl

guidellm() {
  printf '%s\n' "$*" >>"${GUIDELLM_LOG}"
}
export -f guidellm

# case name | curl body | curl rc | expected script result
cases=(
  'empty data|{"data":[]}|0|fail'
  'error json|{"error":{"message":"no healthy upstream"}}|0|fail'
  'null id|{"data":[{"id":null}]}|0|fail'
  'curl failure||22|fail'
  'happy path|{"data":[{"id":"served-model"}]}|0|pass'
)

failures=0
for entry in "${cases[@]}"; do
  IFS='|' read -r name body rc want <<<"${entry}"
  : >"${GUIDELLM_LOG}"
  status=0
  CURL_BODY="${body}" CURL_RC="${rc}" NAMESPACE=test-ns \
    bash "${SCRIPT_DIR}/run-guide-llm.sh" >/dev/null 2>"${WORK_DIR}/stderr" || status=$?
  calls="$(cat "${GUIDELLM_LOG}")"

  if [[ "${want}" == pass ]]; then
    [[ "${status}" -eq 0 ]] || { echo "FAIL: ${name}: exit ${status}, want 0"; failures=$((failures + 1)); }
    [[ "${calls}" == *'--model served-model'* ]] || { echo "FAIL: ${name}: guidellm args '${calls}' lack --model served-model"; failures=$((failures + 1)); }
    continue
  fi
  [[ "${status}" -ne 0 ]] || { echo "FAIL: ${name}: exit 0, want non-zero"; failures=$((failures + 1)); }
  [[ -z "${calls}" ]] || { echo "FAIL: ${name}: guidellm called: ${calls}"; failures=$((failures + 1)); }
  grep -q 'no model' "${WORK_DIR}/stderr" || { echo "FAIL: ${name}: stderr lacks 'no model': $(cat "${WORK_DIR}/stderr")"; failures=$((failures + 1)); }
done

[[ "${failures}" -eq 0 ]] || { echo "${failures} failure(s)"; exit 1; }
echo "PASS"
