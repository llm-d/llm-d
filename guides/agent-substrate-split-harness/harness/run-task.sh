#!/bin/sh
# Runs one Codex task against the Hands sandbox reached through actor-proxy,
# then an independent verification pass.
#
# Inputs (environment):
#   TASK_DIR     directory of the repository inside the Hands sandbox
#   TASK_PROMPT  instruction for the agent (empty: verification pass only)
#   VERIFY_CMD   shell command whose exit status decides success (optional)
#
# Codex uses its working directory as the cwd of every tool call in the remote
# environment, and it requires that directory to exist locally. The local copy
# stays empty: files are read and written only inside the sandbox.
#
# Output: the Codex JSONL event stream of the task, a line
# `=== split-harness verify ===`, then the event stream of the verification
# pass. The verification pass is a fresh Codex session that runs VERIFY_CMD in
# the same sandbox; scripts/fleet_driver.py reads the exit code of that
# command from its `command_execution` event, not from model text.
set -eu
: "${TASK_DIR:?}"
CODEX_HOME="${CODEX_HOME:-/codex-home}"
mkdir -p "${TASK_DIR}" "${CODEX_HOME}"
# config.toml and environments.toml come from a read-only ConfigMap; Codex
# needs a writable CODEX_HOME for its own state.
cp /etc/codex/config.toml /etc/codex/environments.toml "${CODEX_HOME}/"

# Wait for the actor-proxy sidecar (its startup probe normally gates this).
i=0
until actor-proxy healthcheck; do
  i=$((i + 1)); [ "$i" -lt 60 ] || { echo "actor-proxy not ready" >&2; exit 1; }
  sleep 1
done

run_codex() {
  codex exec --cd "${TASK_DIR}" --skip-git-repo-check --ephemeral --json "$1" </dev/null
}

status=0
if [ -n "${TASK_PROMPT:-}" ]; then
  run_codex "${TASK_PROMPT}" || status=$?
fi

if [ -n "${VERIFY_CMD:-}" ]; then
  echo "=== split-harness verify ==="
  # The model occasionally answers with text instead of a tool call; retry
  # until the command has actually run in the sandbox.
  out="$(mktemp)"
  for attempt in 1 2 3; do
    run_codex "Run exactly this shell command once, in the current directory, and then stop without changing any files: ${VERIFY_CMD}" \
      | tee "${out}" || status=$?
    grep -q '"type":"command_execution"' "${out}" && break
  done
fi
exit "${status}"
