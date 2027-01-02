#!/usr/bin/env bash
# Measure peakDecodeThroughput and optionally size a prefill/decode pool.
set -euo pipefail

GUIDE_NAME="${GUIDE_NAME:-optimized-baseline}"
NAMESPACE="${NAMESPACE:-default}"
DECODE_SELECTOR="${DECODE_SELECTOR:-llm-d.ai/role=decode}"
JOB_TIMEOUT="${JOB_TIMEOUT:-1800}"
JOB_TEMPLATE="$(dirname "${BASH_SOURCE[0]}")/calibration-peak-decode.yaml"
RENDERED_JOB="${TMPDIR:-/tmp}/${GUIDE_NAME}-calibrate-peak-decode.yaml"

fail() {
    echo "ERROR: $*" >&2
    exit 1
}

command -v envsubst >/dev/null || fail "Install envsubst to render the calibration Job"
[[ -f "$JOB_TEMPLATE" ]] || fail "Missing Job template $JOB_TEMPLATE"

if [[ -z "${VLLM_ENDPOINT:-}" ]]; then
    service="${GUIDE_NAME}-epp"
    ip=$(kubectl get service "$service" -n "$NAMESPACE" -o jsonpath='{.spec.clusterIP}' 2>/dev/null || true)
    port=$(kubectl get service "$service" -n "$NAMESPACE" -o jsonpath='{.spec.ports[?(@.name=="http")].port}' 2>/dev/null || true)
    [[ -n "$ip" && "$ip" != None && -n "$port" ]] || fail "Set VLLM_ENDPOINT to the serving URL"
    export VLLM_ENDPOINT="http://$ip:$port"
fi

ready_replicas() {
    kubectl get pods -n "$NAMESPACE" -l "$DECODE_SELECTOR" \
        -o jsonpath='{range .items[*]}{.status.conditions[?(@.type=="Ready")].status}{"\n"}{end}' |
        awk '$1 == "True" {n++} END {print n+0}'
}

before=""
if [[ -z "${DECODE_REPLICAS:-}" ]]; then
    before=$(ready_replicas)
    (( before > 0 )) || fail "No Ready pods match $DECODE_SELECTOR. Check DECODE_SELECTOR or set DECODE_REPLICAS."
    export DECODE_REPLICAS="$before"
fi

export MODEL_NAME="${MODEL_NAME:-Qwen/Qwen3-32B}"
export RATES="${RATES:-0.5,1,2,4}"
export STAGE_SECONDS="${STAGE_SECONDS:-300}"
export TPOT_TARGET="${TPOT_TARGET:-0.1}"
export ISL="${ISL:-256}"
export OSL="${OSL:-1024}"
export NUM_WARMUP="${NUM_WARMUP:-2}"
export REQUEST_TIMEOUT="${REQUEST_TIMEOUT:-300}"
export PEAK_PREFILL_THROUGHPUT="${PEAK_PREFILL_THROUGHPUT:-}"
export WORKLOAD_ISL="${WORKLOAD_ISL:-$ISL}"
export WORKLOAD_OSL="${WORKLOAD_OSL:-$OSL}"

envsubst < "$JOB_TEMPLATE" > "$RENDERED_JOB"
kubectl delete job calibrate-peak-decode -n "$NAMESPACE" --ignore-not-found
kubectl apply -f "$RENDERED_JOB" -n "$NAMESPACE"
JOB_UID=$(kubectl wait --for=condition=complete --timeout="${JOB_TIMEOUT}s" \
    -n "$NAMESPACE" job/calibrate-peak-decode -o jsonpath='{.metadata.uid}') || {
    kubectl logs -n "$NAMESPACE" job/calibrate-peak-decode >&2 || true
    fail "Calibration did not complete in $NAMESPACE."
}
[[ -n "$JOB_UID" ]] || fail "Missing calibration Job UID"

pod=$(kubectl get pods -n "$NAMESPACE" -l "batch.kubernetes.io/controller-uid=$JOB_UID" \
    --field-selector=status.phase=Succeeded -o jsonpath='{.items[0].metadata.name}' || true)
[[ -n "$pod" ]] || fail "No Succeeded pod for calibrate-peak-decode"
logs=$(kubectl logs -n "$NAMESPACE" "$pod")

if [[ -n "$before" ]]; then
    after=$(ready_replicas)
    [[ "$after" == "$before" ]] || fail "Ready decode replicas changed from $before to $after. Disable autoscaling."
fi

grep -q '^PEAK_DECODE_THROUGHPUT=.' <<< "$logs" || fail "Missing PEAK_DECODE_THROUGHPUT in $pod logs"
grep '^WARNING:' <<< "$logs" >&2 || true
grep -E '^(PEAK_DECODE_THROUGHPUT|MEASURED_P90_TPOT_MS|WINNING_RATE_RPS|SATURATED|P_D_RATIO|RECOMMENDED_P_D_RATIO)=' <<< "$logs" || true
