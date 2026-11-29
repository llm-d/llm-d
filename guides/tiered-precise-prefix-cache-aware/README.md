# Tiered precise prefix-cache routing with SGLang

This guide deploys SGLang with CPU KV-cache offloading and an llm-d EPP that uses KV events for precise prefix-cache routing. A separate CPU-only renderer provides token IDs to the EPP.

The default configuration serves `Qwen/Qwen3-32B` with two SGLang replicas. Each replica uses two GPUs, a 32,768-token context, and a host KV cache of 107 GB per tensor-parallel rank. The GPU KV-pool ceiling is 321,856 tokens; the actual allocation depends on available GPU memory.

## Prerequisites

- A Kubernetes cluster with the NVIDIA device plugin and Gateway API Inference Extension CRDs, plus `kubectl` and Helm.
- Four GPUs in total, with two available on each model-server node. The reference setup uses H100 80 GB GPUs. Each SGLang pod requests 8 CPUs and 256 GiB of RAM; the router and renderer need additional resources.
- Access to the container registries and Hugging Face, and enough node disk space for each pod to download Qwen3-32B. Models are stored in a pod-local cache and downloaded again when the pod is replaced.

## Prepare the environment

Run these commands from the llm-d repository.

<!-- guide:env.static start -->
```bash
export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))
export GUIDE_NAME=tiered-precise-prefix-cache-aware
export NAMESPACE=llm-d-tiered-precise-prefix-cache-aware
export MODEL=Qwen/Qwen3-32B
```
<!-- guide:env.static end -->

<!-- guide:env.source start -->
```bash
source ${REPO_ROOT}/guides/env.sh
```
<!-- guide:env.source end -->

Create the namespace if needed:

<!-- guide:prerequisites.namespace start -->
```bash
kubectl create namespace ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -
```
<!-- guide:prerequisites.namespace end -->

The pods require a Kubernetes Secret named `llm-d-hf-token`. If it does not already exist, create it with the command below. Qwen3-32B is public, so `HF_TOKEN` can be empty; set it first only if your environment requires Hugging Face authentication. If the Secret already exists, skip this command to preserve its current value.

<!-- guide:prerequisites.secret start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl create secret generic llm-d-hf-token \
  --from-literal="HF_TOKEN=${HF_TOKEN:-}" \
  -n ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -
```
<!-- llm-d-cicd:skip end -->
<!-- guide:prerequisites.secret end -->

## Deploy

1. Deploy the EPP and its Envoy proxy:

<!-- guide:deploy.router start -->
```bash
helm upgrade --install ${GUIDE_NAME} ${ROUTER_STANDALONE_CHART} \
  -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
  -f ${REPO_ROOT}/guides/${GUIDE_NAME}/router/sglang-cpu-values.yaml \
  -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
```
<!-- guide:deploy.router end -->

2. Deploy the renderer used by the EPP to tokenize requests:

<!-- guide:deploy.renderer start -->
```bash
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/render
kubectl rollout status -n ${NAMESPACE} deployment/precise-prefix-cache-routing-render-tiered-precise --timeout=20m
```
<!-- guide:deploy.renderer end -->

3. Deploy the SGLang model servers and wait for them and the EPP to become ready:

<!-- guide:deploy.modelserver start -->
```bash
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/gpu/sglang/cpu-offloading
kubectl rollout status -n ${NAMESPACE} deployment/${GUIDE_NAME}-gpu-sglang-decode --timeout=60m
kubectl rollout status -n ${NAMESPACE} deployment/${GUIDE_NAME}-epp --timeout=15m
```
<!-- guide:deploy.modelserver end -->

The [SGLang configuration](modelserver/gpu/sglang/cpu-offloading/patch-decode.yaml) enables HiCache and publishes KV events on port `5556`. The [router configuration](router/sglang-cpu-values.yaml) subscribes to those events and prefers endpoints with a matching prefix.

## Verify

Check that the EPP discovers each SGLang pod and configures a subscriber for its event port:

```bash
kubectl -n ${NAMESPACE} get pods -l llm-d.ai/guide=${GUIDE_NAME} -o wide
kubectl -n ${NAMESPACE} logs deployment/${GUIDE_NAME}-epp -c epp \
  | grep -E 'Pod added|Connected subscriber socket'
```

Compare the pod IPs with the subscriber endpoints. A socket message confirms subscription setup, not that a cache event has been received.

Send a test request through the router:

<!-- guide:verify.tests.request start -->
```bash
kubectl run tiered-precise-check --rm -i --restart=Never \
  --image=${CURL_TEST_IMAGE} -n ${NAMESPACE} --env="MODEL=${MODEL}" \
  -- /bin/sh -c 'curl -fsS http://tiered-precise-prefix-cache-aware-epp/v1/completions -H "Content-Type: application/json" -d "{\"model\":\"${MODEL}\",\"prompt\":\"Hello\",\"max_tokens\":1}"'
```
<!-- guide:verify.tests.request end -->

## Cleanup

Remove the guide's model servers, renderer, and router:

<!-- guide:cleanup.resources start -->
```bash
kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/gpu/sglang/cpu-offloading --ignore-not-found
kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/render --ignore-not-found
helm uninstall ${GUIDE_NAME} -n ${NAMESPACE}
```
<!-- guide:cleanup.resources end -->
