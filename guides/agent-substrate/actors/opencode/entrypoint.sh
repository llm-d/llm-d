#!/bin/sh
# Renders OpenCode config from ActorTemplate environment variables, starts
# `opencode serve` on 127.0.0.1:4096 in `/workspace`, waits for `/global/health`,
# and execs the 2-port actor adapter (`:80`, `:8081`, loopback `:8082`).
set -eu

: "${API_SERVER_KEY:?API_SERVER_KEY must be set}"
: "${MODEL_BASE_URL:?MODEL_BASE_URL must be set, e.g. http://agent-substrate-epp.llm-d-agent-substrate.svc.cluster.local:80/v1}"
export MODEL_NAME="${MODEL_NAME:-Qwen/Qwen3-32B}"
export MAX_TOKENS="${MAX_TOKENS:-4096}"
export CONTEXT_LENGTH="${CONTEXT_LENGTH:-65536}"

export HOME=/data
export XDG_DATA_HOME=/data/.local/share
export XDG_CONFIG_HOME=/data/.config
export XDG_STATE_HOME=/data/.local/state
export XDG_CACHE_HOME=/data/.cache
export OPENCODE_CONFIG=/data/.config/opencode/opencode.json
export OPENCODE_DISABLE_AUTOUPDATE=1
export OPENCODE_DISABLE_MODELS_FETCH=1
export OPENCODE_DISABLE_LSP_DOWNLOAD="${OPENCODE_DISABLE_LSP_DOWNLOAD:-1}"
export OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER=1
export OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS="${OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS:-300000}"
export OPENCODE_DISABLE_TERMINAL_TITLE=1
export OPENCODE_PERMISSION='{"*":"allow","question":"deny","plan_enter":"deny","plan_exit":"deny"}'

OPENCODE_HOST="${OPENCODE_HOST:-127.0.0.1}"
OPENCODE_PORT="${OPENCODE_PORT:-4096}"
export OPENCODE_BASE_URL="http://${OPENCODE_HOST}:${OPENCODE_PORT}"

mkdir -p /workspace /data /data/.config/opencode /data/.local/share /data/.local/state /data/.cache

python3 - <<'EOF'
import json
import os
import tempfile

model_name = os.environ["MODEL_NAME"].strip()
if not model_name:
    raise SystemExit("MODEL_NAME must not be empty")

try:
    context_length = int(os.environ["CONTEXT_LENGTH"])
    max_tokens = int(os.environ["MAX_TOKENS"])
except ValueError as exc:
    raise SystemExit(f"CONTEXT_LENGTH and MAX_TOKENS must be integers: {exc}") from exc

if context_length <= 0 or max_tokens <= 0:
    raise SystemExit("CONTEXT_LENGTH and MAX_TOKENS must be positive integers")

with open("/opt/opencode/opencode.json.tmpl", encoding="utf-8") as src_f:
    raw_tmpl = src_f.read()

rendered = (
    raw_tmpl
    .replace("${MODEL_NAME}", json.dumps(model_name)[1:-1])
    .replace("${CONTEXT_LENGTH}", str(context_length))
    .replace("${MAX_TOKENS}", str(max_tokens))
)

# Validate rendered JSON before writing atomically.
json.loads(rendered)

dst = os.environ["OPENCODE_CONFIG"]
parent = os.path.dirname(dst)
os.makedirs(parent, exist_ok=True)
fd, tmp_path = tempfile.mkstemp(prefix=".opencode.json.", dir=parent)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as dst_f:
        dst_f.write(rendered)
        dst_f.flush()
        os.fsync(dst_f.fileno())
    os.replace(tmp_path, dst)
except BaseException:
    try:
        os.unlink(tmp_path)
    except OSError:
        pass
    raise
EOF

cd /workspace
env -u API_SERVER_KEY opencode serve --hostname "${OPENCODE_HOST}" --port "${OPENCODE_PORT}" &
OPENCODE_PID="$!"

# Wait for opencode serve /global/health to report HTTP 200 before exposing :80/:8081.
WAIT_ATTEMPTS=0
MAX_WAIT_ATTEMPTS=120
while [ "${WAIT_ATTEMPTS}" -lt "${MAX_WAIT_ATTEMPTS}" ]; do
  if ! kill -0 "${OPENCODE_PID}" 2>/dev/null; then
    wait "${OPENCODE_PID}" || true
    echo "[opencode-entrypoint] opencode serve exited during startup" >&2
    exit 1
  fi
  if curl -fsS --max-time 2 "${OPENCODE_BASE_URL}/global/health" >/dev/null 2>&1; then
    break
  fi
  WAIT_ATTEMPTS=$((WAIT_ATTEMPTS + 1))
  sleep 0.5
done

if ! curl -fsS --max-time 2 "${OPENCODE_BASE_URL}/global/health" >/dev/null 2>&1; then
  echo "[opencode-entrypoint] timed out waiting for ${OPENCODE_BASE_URL}/global/health" >&2
  kill -TERM "${OPENCODE_PID}" 2>/dev/null || true
  wait "${OPENCODE_PID}" 2>/dev/null || true
  exit 1
fi

exec python3 /opt/opencode/adapter.py --opencode-pid "${OPENCODE_PID}"
