#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

kubectl() {
  return 0
}
export -f kubectl

curl() {
  return 1
}
export -f curl

fail() {
  printf 'FAIL: %s\n' "$*" >&2
  exit 1
}

assert_contains() {
  local label="$1"
  local haystack="$2"
  local needle="$3"
  if [[ "${haystack}" != *"${needle}"* ]]; then
    fail "${label}: expected output to contain '${needle}', got: ${haystack}"
  fi
}

run_sourced_case() {
  local label="$1"
  local expected_status="$2"
  local expected_output="$3"
  shift 3

  local output subshell_rc=0
  output="$(SCRIPT_DIR="${SCRIPT_DIR}" NAMESPACE=test-ns bash -c '
    source "${SCRIPT_DIR}/prepare-inference.sh" "$@"
    rc=$?
    printf "\n__STATUS__=%d\n__ALIVE__\n" "${rc}"
  ' _ "$@" 2>&1)" || subshell_rc=$?

  if [[ "${subshell_rc}" -ne 0 ]]; then
    fail "${label}: subshell exited with status ${subshell_rc} (caller shell likely terminated); output: ${output}"
  fi
  assert_contains "${label}" "${output}" "__ALIVE__"
  assert_contains "${label}" "${output}" "__STATUS__=${expected_status}"
  assert_contains "${label}" "${output}" "${expected_output}"
}

# 1. Sourced with empty kubectl output: error printed, status 1, calling shell stays alive.
run_sourced_case "sourced missing gateway" 1 "Error, could not find the Gateway"

# 2. Sourced with -h: usage printed, status 0, calling shell stays alive.
run_sourced_case "sourced -h" 0 "Usage:" -h

# 3. Sourced with unknown option: usage/error printed, status 2, calling shell stays alive.
run_sourced_case "sourced unknown short option" 2 "Unknown option -z" -z
run_sourced_case "sourced unknown long option" 2 "Unknown option --bogus" --bogus

# 4. Sourced -h twice in the same shell: both print usage and return 0 (OPTIND reset), shell stays alive.
twice_rc=0
twice_output="$(SCRIPT_DIR="${SCRIPT_DIR}" NAMESPACE=test-ns bash -c '
  source "${SCRIPT_DIR}/prepare-inference.sh" -h
  rc1=$?
  printf "\n__BETWEEN__\n"
  source "${SCRIPT_DIR}/prepare-inference.sh" -h
  rc2=$?
  printf "\n__STATUS__=%d,%d\n__ALIVE__\n" "${rc1}" "${rc2}"
' 2>&1)" || twice_rc=$?

if [[ "${twice_rc}" -ne 0 ]]; then
  fail "sourced -h twice: subshell exited with status ${twice_rc}; output: ${twice_output}"
fi
assert_contains "sourced -h twice" "${twice_output}" "__ALIVE__"
assert_contains "sourced -h twice" "${twice_output}" "__STATUS__=0,0"
first_output="${twice_output%%__BETWEEN__*}"
second_output="${twice_output#*__BETWEEN__}"
assert_contains "sourced -h twice (first run)" "${first_output}" "Usage:"
assert_contains "sourced -h twice (second run)" "${second_output}" "Usage:"

# 5. Executed directly with empty kubectl output: exits 1.
direct_err_rc=0
direct_err_output="$(NAMESPACE=test-ns bash "${SCRIPT_DIR}/prepare-inference.sh" 2>&1)" || direct_err_rc=$?
if [[ "${direct_err_rc}" -ne 1 ]]; then
  fail "direct execution missing gateway: expected status 1, got ${direct_err_rc}; output: ${direct_err_output}"
fi
assert_contains "direct execution missing gateway" "${direct_err_output}" "Error, could not find the Gateway"

# 6. Executed directly with -h: exits 0.
direct_help_rc=0
direct_help_output="$(NAMESPACE=test-ns bash "${SCRIPT_DIR}/prepare-inference.sh" -h 2>&1)" || direct_help_rc=$?
if [[ "${direct_help_rc}" -ne 0 ]]; then
  fail "direct execution -h: expected status 0, got ${direct_help_rc}; output: ${direct_help_output}"
fi
assert_contains "direct execution -h" "${direct_help_output}" "Usage:"
