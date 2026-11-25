# Precise CPU KV-cache offloading with SGLang

This experimental guide combines SGLang HiCache with llm-d's event-based prefix routing. It serves `Qwen/Qwen3-0.6B` on two NVIDIA GPUs, one per replica, and caps each GPU KV pool at 8,192 tokens to make eviction easier to exercise. HiCache keeps a copy in each replica's CPU memory; the router uses SGLang KV events to find the replica holding a prefix.

The configuration and combined GPU/CPU routing have not yet been validated on a GPU cluster. The small pool, 4 GB host cache, and router throughput value are for functional testing, not production sizing or performance claims.

## Prerequisites

- A Kubernetes cluster with two NVIDIA GPUs available, the NVIDIA device plugin, `kubectl`, Helm, and the Gateway API CRDs. Each model-server pod requests one GPU, 4 CPUs and 12 GiB RAM; it is limited to 24 GiB. The renderer and router need additional CPU and memory.
- An llm-d checkout, access to the container registries and Hugging Face, and permission to install the Gateway API Inference Extension CRDs. If the CRDs are already installed, skip that command.
- An isolated namespace and no other traffic during verification. `HF_TOKEN` is optional for this public model; set it before creating the secret if your environment needs one.

Run commands from the repository checkout:

<!-- guide:env.static start -->
```bash
export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))
export GUIDE_NAME=precise-cpu-offloading
export NAMESPACE=llm-d-precise-cpu-offloading
export MODEL=Qwen/Qwen3-0.6B
```
<!-- guide:env.static end -->

<!-- guide:env.source start -->
```bash
source ${REPO_ROOT}/guides/env.sh
```
<!-- guide:env.source end -->

<!-- guide:prerequisites.setup start -->
```bash
kubectl apply -f https://github.com/kubernetes-sigs/gateway-api-inference-extension/${GAIE_URL}/v1-manifests.yaml
kubectl create namespace ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -
kubectl create secret generic llm-d-hf-token \
  --from-literal="HF_TOKEN=${HF_TOKEN:-}" \
  --namespace "${NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f -
```
<!-- guide:prerequisites.setup end -->

## Deploy

<!-- guide:deploy.standalone start -->
```bash
helm install ${GUIDE_NAME} ${ROUTER_STANDALONE_CHART} \
  -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
  -f ${REPO_ROOT}/guides/${GUIDE_NAME}/router/values.yaml \
  -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/render
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/gpu/sglang/base
kubectl rollout status -n ${NAMESPACE} deployment/precise-prefix-cache-routing-render --timeout=20m
kubectl rollout status -n ${NAMESPACE} deployment/precise-cpu-offloading-gpu-sglang-decode --timeout=30m
kubectl rollout status -n ${NAMESPACE} deployment/${GUIDE_NAME}-epp --timeout=10m
```
<!-- guide:deploy.standalone end -->

The [model-server overlay](modelserver/gpu/sglang/base/patch-sglang.yaml) uses `--max-total-tokens=8192` to cap the **GPU KV pool**, not the GPU's total VRAM allocation. The 4,096-token context limit lets a request fit inside the pool. The 4 GB HiCache pool is per TP rank, and this setup uses one rank per pod. `write_through` copies completed cache pages to host memory before device eviction; it does not mean every subsequent request reads from host memory. Check startup logs for the actual allocated pool sizes.

For each model-server pod, look for `max_total_num_tokens` in the startup log: it is the total GPU KV-pool capacity in token slots, not a current free count. `available_gpu_mem` is remaining GPU memory in GB at startup. With `--enable-metrics`, the `/metrics` endpoint exposes `sglang:kv_available_tokens` (currently free slots), `sglang:kv_evictable_tokens` (cached slots that can be reclaimed), and `sglang:kv_used_tokens` (active slots), when supported by the image. `sglang:token_usage` counts active or protected occupancy and can exclude evictable cache, so it is not the fraction of physically empty slots. HiCache host occupancy is reported separately by `sglang:hicache_host_used_tokens` and `sglang:hicache_host_total_tokens`.

The [router values](router/values.yaml) use the SGLang event adapter and a precise prefix producer, with a `cpu_pinned` weight of 0.8 and a GPU weight of 1.0. The renderer is a separate CPU-only vLLM service because SGLang does not provide the required render endpoints. All three components must use the same model and tokenizer. The router's `peakPrefillThroughput` is a placeholder inherited from a different model; [calibrate it](../recipes/router/calibration/README.md) before comparing performance.

## Verify a host hit

First confirm that both model-server pods are ready and that the EPP has subscribed to them. The logs should show no repeated render or ZMQ connection errors. The renderer's `/v1/completions/render` endpoint must return `token_ids` for the model; a successful inference response alone does not prove rendering or event-based routing.

<!-- guide:verify.endpoint.standalone start -->
```bash
export ROUTER_IP=$(kubectl get service ${GUIDE_NAME}-epp -n ${NAMESPACE} -o jsonpath='{.spec.clusterIP}')
export POD_IPS=$(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME},llm-d.ai/role=decode -o jsonpath='{.items[*].status.podIP}')
```
<!-- guide:verify.endpoint.standalone end -->

Use these commands to inspect the total GPU token capacity in the startup logs and the current free, evictable, and host-cache token counts from each pod. Some counters only appear after the corresponding activity.

<!-- guide:verify.tests.cache_status start -->
```bash
for pod in $(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME},llm-d.ai/role=decode -o jsonpath='{.items[*].metadata.name}'); do
  echo "== ${pod} startup capacity =="
  kubectl logs -n ${NAMESPACE} "${pod}" -c modelserver | grep -E 'max_total_num_tokens|Allocating.*host' || true
  echo "== ${pod} current cache metrics =="
  kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${pod}:8000/proxy/metrics" \
    | grep -E '^sglang[:_](max_total_num_tokens|kv_available_tokens|kv_evictable_tokens|kv_used_tokens|token_usage|hicache_host_used_tokens|hicache_host_total_tokens|cached_tokens_total|load_back_tokens_total)' || true
done
```
<!-- guide:verify.tests.cache_status end -->

<!-- guide:verify.tests.render start -->
```bash
kubectl run render-check --rm -i --restart=Never \
  --image=${CURL_TEST_IMAGE} --namespace="${NAMESPACE}" --env="MODEL=${MODEL}" \
  -- /bin/sh -c 'R=$(curl -sSf -X POST http://precise-prefix-cache-routing-render:8000/v1/completions/render -H "Content-Type: application/json" -d "{\"model\":\"${MODEL}\",\"prompt\":\"render check\",\"max_tokens\":1}")
    echo "${R}" | grep -q "\"token_ids\"" || { echo "FAIL: ${R}"; exit 1; }
    echo "OK: renderer returned token IDs"'
```
<!-- guide:verify.tests.render end -->

The check below primes a unique prefix directly on the first model server, sends distinct prefixes to that same server to pressure its GPU pool, then sends the original prefix through the router. It fails unless that pod's `sglang:cached_tokens_total{cache_source="host"}` increases. Run without concurrent traffic so the counter delta can be attributed to the check. Start with cold model-server caches when repeating it, because it uses the same deterministic prefixes each time.

<!-- guide:verify.tests.host_hit start -->
```bash
kubectl run host-hit-check --rm -i --restart=Never \
  --image=python:3.12-slim --namespace="${NAMESPACE}" \
  --env="MODEL=${MODEL}" --env="POD_IPS=${POD_IPS}" --env="ROUTER_IP=${ROUTER_IP}" \
  -- python - < ${REPO_ROOT}/guides/${GUIDE_NAME}/scripts/check_host_hit.py
```
<!-- guide:verify.tests.host_hit end -->

A pass demonstrates a routed host-cache hit on the primed pod, but one selection alone does **not** prove that precise CPU-tier routing caused it: the router could have selected the same pod by chance. Inspect EPP event and index metrics, verify CPU-tier store events and the matching decision, and repeat with the other pod primed and with an appropriate routing control. The check also does not measure performance.

For troubleshooting, inspect the router logs:

<!-- guide:verify.tests.logs start -->
```bash
kubectl logs -n ${NAMESPACE} deployment/${GUIDE_NAME}-epp --tail=300
```
<!-- guide:verify.tests.logs end -->

If the check reports no host hit, confirm the actual GPU pool size, that the pressure requests caused GPU eviction, and that the original prefix remains in the host pool. Check `sglang:hicache_host_used_tokens`, `sglang:cached_tokens_total`, `sglang:load_back_tokens_total`, and the model-server logs. A missing host metric or event can also indicate an incompatible SGLang image. The [tiered-cache guide](../tiered-prefix-cache/README.md) describes these metrics; the [precise-routing guide](../precise-prefix-cache-routing/README.md) describes rendering, subscriptions, and EPP metrics.

SGLang's event stream in the existing precise-routing setup has no replay buffer. A router restarted against warm model servers cannot reconstruct earlier cache entries from live events alone; restart or clear the model-server caches for a clean test.

## Cleanup

The final command deletes the namespace and everything in it; omit it if the namespace contains resources you want to keep. The cluster-wide inference extension CRDs are retained.

<!-- guide:cleanup.resources start -->
```bash
kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/gpu/sglang/base --ignore-not-found
kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/render --ignore-not-found
helm uninstall ${GUIDE_NAME} -n ${NAMESPACE}
```
<!-- llm-d-cicd:skip start -->
```bash
kubectl delete namespace ${NAMESPACE}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:cleanup.resources end -->
