#!/bin/bash
# -*- indent-tabs-mode: nil; tab-width: 2; sh-indentation: 2; -*-

# This is a script to automate installation and removal of the Gateway API and Gateway API Inference Extension CRDs

set +x
set -e
set -o pipefail

if [ -z "$(command -v kubectl)" ]; then
  echo "This script depends on \`kubectl\`. Please install it."
  exit 1
fi

# Logging functions and ASCII colour helpers.
COLOR_RESET=$'\e[0m'
COLOR_GREEN=$'\e[32m'
COLOR_RED=$'\e[31m'

log_success() {
  echo "${COLOR_GREEN}✅ $*${COLOR_RESET}"
}

log_error() {
  echo "${COLOR_RED}❌ $*${COLOR_RESET}" >&2
}

## Populate manifests
MODE=${1:-apply} # allowed values "apply" or "delete"
if [[ "$MODE" == "apply" ]]; then
  LOG_ACTION_NAME="Installing"
elif [[ "$MODE" == "delete" ]]; then
  LOG_ACTION_NAME="Deleting"
else
  log_error "Unrecognized Mode: ${MODE}, only supports \`apply\` or \`delete\`."
  exit 1
fi

# Release manifests are applied through the shared helper, which honors
# GATEWAY_API_VERSION / GAIE_VERSION ("latest" or a pinned tag) and fetches
# via the gh CLI with a curl fallback. Direct
# `kubectl apply -f https://github.com/.../releases/latest/download/...` URLs
# intermittently fail with status 618 ("jwt:expired"); see
# https://github.com/orgs/community/discussions/169008
HELPER="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/apply-release-manifest.sh"
APPLY_FLAGS=()
if [[ "$MODE" == "delete" ]]; then
  APPLY_FLAGS=(--delete)
fi

GATEWAY_API_VERSION=${GATEWAY_API_VERSION:-"v1.6.2"}
### Base CRDs (standard GA APIs only)
log_success "📜 Base CRDs: ${LOG_ACTION_NAME}..."
"${HELPER}" "${APPLY_FLAGS[@]}" kubernetes-sigs/gateway-api "$GATEWAY_API_VERSION" standard-install.yaml


# guides/env.sh exports the short-form GAIE_VERSION; honor it when the long
# form is unset so a sourced shell pins both installs consistently.
GATEWAY_API_INFERENCE_EXTENSION_VERSION=${GATEWAY_API_INFERENCE_EXTENSION_VERSION:-${GAIE_VERSION:-"v1.6.2"}}
### GAIE CRDs
log_success "🚪 GAIE CRDs: ${LOG_ACTION_NAME}..."
"${HELPER}" "${APPLY_FLAGS[@]}" kubernetes-sigs/gateway-api-inference-extension "$GATEWAY_API_INFERENCE_EXTENSION_VERSION" v1-manifests.yaml
