#!/usr/bin/env bash
set -Eeuo pipefail

# -----------------------------------------------------------------------------
# e2e-validate-batch-gateway.sh
# -----------------------------------------------------------------------------
# Validates the Batch Gateway guide beyond the default smoke test.
#
# The smoke loop only proves the guide's router serves chat and text
# completions. This script runs the guide's own verification, the verify
# section of guides/batch-serving/batch-gateway/guide.yaml emitted by
# scripts/guide.py: it uploads a two-request input file, creates a batch, and
# fails unless the batch completes with both requests dispatched through
# llm-d-async.
#
# Expects the deploy from
# guides/batch-serving/batch-gateway/scripts/nightly-deploy-gke.sh.
# -----------------------------------------------------------------------------

show_help() {
  cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Options:
  -n, --namespace NAMESPACE   Kubernetes namespace (default: llm-d)
  -m, --model MODEL_ID        Model the smoke loop discovered (logged only; the
                              guide's values map Qwen/Qwen3-32B to its queue)
  -h, --help                  Show help
EOF
  exit 0
}

NAMESPACE="llm-d"
MODEL_ID=""

while [[ $# -gt 0 ]]; do
  case $1 in
    -n|--namespace) NAMESPACE="$2"; shift 2 ;;
    -m|--model)     MODEL_ID="$2"; shift 2 ;;
    -h|--help)      show_help ;;
    *) echo "Unknown option: $1"; show_help ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
VERIFY_SCRIPT="$(mktemp "${TMPDIR:-/tmp}/batch-gateway-verify.XXXXXX")"
trap 'rm -f "${VERIFY_SCRIPT}"' EXIT

echo "Namespace:  ${NAMESPACE}"
echo "Router model: ${MODEL_ID:-not given}"

python3 "${REPO_ROOT}/scripts/guide.py" emit "${REPO_ROOT}/guides/batch-serving/batch-gateway" \
  --context ci \
  --var REPO_ROOT="${REPO_ROOT}" \
  --var NAMESPACE="${NAMESPACE}" \
  --var ACCELERATOR_TYPE=sim \
  env verify.tests > "${VERIFY_SCRIPT}"

echo "=== Running the Batch Gateway guide verification ==="
bash "${VERIFY_SCRIPT}"
