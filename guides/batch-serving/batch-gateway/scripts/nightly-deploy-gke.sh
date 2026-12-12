#!/usr/bin/env bash
# -*- indent-tabs-mode: nil; tab-width: 2; sh-indentation: 2; -*-

# Nightly deploy for the Batch Gateway guide on GKE.
#
# Invoked as the custom_deploy_script of reusable-nightly-e2e-gke.yaml by
# .github/workflows/nightly-e2e-batch-gateway-gke-acc-sim-vllm-x.yaml. Runs
# from the repo root; the reusable exports NAMESPACE and has already created
# the namespace.
#
# Every command comes from the guide's guide.yaml via `scripts/guide.py emit`,
# with ACCELERATOR_TYPE=sim so the lane needs no GPU. There are no CI-only
# deviations from the guide.

set -euo pipefail

: "${NAMESPACE:?NAMESPACE must be exported by the calling workflow}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "${SCRIPT_DIR}/../../../.." && pwd)}"
DEPLOY_SCRIPT="$(mktemp "${TMPDIR:-/tmp}/batch-gateway-deploy.XXXXXX")"
trap 'rm -f "${DEPLOY_SCRIPT}"' EXIT

python3 -c 'import yaml' 2>/dev/null \
  || PIP_BREAK_SYSTEM_PACKAGES=1 python3 -m pip install --user --quiet 'pyyaml==6.*'

python3 "${REPO_ROOT}/scripts/guide.py" emit "${REPO_ROOT}/guides/batch-serving/batch-gateway" \
  --context ci \
  --var REPO_ROOT="${REPO_ROOT}" \
  --var NAMESPACE="${NAMESPACE}" \
  --var ACCELERATOR_TYPE=sim \
  --var INFRA_PROVIDER=gke \
  env prerequisites.crds deploy > "${DEPLOY_SCRIPT}"

bash -x "${DEPLOY_SCRIPT}"

kubectl get pods -n "${NAMESPACE}" || true
