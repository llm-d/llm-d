#!/usr/bin/env bash
#
# kind-e2e.sh — install the asynchronous-processing guide from zero in a
# throwaway kind cluster, run the Redis smoke test, and tear everything down.
#
# Fully isolated from any existing setup:
#   * creates its own kind cluster
#   * uses a dedicated KUBECONFIG in a temp dir (your current kubecontext is
#     never read or modified)
#
# The optimized-baseline CPU modelserver defaults to a small model requesting
# 64 CPU / 64Gi, which will not fit a laptop. This script patches it down to a
# tiny ungated model (default: facebook/opt-125m) with small resources so the
# whole chain runs on a developer machine.
#
# Usage:
#   ./kind-e2e.sh                 # create cluster, test, destroy
#   KEEP=1 ./kind-e2e.sh          # leave the cluster up for inspection on exit
#   MODEL=Qwen/Qwen2.5-0.5B-Instruct ./kind-e2e.sh
#
set -euo pipefail

# ---------------------------------------------------------------------------
# Configuration (override via environment)
# ---------------------------------------------------------------------------
CLUSTER_NAME="${CLUSTER_NAME:-async-e2e}"
NAMESPACE="${NAMESPACE:-llm-d-async}"
BASELINE_NAMESPACE="${BASELINE_NAMESPACE:-llm-d-optimized-baseline}"
BASELINE_GUIDE="${BASELINE_GUIDE:-optimized-baseline}"

MODEL="${MODEL:-facebook/opt-125m}"        # tiny, ungated, CPU-friendly
ASYNC_VERSION="${ASYNC_VERSION:-v1.1.0}"     # chart + image are public under ghcr.io/llm-d (latest llm-d-async release)

BASELINE_TIMEOUT="${BASELINE_TIMEOUT:-1800}"  # seconds to wait for vLLM ready
ASYNC_POLL_TRIES="${ASYNC_POLL_TRIES:-120}"   # smoke-test result polls
ASYNC_POLL_INTERVAL="${ASYNC_POLL_INTERVAL:-5}"

KEEP="${KEEP:-0}"

REPO_ROOT="$(git -C "$(dirname "${BASH_SOURCE[0]}")" rev-parse --show-toplevel)"

# Source the shared guide environment so this harness tests the same llm-d Router
# release as everything else (GAIE_VERSION, ROUTER_STANDALONE_CHART,
# ROUTER_CHART_VERSION). guides/env.sh is the single source of truth.
# shellcheck source=/dev/null
source "${REPO_ROOT}/guides/env.sh"

# Dedicated kubeconfig so we never touch the user's in-use context.
WORKDIR="$(mktemp -d)"
export KUBECONFIG="${WORKDIR}/kubeconfig"

# Isolated, empty registry config: pull the public charts/images anonymously and
# ignore any stale ghcr credentials in the user's ~/.docker/config.json. Set
# REGISTRY_AUTH=1 to instead use the existing docker credentials (e.g. for
# private mirrors).
if [ "${REGISTRY_AUTH:-0}" != "1" ]; then
  export DOCKER_CONFIG="${WORKDIR}/docker"
  mkdir -p "${DOCKER_CONFIG}"
  echo '{}' > "${DOCKER_CONFIG}/config.json"
fi

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
log()  { printf '\033[1;34m[%s]\033[0m %s\n' "$(date +%H:%M:%S)" "$*"; }
ok()   { printf '\033[1;32m[ OK ]\033[0m %s\n' "$*"; }
fail() { printf '\033[1;31m[FAIL]\033[0m %s\n' "$*" >&2; }

# Dump everything needed to diagnose a failure post-mortem from CI logs: pod
# list, recent events, and per-pod describe + current and previous-crash logs.
# The namespaces here hold only a handful of pods, so dump all of them.
dump_debug() {
  local ns="$1"
  log "---- debug dump: namespace ${ns} ----"
  kubectl get pods -n "${ns}" -o wide || true
  kubectl get events -n "${ns}" --sort-by=.lastTimestamp 2>/dev/null | tail -n 40 || true
  local pod
  for pod in $(kubectl get pods -n "${ns}" -o name); do
    log "describe ${pod}"
    kubectl describe -n "${ns}" "${pod}" | tail -n 40 || true
    log "logs ${pod} (current)"
    kubectl logs -n "${ns}" "${pod}" --all-containers --tail=100 2>/dev/null || true
    log "logs ${pod} (previous crash)"
    kubectl logs -n "${ns}" "${pod}" --all-containers --previous --tail=100 2>/dev/null || true
  done
  log "---- end debug dump: namespace ${ns} ----"
}

cleanup() {
  local rc=$?
  if [ "$KEEP" = "1" ]; then
    log "KEEP=1 set — leaving cluster '${CLUSTER_NAME}' up."
    log "Inspect with: KUBECONFIG=${KUBECONFIG} kubectl get pods -A"
    log "Destroy with: kind delete cluster --name ${CLUSTER_NAME}"
  else
    log "Tearing down kind cluster '${CLUSTER_NAME}'..."
    kind delete cluster --name "${CLUSTER_NAME}" >/dev/null 2>&1 || true
    rm -rf "${WORKDIR}"
  fi
  exit $rc
}
trap cleanup EXIT

require() { command -v "$1" >/dev/null 2>&1 || { fail "'$1' is required but not installed."; exit 1; }; }

# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
log "Preflight: checking tools"
require kind
require kubectl
require helm
require git
ok "kind / kubectl / helm / git present"

# ---------------------------------------------------------------------------
# 1. Throwaway cluster
# ---------------------------------------------------------------------------
log "Creating kind cluster '${CLUSTER_NAME}' (isolated kubeconfig: ${KUBECONFIG})"
kind create cluster --name "${CLUSTER_NAME}" --kubeconfig "${KUBECONFIG}" --wait 120s
ok "Cluster up"

# ---------------------------------------------------------------------------
# 2. Prerequisites (GAIE CRDs, namespaces, dummy HF token)
# ---------------------------------------------------------------------------
log "Installing Gateway API Inference Extension CRDs (${GAIE_VERSION})"
kubectl apply -f "https://github.com/kubernetes-sigs/gateway-api-inference-extension/${GAIE_URL}/v1-manifests.yaml"

kubectl create namespace "${BASELINE_NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f -
kubectl create namespace "${NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f -

# Ungated model, but the deployment references this secret, so it must exist.
kubectl create secret generic llm-d-hf-token \
  --from-literal="HF_TOKEN=hf_dummy" \
  --namespace "${BASELINE_NAMESPACE}" \
  --dry-run=client -o yaml | kubectl apply -f -
ok "Prerequisites applied"

# ---------------------------------------------------------------------------
# 3. Backing inference stack (optimized-baseline, standalone, CPU)
# ---------------------------------------------------------------------------
log "Deploying optimized-baseline router (standalone)"
# The base values request 4 CPU each for the EPP and Envoy containers (8 CPU for
# the pod) — production sizing that will not schedule on a small CI runner. Shrink
# the requests for this smoke test; only requests affect scheduling.
helm install "${BASELINE_GUIDE}" \
  "${ROUTER_STANDALONE_CHART}" \
  -f "${REPO_ROOT}/guides/recipes/router/base.values.yaml" \
  -f "${REPO_ROOT}/guides/${BASELINE_GUIDE}/router/${BASELINE_GUIDE}.values.yaml" \
  --set router.epp.resources.requests.cpu=250m \
  --set router.epp.resources.requests.memory=512Mi \
  --set router.proxy.resources.requests.cpu=250m \
  --set router.proxy.resources.requests.memory=512Mi \
  -n "${BASELINE_NAMESPACE}" --version "${ROUTER_CHART_VERSION}"

log "Deploying CPU modelserver (then patching to '${MODEL}' with small resources)"
# The optimized-baseline overlays split GPU by ${INFRA_PROVIDER} (gpu/vllm/base,
# gpu/vllm/gke); the CPU overlay has no such subfolder, so it is just cpu/vllm.
# This harness is CPU-only by design (no GPU in CI/dev kind).
kubectl apply -n "${BASELINE_NAMESPACE}" -k "${REPO_ROOT}/guides/${BASELINE_GUIDE}/modelserver/cpu/vllm"

# Shrink the modelserver to a tiny ungated model that fits a developer machine.
# args is a non-merge-key list (replaced wholesale); env merges by name so the
# existing HF_TOKEN entry is preserved.
kubectl patch deployment "${BASELINE_GUIDE}-cpu-vllm-decode" \
  -n "${BASELINE_NAMESPACE}" --type=strategic --patch "$(cat <<EOF
spec:
  replicas: 1
  template:
    spec:
      containers:
        - name: modelserver
          args:
            - ${MODEL}
            - --max_model_len=2048
            # Without eager mode, vLLM CPU can hang in startup warmup on this 2-CPU pod.
            - --enforce-eager
            - --disable-access-log-for-endpoints=/health,/metrics,/v1/models
          env:
            - name: VLLM_CPU_KVCACHE_SPACE
              value: "4"
            # Match the 2-CPU pod limit so auto thread-binding on high-core hosts
            # does not oversubscribe OpenMP threads and trigger cgroup throttling.
            - name: VLLM_CPU_OMP_THREADS_BIND
              value: "nobind"
            - name: OMP_NUM_THREADS
              value: "2"
          resources:
            requests:
              cpu: "1"
              memory: 5Gi
            limits:
              cpu: "2"
              memory: 8Gi
EOF
)"

log "Waiting up to ${BASELINE_TIMEOUT}s for the baseline stack to become ready"
if ! kubectl wait --for=condition=available --timeout="${BASELINE_TIMEOUT}s" \
      deployment --all -n "${BASELINE_NAMESPACE}"; then
  fail "Baseline stack did not become ready"
  dump_debug "${BASELINE_NAMESPACE}"
  exit 1
fi
ok "Baseline stack ready"

# ---------------------------------------------------------------------------
# 4. Message queue (Redis)
# ---------------------------------------------------------------------------
log "Deploying Redis (no auth)"
helm repo add bitnami https://charts.bitnami.com/bitnami >/dev/null 2>&1 || true
helm repo update >/dev/null
# Standalone (single pod) keeps the CI footprint small; the guide itself uses
# the chart default (replication). The async-processor connects to the same
# redis-master service either way.
helm install redis bitnami/redis -n redis --create-namespace \
  --set auth.enabled=false --set architecture=standalone --wait
ok "Redis ready"

# ---------------------------------------------------------------------------
# 5. Async Processor
# ---------------------------------------------------------------------------
IP="$(kubectl get service "${BASELINE_GUIDE}-epp" -n "${BASELINE_NAMESPACE}" -o jsonpath='{.spec.clusterIP}')"
log "llm-d Router (EPP) endpoint: http://${IP}:80"

log "Deploying Async Processor (${ASYNC_VERSION}, redis backend)"
# Set the per-queue URL exactly as the guide's README does. With ap.transport
# set, the chart does not fold the global ap.igwBaseURL into the transport
# config, so setting that instead leaves the queue pointed at the values file's
# REPLACE_WITH_IGW_HOST placeholder and every dispatch fails on DNS.
helm install llm-d-async \
  oci://ghcr.io/llm-d/charts/llm-d-async \
  -f "${REPO_ROOT}/guides/batch-serving/asynchronous-processing/redis/values.yaml" \
  --set "ap.transportConfig.queues[0].igw_base_url=http://${IP}:80" \
  -n "${NAMESPACE}" --create-namespace --version "${ASYNC_VERSION}"

if ! kubectl wait --for=condition=available --timeout=300s \
      deployment --all -n "${NAMESPACE}"; then
  fail "Async Processor did not become ready"
  dump_debug "${NAMESPACE}"
  exit 1
fi
ok "Async Processor ready"

# ---------------------------------------------------------------------------
# 6. Smoke test: publish a request, poll for a result
# ---------------------------------------------------------------------------
REDIS_HOST="redis-master.redis.svc.cluster.local"

log "Publishing a request to the queue (model=${MODEL})"
kubectl run async-publish --rm -i --restart=Never --image=redis -- \
  redis-cli -h "${REDIS_HOST}" \
  ZADD request-sortedset 1999999999 \
  "{\"request_kind\":\"redis\",\"data\":{\"id\":\"smoketest\",\"deadline\":1999999999,\"payload\":{\"model\":\"${MODEL}\",\"prompt\":\"Hi, good morning \"}}}"

log "Polling result-list (${ASYNC_POLL_TRIES} x ${ASYNC_POLL_INTERVAL}s)"
# The processor writes dispatch *failures* to result-list too (status_code 0
# plus error_code), so a non-empty pop only proves the processor consumed the
# message. Capture the payload and require a real model response.
RESULT="$(kubectl run async-smoketest --rm -i --restart=Never --image=redis -- \
    bash -c "for i in \$(seq 1 ${ASYNC_POLL_TRIES}); do R=\$(redis-cli -h ${REDIS_HOST} RPOP result-list); if [ -n \"\$R\" ]; then echo \"RESULT: \$R\"; exit 0; fi; sleep ${ASYNC_POLL_INTERVAL}; done; echo 'TIMEOUT: no async result'; exit 1")" || true   # keep the TIMEOUT line for the log; checked below
printf '%s\n' "${RESULT}"

smoke_failed() {
  fail "$1"
  # A smoke-test failure can also be the backing stack's fault (EPP or model
  # server), so dump both namespaces.
  dump_debug "${NAMESPACE}"
  dump_debug "${BASELINE_NAMESPACE}"
  exit 1
}

if ! grep -q '^RESULT: ' <<<"${RESULT}"; then
  smoke_failed "Smoke test FAILED — no result on result-list"
fi
if grep -q '"status_code":200' <<<"${RESULT}" && ! grep -q '"error_code"' <<<"${RESULT}"; then
  ok "Smoke test PASSED — async result returned with status_code 200"
else
  smoke_failed "Smoke test FAILED — result-list holds an error payload, not a model response"
fi

ok "End-to-end install from zero succeeded."
