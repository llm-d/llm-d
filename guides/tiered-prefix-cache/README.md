# Tiered Prefix Cache

[![E2E (GKE GPU Native)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-gke-cpu-gpu-vllm-native.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-gke-cpu-gpu-vllm-native.yaml)
[![E2E (GKE GPU SGLang)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-gke-cpu-gpu-sglang-native.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-gke-cpu-gpu-sglang-native.yaml)
[![E2E (GKE GPU LMcache)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-gke-cpu-gpu-vllm-lmcache.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-gke-cpu-gpu-vllm-lmcache.yaml)
[![E2E (GKE TPU)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-gke-cpu-tpu-vllm-native.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-gke-cpu-tpu-vllm-native.yaml)
[![E2E (GKE TPU SGLang)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-gke-cpu-tpu-sglang-native.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-gke-cpu-tpu-sglang-native.yaml)
[![E2E (OCP GPU)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-ibm-cpu-gpu-vllm-native.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-ibm-cpu-gpu-vllm-native.yaml)
[![E2E (Intel XPU Native)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-intel-acc-xpu-vllm-native.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-intel-acc-xpu-vllm-native.yaml)
[![E2E (Intel XPU LMcache)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-intel-acc-xpu-vllm-lmcache.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-intel-acc-xpu-vllm-lmcache.yaml)
[![E2E (AMD ROCm SGLang)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-amd-cpu-rocm-sglang-native.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-amd-cpu-rocm-sglang-native.yaml)
[![E2E (AMD ROCm SGLang UMBP)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-amd-cpu-rocm-sglang-umbp.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-amd-cpu-rocm-sglang-umbp.yaml)
[![E2E (AMD ROCm SGLang UMBP NVMe)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-amd-nvme-rocm-sglang-umbp.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-tiered-prefix-cache-amd-nvme-rocm-sglang-umbp.yaml)

## Overview

This guide extends each model server's prefix cache beyond accelerator HBM: instead of discarding evicted KV blocks, the model servers offload them to CPU RAM and, optionally, a shared filesystem, and load them back when a follow-on request (a multi-turn or agentic conversation) reuses the prefix, rather than recomputing its prefill.

It builds on the [Optimized Baseline](../optimized-baseline/README.md): the router keeps the same prefix- and load-aware scoring and adds a second prefix-cache scorer that tracks what each model server holds in its CPU tier, so a request also prefers the pod that can load its prefix from CPU RAM.

The default deployment serves `Qwen/Qwen3-32B` on NVIDIA GPUs with two replicas at tensor parallelism 2, each offloading to CPU RAM through vLLM's native `OffloadingConnector` (`CONNECTOR=native`, `VARIANT=cpu`). The offloading implementation is selected with `CONNECTOR` and the tier with `VARIANT` (`cpu`: HBM → CPU RAM; `fs`: HBM → CPU RAM → a shared ReadWriteMany filesystem, see [Filesystem tier](#filesystem-tier); `nvme`: HBM → CPU RAM → node-local NVMe, see [NVMe tier](#nvme-tier)):

| `CONNECTOR` | Implementation | `VARIANT` | Model servers and accelerators |
| --- | --- | --- | --- |
| `native` (recommended) | vLLM [`OffloadingConnector`](https://vllm-project.github.io/2026/01/08/kv-offloading-connector.html) (`fs` adds a filesystem tier through `TieringOffloadingSpec`); SGLang HiCache; the vLLM TPU offload connector | `cpu`, `fs` (TPU v7: `cpu`, `fs`; TPU v6/v5p: `cpu`) | vLLM on NVIDIA GPU, AMD GPU, Intel XPU, Google TPU; SGLang on NVIDIA GPU, AMD GPU, Google TPU v7 |
| `lmcache-connector` | [LMCache](https://lmcache.ai) | `cpu`, `fs` | vLLM on NVIDIA GPU, AMD GPU, Intel XPU |
| `mooncake-store` | MooncakeStore (`cpu`: embedded CPU DRAM pool; `fs`: standalone [Mooncake Client](../../helpers/mooncake-client/) that owns a CPU DRAM + SSD pool) | `cpu`, `fs` | vLLM on NVIDIA GPU |
| `umbp` | [MoRI UMBP](https://rocm.github.io/mori/umbp-configuration): a per-pod pool process (`umbp-pool` sidecar) that owns a DRAM tier (`cpu`) or a DRAM tier offloaded to a node-local NVMe tier (`nvme`), linked to SGLang's radix cache through the unified-cache external linker (`mori` backend, no HiCache host tier); see [ROCm SGLang overlays](./modelserver/amd/sglang/README.md) | `cpu`, `nvme` | SGLang on AMD GPU |

Use `native` unless you need a capability it does not provide yet. The NVIDIA vLLM native overlay gives each replica a 300 GiB CPU tier (`cpu_bytes_to_use`). The AMD, Intel XPU, and Torch TPU (`tpu/v6`, `tpu/v7` `cpu`) vLLM native overlays use 100 GiB (`cpu_bytes_to_use`; legacy `tpu/v5p` uses `TPU_OFFLOAD_NUM_CPU_CHUNKS`). SGLang uses `--hicache-size` (GB per tensor-parallel rank): 200 on NVIDIA GPU (TP=2), 32 on TPU v7 (TP=8). NVIDIA and AMD LMCache overlays use `LMCACHE_MAX_LOCAL_CPU_SIZE` (GiB per tensor-parallel rank).
DeepSeek-V4 HiCache on AMD GPU is sized with `--hicache-ratio` (host pages per GPU KV page) instead of `--hicache-size`.
UMBP uses `UMBP_DRAM_CAPACITY` (bytes per pod, shared by the TP ranks): 400 GB for `cpu`, 4 GB plus `UMBP_SSD_CAPACITY` 1 TB for `nvme`.
The [Intel XPU LMCache overlays](#intel-xpu-lmcache-mp) use MP mode with a separate server per node and a 20 GiB CPU pool shared by the node's model pods (`--l1-size-gb`).
The vLLM native CPU tier resides in `/dev/shm` and counts toward the model pod's memory limit; the XPU LMCache MP tier counts toward the cache-server pod's limit. When you change the tier size, change its pod's memory request and limit, and the router's `lruCapacityPerServer` (see the note in [Deploy the llm-d Router](#1-deploy-the-llm-d-router)). Serving a model whose attention layers use different head dimensions (e.g. Gemma 4) with the vLLM native connector needs one extra flag; see [KV-Cache Offloading](../../docs/architecture/kv-management/kv-offloader.md#vllm-native-cpu-offloading).

For why offloading helps, the storage tiers and when to add each, and how the CPU and filesystem tiers work, see [KV-Cache Offloading](../../docs/architecture/kv-management/kv-offloader.md).

## Supported Accelerators and Model Servers

This guide includes configurations for the following accelerator and model server combinations (set `ACCELERATOR_TYPE` and `MODEL_SERVER` accordingly). Each accelerator serves one model:

<!-- guide:support start -->
| Accelerator | `ACCELERATOR_TYPE` | Served model | vLLM | SGLang | Notes |
| --- | --- | --- | --- | --- | --- |
| NVIDIA GPU | `gpu` | `Qwen/Qwen3-32B` | ✅ validated | ✅ validated | Default. H100 80 GB reference · 2 replicas × TP=2 (4 GPUs) · `INFRA_PROVIDER`: `base`, `gke` (`mooncake-store`: `base`) · SGLang: `CONNECTOR=native` (HiCache) |
| AMD GPU | `amd` | `Qwen/Qwen3-32B` | ✅ validated | ✅ validated | `INFRA_PROVIDER`: `base`, `amd-ci` · vLLM: 2 replicas × TP=2 (4 GPUs) · `CONNECTOR`: `native`, `lmcache-connector` · SGLang: serves `deepseek-ai/DeepSeek-V4-Flash-0731`, 2 replicas × TP=2 (4 GPUs) · `CONNECTOR=native` (HiCache) or `umbp` (MoRI UMBP pool; `VARIANT=cpu` DRAM, `VARIANT=nvme` DRAM + node-local NVMe) |
| Intel XPU | `xpu` | `Qwen/Qwen3-32B` | ✅ validated | — | Intel B60 · 1 replica × TP=4 via DRA · `CONNECTOR`: `native`, `lmcache-connector` (LMCache MP: `Qwen/Qwen3-8B`, 1 XPU, server per node) |
| Google TPU v5p | `tpu/v5p` | `Qwen/Qwen3-32B` | ✅ validated | ✅ validated | GKE only · vLLM: 3 replicas × 4 chips (`2x2x1`, TP=4) · SGLang: 2 replicas × 4 chips (`2x2x1`, TP=4) · Torch TPU SGLang (`tpu-sglang` image, fp8 KV, 16k context, HiCache host tier 32 GB × 4 ranks) · `CONNECTOR=native`, `VARIANT=cpu` · nightlies run on Spot capacity |
| Google TPU v6e | `tpu/v6` | `Qwen/Qwen3-32B` | 🟡 community | — | GKE only · 3 replicas × 8 chips (`2x4`, TP=8) · Torch TPU vLLM (`torch-tpu-vllm` image, 32k context) · `CONNECTOR=native`, `VARIANT=cpu` · validated manually 2026-10-12; nightly runs on `tpu/v5p` while v6e capacity is unavailable |
| Google TPU v7 | `tpu/v7` | `Qwen/Qwen3.5-397B-A17B-FP8` | 🟡 community | 🟡 community | GKE only · vLLM: 3 replicas × 4 chips (`2x2x1`, DP=8 × TP=1, EP, fp8 KV, 262k context) or multi-host LeaderWorkerSet (`2x2x2`, TP=16, EP, `HOST_TYPE=multi-host`) · Torch TPU vLLM (`torch-tpu-vllm` image, fp8 KV, 262k context, 32 GiB host tier per DP engine / 256 GiB per multi-host group) · `CONNECTOR=native`, `VARIANT=cpu` or `fs` (TPU Sync storage tier on the shared PVC, validated with Managed Lustre; single-host only) · SGLang: serves `Qwen/Qwen3-32B`, 2 replicas × 4 chips (`2x2x1`, TP=8) · Torch TPU SGLang (`tpu-sglang` image, fp8 KV, 16k context, HiCache host tier 32 GB × 8 ranks) · `CONNECTOR=native`, `VARIANT=cpu` |
| Rebellions NPU | `npu` | `MiniMaxAI/MiniMax-M2.7` | 🟡 community | — | RBLN-CR series · 1 replica × 4 NPUs via DRA (one server per data-parallel rank, expert parallel) · `CONNECTOR=lmcache-connector`, `VARIANT=cpu` |

✅ validated: covered by a nightly E2E workflow · 🟡 community: maintained by the hardware vendor or community, not covered by nightly E2E · ❌ not supported: tracked in the linked issue · — no configuration.
<!-- guide:support end -->

## Prerequisites

- Have the [proper client tools installed on your local system](../../helpers/client-setup/README.md) to use this guide.

- Ensure your cluster has enough accelerators for your configuration (default NVIDIA GPU configuration: 2 replicas with tensor parallelism 2, 4 GPUs in total) and enough host memory for the CPU tier. If your cluster has fewer resources, adjust `replicas` in the model server patch (e.g., [patch for vLLM on GPU](./modelserver/gpu/vllm/base/patch-vllm.yaml)) and `--tensor-parallel-size` in the connector overlay you deploy (for example [native/cpu on vLLM GPU](./modelserver/gpu/vllm/native/cpu/base/patch-vllm.yaml)) for your environment.

- Create a [HuggingFace token](../../helpers/hf-token.md) and export it as `HF_TOKEN` in your shell.

- For `VARIANT=fs`, a storage system that provides ReadWriteMany PVCs (see [Filesystem tier](#filesystem-tier)). For `VARIANT=nvme`, a node-local StorageClass on the GPU nodes' NVMe (see [NVMe tier](#nvme-tier)). For `CONNECTOR=umbp`, a cluster that admits privileged containers (the UMBP pool sidecar). For `HOST_TYPE=multi-host` on TPU v7, the [LeaderWorkerSet (LWS) controller](../../docs/infrastructure/model-server-orchestration.md).

- For Intel XPU with `CONNECTOR=lmcache-connector`, use an image with [LMCache 0.5.8](https://github.com/LMCache/LMCache/releases/tag/v0.5.8) (see [Intel XPU LMCache MP](#intel-xpu-lmcache-mp)).

- (Optional) Set up the [monitoring stack](../../docs/operations/observability/setup.md) if you plan to enable Prometheus monitoring.

### Get the guide

Every command below runs from a local clone of the [llm-d repository](https://github.com/llm-d/llm-d): the manifests, Helm values, and Kustomize overlays it applies live next to this guide. Set the branch and clone the repo (if you already have a checkout, skip this and run the remaining commands from inside it):

<!-- guide:prerequisites.clone start -->
<!-- llm-d-cicd:skip start -->
```bash
export BRANCH=main
git clone https://github.com/llm-d/llm-d.git && cd llm-d && git checkout ${BRANCH}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:prerequisites.clone end -->

### Configure the environment

**Set the guide-specific environment variables:**

<!-- guide:env.static start -->
```bash
export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))
export GUIDE_NAME=tiered-prefix-cache
export NAMESPACE=llm-d-tiered-prefix-cache
export MONITORING=false # options: false, true
export MONITORING_VALUES=
export ACCELERATOR_TYPE=gpu # options: gpu, amd, xpu, tpu/v5p, tpu/v6, tpu/v7, npu
export MODEL_SERVER=vllm # options: vllm, sglang
export CONNECTOR=native # options: native, lmcache-connector, mooncake-store, umbp; offloading implementation (table above)
export VARIANT=cpu # options: cpu, fs, nvme; offload tier: cpu = CPU RAM, fs = CPU RAM + shared filesystem (fs: single-host only), nvme = CPU RAM + node-local NVMe (umbp only)
export INFRA_PROVIDER=base # options: base, gke, amd-ci
export HOST_TYPE=single-host # options: single-host, multi-host; multi-host: ACCELERATOR_TYPE=tpu/v7, MODEL_SERVER=vllm and VARIANT=cpu only
export STORAGE_CLASS= # VARIANT=fs or nvme only: StorageClass of the shared (fs) or node-local (nvme) PVC, empty for the cluster default
export MODEL=Qwen/Qwen3-32B # set to the model your accelerator serves (table above); xpu + lmcache-connector: Qwen/Qwen3-8B, tpu/v7: Qwen/Qwen3.5-397B-A17B-FP8, amd + sglang: deepseek-ai/DeepSeek-V4-Flash-0731
source ${REPO_ROOT}/guides/env.sh # defines GAIE_VERSION, ROUTER_CHART_VERSION, router chart URLs, and CURL_TEST_IMAGE
```
<!-- guide:env.static end -->

**Install the Gateway API Inference Extension CRDs:**

<!-- guide:prerequisites.gaie start -->
```bash
# GAIE_URL is automatically calculated from GAIE_VERSION at ${REPO_ROOT}/guides/env.sh
kubectl apply -f https://github.com/kubernetes-sigs/gateway-api-inference-extension/${GAIE_URL}/v1-manifests.yaml
```
<!-- guide:prerequisites.gaie end -->

**Create a target namespace for the installation:**

<!-- guide:prerequisites.namespace start -->
```bash
kubectl create namespace ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -
```
<!-- guide:prerequisites.namespace end -->

**Create the `llm-d-hf-token` secret** in your target namespace with the key [`HF_TOKEN`](../../helpers/hf-token.md) matching a valid HuggingFace token to pull models:

<!-- guide:prerequisites.secrets start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl create secret generic llm-d-hf-token \
  --from-literal="HF_TOKEN=${HF_TOKEN}" \
  --namespace "${NAMESPACE}" \
  --dry-run=client -o yaml | kubectl apply -f -
```
<!-- llm-d-cicd:skip end -->
<!-- guide:prerequisites.secrets end -->

## Installation Instructions

### 1. Deploy the llm-d Router

**Prepare the paths to the `helm` values files** for the `llm-d` router (used in the deployment command below):

<!-- guide:deploy.router_values start -->
```bash
# Paths to values files
export ROUTER_BASE_VALUES="${REPO_ROOT}/guides/recipes/router/base.values.yaml"
export ROUTER_VALUES="${REPO_ROOT}/guides/${GUIDE_NAME}/router/${HOST_TYPE}/${GUIDE_NAME}-cpu.values.yaml"
```
<!-- guide:deploy.router_values end -->

> [!NOTE]
> The router values configure two prefix-cache scorers: one for the accelerator (HBM) cache and one for the CPU tier. The HBM producer sets `capacityTiers: [hbm]` so its index stays at the HBM size when the model server reports its host tier (SGLang HiCache; vLLM after v0.32.0); without it the two indexes would be the same size. vLLM releases up to v0.32.0 do not report the size of the CPU tier, so you set the CPU producer's capacity (`lruCapacityPerServer`) by hand. The unit is a router block of 64 tokens:
>
> `lruCapacityPerServer` = CPU tier bytes per pod / (64 × KV bytes per token)
>
> The `single-host` value (19200) is for the default NVIDIA vLLM native overlay. If you use a different connector, model, or tier size, change it. For Qwen3-32B, the KV cache is 256 KiB per token, so one router block is 16 MiB:
>
> | Overlay | CPU tier per pod | `lruCapacityPerServer` |
> | --- | --- | --- |
> | NVIDIA vLLM `native` (default) | 300 GiB | 19200 |
> | NVIDIA vLLM `native`, `VARIANT=fs` | 100 GiB | 6400 |
> | AMD or Intel XPU vLLM `native` | 100 GiB | 6400 |
> | NVIDIA or AMD vLLM `lmcache-connector` | 100 GiB × 2 ranks | 12800 |
> | NVIDIA SGLang `native` (HiCache) | 200 GB × 2 ranks | 23800 |
> | TPU v5p SGLang `native` (HiCache; fp8 KV) | 32 GB × 4 ranks | 15250 |
> | TPU v7 SGLang `native` (HiCache; fp8 KV) | 32 GB × 8 ranks | 15250 |
> | AMD SGLang `native` (HiCache; DeepSeek-V4-Flash, `--hicache-ratio=1.15`) | ~198 GB × 2 ranks | 745000 |
> | AMD SGLang `umbp`, `VARIANT=cpu` (DeepSeek-V4-Flash, ~4.2 KB per token per pod) | 400 GB per pod | 1500000 |
> | AMD SGLang `umbp`, `VARIANT=nvme` (DeepSeek-V4-Flash) | 4 GB DRAM + 1 TB NVMe per pod | 3760000 |
> | Intel XPU vLLM `lmcache-connector` MP (Qwen3-8B, 144 KiB per token) | 20 GiB per node | 2275 with one pod per node |
> | Rebellions NPU vLLM `lmcache-connector` (MiniMax-M2.7, 124 KiB per token, 512-token router blocks, one endpoint per rank) | 50 GiB × 4 ranks | 825 per rank |
>
> XPU LMCache MP shares its CPU pool among all model pods on a node. If several pods share it, divide the node's capacity among them when setting `lruCapacityPerServer`; the router tracks each pod separately.
>
> For SGLang HiCache every TP rank holds the same tokens, so the capacity is the per-rank host pool the engine logs at startup (`Allocating kv hierarchical KV host pool: <tokens> tokens`; for DeepSeek-V4 the `deepseek_v4_c4` pool's `pages` × 256) divided by 64.
> A UMBP pool is shared by the TP ranks; DeepSeek-V4's KV is the same on every rank and the linker stores it once per pod (~4.2 KB per token in FP8, the engine's `bytes_per_full_token`; the pool measured ~3.4 KB per token, so 400 GB holds ~1.8M blocks), and the UMBP rows divide the pool bytes by 64 tokens of that (the NVMe row counts the NVMe tier, where pages offloaded from DRAM end up).
>
> The UMBP rows are conservative: they use the engine's per-token size, which is larger than what the pool stores per token. On TPU the `page_first_fused` host layout stores 32 KiB per token per rank for Qwen3-32B (976,576 tokens per 32 GB rank), twice the fp8 device footprint, which is why the TPU rows hold fewer blocks than the tier bytes suggest.
>
> For TPU, `tpu/v6` and `tpu/v7` size the host DRAM tier via `cpu_bytes_to_use` in `TPURaidenOffloadingConnector` (`tpu/v5p` uses `TPU_OFFLOAD_NUM_CPU_CHUNKS`). MooncakeStore uses one pool for all pods, so a per-pod value does not apply. The `multi-host` values are for `Qwen/Qwen3.5-397B-A17B-FP8` on TPU v7 (`2x2x2`, TP=16, EP, 256 GiB host tier per group).
>
> **TPU v7 single-host with vLLM:** layer [`router/single-host/tpu-v7.values.yaml`](router/single-host/tpu-v7.values.yaml) after `ROUTER_VALUES` (`-f ${REPO_ROOT}/guides/${GUIDE_NAME}/router/single-host/tpu-v7.values.yaml`). It sets 4352-token router blocks (the engines' `--block-size`) and a 262k match window to match the DP=8 × TP=1 Qwen3.5-397B engines, and sizes the CPU producer for the 8 × 32 GiB host tier per pod, the same values as the [Qwen3.5-397B model guide](../models/qwen3-5-397b/router/qwen3-5-397b.values.yaml).
> Do not layer it for SGLang on TPU: the `tpu/v5p` and `tpu/v7` SGLang overlays serve Qwen3-32B with 64-token pages, so they use the default `ROUTER_VALUES` with `lruCapacityPerServer` from the table above.

**(Optional) Enable Prometheus monitoring on the `llm-d` router** by defining `MONITORING_VALUES` (see [Collect Metrics](../../docs/operations/observability/metrics.md)):

<!-- tabs:start group=monitoring -->
<details open>
<summary><b>OSS Prometheus / OpenShift</b></summary>

<!-- guide:deploy.monitoring_values.standard start -->
<!-- llm-d-cicd:skip start -->
```bash
# only when MONITORING=true:
export MONITORING_VALUES="-f ${REPO_ROOT}/guides/recipes/router/features/monitoring.values.yaml"
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.monitoring_values.standard end -->

</details>
<details>
<summary><b>GKE (Managed Prometheus)</b></summary>

<!-- guide:deploy.monitoring_values.gke start -->
<!-- llm-d-cicd:skip start -->
```bash
# only when MONITORING=true and INFRA_PROVIDER=gke:
export MONITORING_VALUES="-f ${REPO_ROOT}/guides/recipes/router/features/monitoring-gke.values.yaml"
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.monitoring_values.gke end -->

</details>
<!-- tabs:end -->

**(Rebellions NPU only) Layer the NPU router values**, which list the four data-parallel rank ports and match prefixes in both tiers at the runtime's 512-token sub-block:

<!-- guide:deploy.accelerator_values[0] start -->
<!-- llm-d-cicd:skip start -->
```bash
export ACCELERATOR_VALUES="-f ${REPO_ROOT}/guides/${GUIDE_NAME}/router/single-host/npu.rbln.values.yaml"
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.accelerator_values[0] end -->

**Deploy the router** in [Standalone Mode](../../docs/architecture/router/proxy.md), with an Envoy sidecar in front of the router. The release name `${GUIDE_NAME}` is mandatory: the `InferencePool` selector matches a guide label that pairs with this release. To front the router with a Kubernetes Gateway instead, see Gateway Mode in the [Optimized Baseline](../optimized-baseline/README.md#1-deploy-the-llm-d-router).

<!-- guide:deploy.standalone start -->
```bash
helm install ${GUIDE_NAME} \
  ${ROUTER_STANDALONE_CHART} \
  -f ${ROUTER_BASE_VALUES} \
  ${MONITORING_VALUES} \
  -f ${ROUTER_VALUES} \
  ${ACCELERATOR_VALUES:-} \
  -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
```
<!-- guide:deploy.standalone end -->

### 2. Deploy the Model Server

For model sources, caching, and startup optimization, see the [Model Loading and Startup Acceleration operations guide](../../docs/operations/startup/model-loading-and-startup.md).

#### Filesystem tier

For `VARIANT=fs` with the `native` or `lmcache-connector` connector, **provision the shared PVC** first (`llm-d-kv-cache-storage`, mounted at `/mnt/files-storage`). The `amd-ci` overlays ship their own PVC, and MooncakeStore persists to the Mooncake Client's SSD pool instead:

<!-- guide:deploy.storage start -->
```bash
# only when VARIANT=fs and CONNECTOR=native or lmcache-connector and INFRA_PROVIDER=base or gke:
# ReadWriteMany PVC for the filesystem tier, mounted at /mnt/files-storage
envsubst < ${REPO_ROOT}/guides/${GUIDE_NAME}/manifests/pvc.yaml | kubectl apply -n ${NAMESPACE} -f -

# only when VARIANT=nvme and CONNECTOR=umbp and INFRA_PROVIDER=base:
# ReadWriteOnce PVC on a node-local StorageClass for the UMBP SSD tier, mounted at /mnt/umbp-nvme
envsubst < ${REPO_ROOT}/guides/${GUIDE_NAME}/manifests/pvc-nvme.yaml | kubectl apply -n ${NAMESPACE} -f -
```
<!-- guide:deploy.storage end -->

The filesystem tier works with any storage system that exposes a ReadWriteMany PVC over standard POSIX file access. The following backends have setup guides; others (for example CephFS) work through the same PVC mechanism:

| Backend | `STORAGE_CLASS` | Setup |
| ------- | --------------- | ----- |
| GCP Lustre (GKE) | `lustre-class` | [GCP Lustre guide](./manifests/backends/lustre/README.md) |
| AWS EFS | `efs-sc` | [EFS guide](./manifests/backends/aws/README.md) |

<details data-when="ACCELERATOR_TYPE=tpu/v7">
<summary><b>Google TPU7x filesystem tier</b></summary>

On TPU7x, `VARIANT=fs` uses Torch TPU's `TPURaidenOffloadingConnector` with a storage tier instead of vLLM's generic `OffloadingConnector`. The engine and the host tier are the same as `VARIANT=cpu` (`DP=8 × TP=1`, EP, fp8 KV, 262k context, 32 GiB host tier per engine); the filesystem is a third tier behind them.
Every block the connector offloads is written to the host tier and, write-through, to `raiden_storage_path` on the shared PVC (a save completes only once the files are written). On a miss in HBM and the host tier, a block found in storage is recalled into host staging blocks taken from the host tier and then copied to HBM, so a replica that has never seen a prefix restores it from the filesystem. Every pod sets `PYTHONHASHSEED=0`: storage keys are prefix-block hashes, so replicas must hash identically to read each other's blocks (the engine refuses to start the tier without it).

The storage tier is configured through `kv_connector_extra_config` (each key also has an environment-variable form; the config key wins; reference: [vllm-torchtpu#1558](https://github.com/vllm-project/vllm-torchtpu/pull/1558) and the [vLLM-TorchTPU docs](https://vllm-torchtpu.readthedocs.io/en/latest/)):

| Key | Overlay value | Default | What it does |
| --- | --- | --- | --- |
| `raiden_storage_path` | `/mnt/files-storage/kv` | unset (tier off) | Absolute directory on the shared PVC. Setting it turns the tier on. |
| `raiden_storage_type` | — | `posix` | Backend type; `posix` is the only one today. |
| `raiden_storage_model_name` | — | the served model | Per-model subdirectory under the path. Leave unset unless you want several deployments to share one directory, or one model to use several. |
| `raiden_storage_capacity_gb` | — | unset | Capacity reported to the store; not enforced. Eviction is the storage system's or an external controller's job. |
| `raiden_storage_properties.direct_io` | `true` | `false` | Bypass the page cache for KV files. Keep on for Lustre and other parallel filesystems so block reads do not compete with weights for host RAM. |
| `raiden_storage_properties.metadata_cache_max_entries` | `1048576` | `0` (off) | Entries in the store's metadata cache, which remembers which block files exist so hot-prefix lookups skip the filesystem. `-1` = unbounded. One entry per stored block; size it to the number of blocks you expect to keep hot. |
| `raiden_storage_properties.metadata_cache_ttl_secs` | `86400` | `60` | How long a metadata entry is trusted before the file is re-checked. Lower it if another system deletes files from the tier; `-1` never expires. |
| `raiden_storage_properties.storage_io_thread_pool_size` | — | `16` | Threads for storage reads and writes per engine. Raise with high-parallelism filesystems if `external_prefix_cache_hits` lag behind lookups. |
| `raiden_storage_properties.lookup_batch_size` | — | `32` | Blocks checked per lookup round-trip to the store. |

Properties the connector sets itself (`root_dir`, `model_name`, `capacity_bytes`, `tp_size`, `tp_rank`) cannot be overridden, and the tier refuses to start under pipeline parallelism. Files are keyed by TP and PCP rank, so the storage layout is tied to the engine's parallelism; changing `DP`/`TP` means a new directory, not a corrupt one.

Validated with [Google Cloud Managed Lustre](./manifests/backends/lustre/README.md) on a `2x2x1` tpu7x slice: a 22k-token prompt primed on one pod was restored from the filesystem tier on a fresh pod (`vllm:external_prefix_cache_hits_total`), with identical output. The P/D guide's TPU7x overlay does not use the storage tier yet.

</details>

The native connectors do not evict data from the shared tier. Capacity is managed by the storage system or by an external controller; a reference PVC evictor is available in the [llm-d-kv-cache repository](https://github.com/llm-d/llm-d-kv-cache). For XPU LMCache MP filesystem configuration and eviction, see [Intel XPU LMCache MP](#intel-xpu-lmcache-mp).

#### Intel XPU LMCache MP

Set `ACCELERATOR_TYPE=xpu`, `MODEL_SERVER=vllm`, `CONNECTOR=lmcache-connector`, `MODEL=Qwen/Qwen3-8B`, and `INFRA_PROVIDER=base` in the environment setup above. Choose `VARIANT=cpu` or `fs`; for `fs`, provision the RWX PVC first as described in [Filesystem tier](#filesystem-tier).

Both overlays use the [LMCache llm-d MP integration](https://docs.lmcache.ai/production/llm_d.html), replacing the [deprecated in-process connector](https://docs.lmcache.ai/legacy/index.html). The [cache DaemonSet and Service](./modelserver/xpu/vllm/lmcache-connector/cpu/base/lmcache.yaml) provide a 20 GiB CPU pool per Intel node. Each model pod connects to its node's server through `internalTrafficPolicy: Local`, using inline ZMQ transfers.

Match the model and cache node selectors to your Intel nodes, and ensure a ready cache server on each model node. The DaemonSet reserves its CPU pool even on selected nodes without model pods.

In MP mode, the vLLM container still needs LMCache's client connector and XPU transfer extension. These dependencies are installed by [docker/Dockerfile.xpu](../../docker/Dockerfile.xpu).

After changing cache-server arguments or images, or switching tiers, wait for `daemonset/xpu-vllm-lmcache` to finish its rollout, then restart `deployment/xpu-vllm-decode` to reconnect clients. Cache-server restarts clear the CPU pool.

For `VARIANT=fs`, the [filesystem patch](./modelserver/xpu/vllm/lmcache-connector/fs/base/patch-lmcache.yaml) mounts `llm-d-kv-cache-storage` on the cache servers at `/mnt/files-storage`, using `/mnt/files-storage/kv-cache/mp` for MP files. Legacy cache files are not migrated. Direct I/O is enabled, so the filesystem must support it. The 100 GiB LRU limit tracks files written by each server process; it does not cap total PVC usage, which needs storage-level capacity management.

#### NVMe tier

For `CONNECTOR=umbp` with `VARIANT=nvme`, the UMBP pool adds an NVMe tier of segment files on a **node-local** volume, behind its DRAM tier (a backend policy: DRAM pages move to NVMe once DRAM is 60% full and are copied back on a read): `llm-d-kv-cache-nvme`, a ReadWriteOnce PVC mounted at `/mnt/umbp-nvme`, created by the `deploy.storage` block above with `STORAGE_CLASS` set to a node-local provisioner (for example `local-path`; the `amd-ci` overlay ships its own).
Node-local means both replicas are scheduled onto the node that holds the volume, each writing its own directory; the tier is a cache (the pool evicts by capacity) and is not shared between nodes. On cloud VMs whose NVMe is wiped on stop/start, nothing needs to be preserved.
Sizing, endurance and the pool sidecar are described in [ROCm SGLang overlays](./modelserver/amd/sglang/README.md).

#### MooncakeStore

For `CONNECTOR=mooncake-store`, **deploy the [Mooncake Master](../../helpers/mooncake-master-store/) metadata service**, and for `VARIANT=fs` the Mooncake Client. The Client allocates its CPU DRAM and SSD pool at startup and registers it with the Master, so sizing is set before deployment (this overlay raises the [helper defaults](../../helpers/mooncake-client/) of 40 GB DRAM and 500 GB SSD to 80 GB DRAM and 1 TB SSD per node):

> [!NOTE]
> Both variants use RDMA. The model server pods (and the Mooncake Client for `fs`) request `rdma/ib: 1`, so nodes must expose that resource or the pods stay `Pending`. See [RDMA and Networking Configuration](../../docs/infrastructure/rdma/README.md).

<!-- guide:deploy.mooncake start -->
<!-- llm-d-cicd:skip start -->
```bash
# only when CONNECTOR=mooncake-store:
# Mooncake Master metadata service (namespace mooncake); use .../monitoring to also scrape it
kubectl apply -k ${REPO_ROOT}/helpers/mooncake-master-store/base/

# only when CONNECTOR=mooncake-store and VARIANT=fs:
# Mooncake Client DaemonSet that owns the CPU DRAM + SSD pool, sized for Qwen3-32B
kubectl apply -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/gpu/vllm/mooncake-store/fs/mooncake-client/
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.mooncake end -->

#### Model servers

**Apply the Kustomize overlay** for your accelerator, model server, connector, and tier (`INFRA_PROVIDER=gke` applies to NVIDIA GPU and TPU on GKE, `amd-ci` to the AMD CI cluster; use `base` elsewhere). With `HOST_TYPE=multi-host`, TPU v7 runs `Qwen/Qwen3.5-397B-A17B-FP8` across two hosts (`2x2x2`, one TP=16 EP engine, fp8 KV, 262k context, 256 GiB host tier on the leader) with a LeaderWorkerSet instead; deploy the router with the same `HOST_TYPE` so it routes only to the leader pods:

<!-- guide:deploy.modelserver start -->
```bash
# only when HOST_TYPE=single-host:
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${CONNECTOR}/${VARIANT}/${INFRA_PROVIDER}/
```
<!-- llm-d-cicd:skip start -->
```bash
# only when HOST_TYPE=multi-host:
# TPU v7 multi-host (LeaderWorkerSet), serving Qwen/Qwen3.5-397B-A17B-FP8
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/tpu/v7/vllm/native/cpu/multi-host/
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.modelserver end -->

<details data-when="ACCELERATOR_TYPE=tpu/v6,tpu/v7">
<summary><b>Google TPU notes</b></summary>

- **Host tier is Torch TPU's TPU Sync (`tpu-sync`) store.** `tpu/v6` and `tpu/v7` use `TPURaidenOffloadingConnector` (`vllm_torchtpu.offload.raiden_connector`, `kv_role: kv_both`) with the TPU Sync KV cache manager and unified HBM/host block pool (`TPU_USE_RAIDEN_KV_CACHE_MANAGER=1`, `TPU_VLLM_ENABLE_UNIFIED_BLOCK_POOL=1`) instead of vLLM's generic `OffloadingConnector`.
  The tiers are filled lowest-latency first: HBM at `--gpu-memory-utilization=0.90`, then host DRAM, and only then (`VARIANT=fs`) the filesystem. `cpu_bytes_to_use` is per engine: `tpu/v6` runs one TP=8 engine with a 100 GiB tier; `tpu/v7` single-host runs the same DP=8 × TP=1 (EP, fp8 KV, 262k) engines as the [Qwen3.5-397B model guide](../models/qwen3-5-397b/README.md) with the same 32 GiB tier each, so 8 × 32 GiB = 256 GiB pinned per pod (64 GiB per engine also fits in 850Gi but measured ~800 GiB RSS, leaving ~50 GiB headroom); `fs` keeps that host tier and adds the storage tier behind it.
  Each engine also pins a 16 GiB staging buffer (`TPU_PREMAPPED_BUFFER_SIZE`), so `tpu/v6` requests 900Gi (`ct6e-standard-8t` has 1440 GB) and `tpu/v7` requests 850Gi (`tpu7x-standard-4t` has ~919 GiB allocatable).
- **Multi-host scope.** `HOST_TYPE=multi-host` ships the host-DRAM tier only (`VARIANT=cpu`); the filesystem tier (`VARIANT=fs`) is a single-host configuration and has not been validated across hosts. Multi-host serving with the Torch TPU stack is functionally validated on a `2x2x2` tpu7x slice: this guide's LeaderWorkerSet (Qwen3.5-397B, TP=16, EP, host tier via `store_server_ip`) and the [GLM-5.2 guide](../models/glm-5-2/README.md)'s `tpu7x-2x2x2-dp16` LeaderWorkerSet (DP=16, EP), which also carries an `inference-perf` run.
- **Verifying the host tier.** With the auto-selected fp8 KV cache the v6e HBM pool holds on the order of 10^6 tokens, so the host tier is only read back after real HBM eviction. Watch `vllm:external_prefix_cache_hits_total` on the model server; `prefix_cache_hits_total` alone means the hit came from HBM.
- **GKE TPU node requirements.** Weights are downloaded once per node into `/var/cache/huggingface` (a `hostPath`), so size the boot disk for the checkpoint: ≥ 200 GB for Qwen3-32B on v6e (66 GB), ≥ 1 TB for Qwen3.5-397B-A17B-FP8 on TPU7x (406 GB: a 600 GB disk leaves only ~20 GiB of allocatable headroom once the image and compile cache are counted; the 100 GB node-auto-provisioning default is evicted mid-download),
  `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"` under the `OPTIMIZE_UTILIZATION` autoscaler profile. The Deployment uses `strategy: Recreate` (fixed-size TPU pools).

</details>

<details data-when="ACCELERATOR_TYPE=tpu/v5p,tpu/v7;MODEL_SERVER=sglang">
<summary><b>Google TPU SGLang notes</b></summary>

- **SGLang on TPU v5p and v7 (`MODEL_SERVER=sglang`).** The `tpu/v5p/sglang/native/cpu` and `tpu/v7/sglang/native/cpu` overlays serve `Qwen/Qwen3-32B` with the Torch TPU SGLang image (`tpu-sglang`): one engine per `2x2x1` slice (TP=4 over the 4 chips of a v5p `ct5p-hightpu-4t`, TP=8 over the 8 TensorCores of a `tpu7x-standard-4t`), `--enable-torch-compile` with startup bucket precompilation, the fp8 KV cache that is the TPU default, and a 131,072-token device pool (`--max-total-tokens`).
  The overlays compile with `--tpu-compile-tracer=direct` instead of the default Dynamo tracer: on the `v0.1.0-tpu` image the Dynamo-traced prefill program perturbs the last-token logits of any prefill chunk longer than one 2048-token KV tile at TP >= 4, which shows up as a wrong first token ([sglang-torchtpu#1700](https://github.com/sgl-project/sglang-torchtpu/issues/1700)). The direct tracer is correct for the same prefills and starts the server in about a quarter of the time; the `optimized-baseline` SGLang overlays still use the Dynamo tracer. Drop the flag once the fix ships in the image.
  The host tier is SGLang HiCache through the Torch TPU io backend: `--enable-hierarchical-cache --hicache-io-backend=torch_tpu --hicache-mem-layout=page_first_fused --hicache-write-policy=write_through --hicache-size=32` (GB per TP rank: 128 GB per pod on v5p, 256 GB per pod on v7).
  The `torch_tpu` backend requires the `page_first_fused` layout and a Pallas RPA attention backend (the default), serves dense MHA models only (no MLA and no hybrid sliding-window models), and has no filesystem tier in this image, so `VARIANT=fs` is vLLM-only on TPU.
  Verify the host tier as for SGLang on GPU: `sglang:cached_tokens_total{cache_source="host"}` and `sglang:load_back_tokens_total` grow once HBM evicts, and the scheduler log reports `#host-hit-token`.
- **Memory and the checkpoint.** The v7 pod requests 512Gi for the host pool, the bf16 checkpoint, the eight TP processes and a 64Gi `/dev/shm`, which also holds the Torch TPU compile cache, and the `gke` overlay keeps the checkpoint in the node's HuggingFace cache (`gke-model-cache-hostpath`).
  The v5p pod requests 320Gi and keeps the checkpoint in a 120Gi memory-backed `emptyDir` instead, because the nightly cluster's v5p Spot nodes have 100 GB boot disks ([#2884](https://github.com/llm-d/llm-d/issues/2884)); the ~62 GB download is repeated on every pod start and counts against the pod's memory limit.

</details>

<details data-when="ACCELERATOR_TYPE=amd;MODEL_SERVER=sglang">
<summary><b>AMD ROCm SGLang notes</b></summary>

- **HiCache (`CONNECTOR=native`).** `amd/sglang/native/cpu` is the ROCm counterpart of the NVIDIA SGLang overlay: `--enable-hierarchical-cache --hicache-ratio=1.15 --hicache-write-policy=write_through --hicache-io-backend=direct --hicache-mem-layout=page_first_direct` (the DeepSeek-V4 cookbook's MI355X HiCache flags; DeepSeek-V4 HiCache rejects `--hicache-size` and sizes the host pool as a ratio of the GPU KV pool), ~200 GB of pinned host memory per TP rank (~400 GB per pod), and `--enable-cache-report` so every response carries `usage.prompt_tokens_details.cached_tokens`.
- **MoRI UMBP (`CONNECTOR=umbp`).** The pod gains a `umbp-pool` sidecar running `umbp_standalone_server` from the same image (the AMD SGLang lanes pin `v1.0.0-rocm724-mi35x`); the engine links its radix cache to it with `--enable-unified-cache-external-linker --unified-cache-external-linker-backend=mori` and no HiCache tier. The pool is its own process: it keeps its contents when the engine container restarts, and has its own memory limit (its DRAM tier lives in `/dev/shm`).
  It serves no metrics endpoint in this release (only a UMBP master does): pool hits show as `sglang:cached_tokens_total{cache_source="host"}` on the engine, NVMe traffic as `[SsdPerf/tier]` lines in the pool log.
  Because the pool maps the engine's KV buffers through HIP IPC by device ordinal, the sidecar runs privileged and narrows `ROCR_VISIBLE_DEVICES` to the GPU UUIDs the engine publishes at startup; clusters that forbid privileged containers can run the pool inside the engine container instead (`UMBP_STANDALONE_AUTO_START=1`, at the cost of restart survival).
  `VARIANT=cpu` gives the pool 400 GB of DRAM (the HiCache lane's host memory); `VARIANT=nvme` keeps a 4 GB DRAM tier and adds 1 TB of NVMe per pod. Details, log lines and sizing: [ROCm SGLang overlays](./modelserver/amd/sglang/README.md).
- **Model.** All three AMD SGLang lanes serve `deepseek-ai/DeepSeek-V4-Flash-0731` on two replicas at TP=2 (set `MODEL` accordingly): SGLang's UMBP direct linker accepts MLA/DSA-class and hybrid KV pools, not plain GQA ones such as Qwen3-32B, and the HiCache lane serves the same model so the tiers compare on one workload. DeepSeek-V4's KV is the same on every TP rank; HiCache keeps a copy per rank, the UMBP pool one per pod, so at equal host DRAM the pool holds TP times the tokens (2x here, 4x at TP=4).
- **No spill at this shape.** A TP=2 DeepSeek-V4-Flash engine holds about 41M tokens of KV in HBM (FP8, ~4 KB per token), so these lanes demonstrate the wiring, the pool and the tiers (every computed page is copied to the tier), not an offload-throughput number. The checks below empty the HBM cache with `/flush_cache` to show a load from the tier.
- **A failed pool load aborts the request.** SGLang returns an empty completion instead of recomputing when the linker cannot load a matched prefix (it still counts the cached tokens), so size the pool's NVMe staging arena for the longest context (see the overlay README).

</details>

The ROCm native CPU overlay raises vLLM's Triton swap threshold so CPU-to-GPU loads use the fast path (the filesystem overlay leaves it unchanged); see [ROCm vLLM native offloading](./modelserver/amd/vllm/native/README.md).

**(Optional) Deploy the monitoring resources for model servers** (see [Collect Metrics](../../docs/operations/observability/metrics.md)):

<!-- tabs:start group=monitoring -->
<details open>
<summary><b>OSS Prometheus / OpenShift</b></summary>

<!-- guide:deploy.monitoring start -->
```bash
# only when MONITORING=true:
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/recipes/modelserver/components/monitoring

# only when MONITORING=true and ACCELERATOR_TYPE=xpu and MODEL_SERVER=vllm and CONNECTOR=lmcache-connector:
if [ "${MONITORING}" = true ] && [ "${ACCELERATOR_TYPE}" = xpu ] && [ "${MODEL_SERVER}" = vllm ] && [ "${CONNECTOR}" = lmcache-connector ]; then
  kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/xpu/vllm/lmcache-connector/monitoring
fi
```
<!-- guide:deploy.monitoring end -->

</details>
<details>
<summary><b>GKE (Managed Prometheus)</b></summary>

No manual `PodMonitor` deployment is required when [GKE automatic application monitoring](../../docs/operations/observability/metrics.md#step-1-scrape-model-server-metrics) is enabled; GKE automatically provisions `PodMonitoring` resources for the model servers.

</details>
<!-- tabs:end -->

## Verification

### 1. Get the IP of the Proxy

<!-- guide:verify.endpoint.standalone start -->
```bash
export IP=$(kubectl get service ${GUIDE_NAME}-epp -n ${NAMESPACE} -o jsonpath='{.spec.clusterIP}')
```
<!-- guide:verify.endpoint.standalone end -->

### 2. Send Test Requests

For `VARIANT=fs`, **check that the shared PVC is `Bound`** first:

<!-- guide:verify.tests.pvc start -->
```bash
# only when VARIANT=fs and CONNECTOR=native or lmcache-connector:
kubectl get pvc llm-d-kv-cache-storage -n ${NAMESPACE}

# only when VARIANT=nvme and CONNECTOR=umbp:
kubectl get pvc llm-d-kv-cache-nvme -n ${NAMESPACE}
```
<!-- guide:verify.tests.pvc end -->

**Check that `MODEL` matches the model the servers load** (the step fails and prints the right value if it does not):

<!-- guide:verify.tests.model start -->
```bash
# Fail fast if MODEL does not match the model the servers load (two
# sub-variants serve a different model; see the MODEL comment above).
# `false` (not `exit 1`) fails the step without closing an interactive shell.
POD=$(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME} \
    -o go-template='{{range .items}}{{$i := index .metadata.labels "leaderworkerset.sigs.k8s.io/worker-index"}}{{if or (not $i) (eq $i "0")}}{{.metadata.name}} {{end}}{{end}}' | awk '{print $1}')
SERVED=$(kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${POD}:8000/proxy/v1/models" \
  | grep -o '"id": *"[^"]*"' | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
echo "model servers serve: ${SERVED}"
[ "${SERVED}" = "${MODEL}" ] \
  || { echo "MODEL=${MODEL} does not match the served model: export MODEL=${SERVED}" >&2; false; }
```
<!-- guide:verify.tests.model end -->

**Send a completion request from a temporary pod inside the cluster:**

<!-- guide:verify.tests.request start -->
```bash
kubectl run curl-test --rm -i --restart=Never \
  --image=${CURL_TEST_IMAGE} \
  --namespace="${NAMESPACE}" \
  --env="IP=${IP}" \
  --env="MODEL=${MODEL}" \
  -- /bin/sh -c 'curl -sS -X POST "http://${IP}/v1/completions" -H "Content-Type: application/json" -d "{\"model\": \"${MODEL}\", \"prompt\": \"How are you today?\"}"'
```
<!-- guide:verify.tests.request end -->

### 3. Verify KV-cache offloading

A served request only proves the stack is up. To confirm that the model servers write KV-cache blocks to the offload tier, send a burst of requests that share a long prompt prefix and read the offload counters of every model server pod.

**Send 10 requests that share a ~2k-token prefix:**

<!-- guide:verify.tests.shared_prefix start -->
```bash
# 10 requests that share a ~2k-token prefix and differ only in the last sentence
kubectl run prefix-test --rm -i --restart=Never \
  --image=${CURL_TEST_IMAGE} \
  --namespace="${NAMESPACE}" \
  --env="IP=${IP}" \
  --env="MODEL=${MODEL}" \
  -- /bin/sh -c 'P=$(for i in $(seq 1 100); do printf "Evicted KV-cache blocks move to CPU RAM and are loaded back instead of recomputed. "; done)
    for i in $(seq 1 10); do
      curl -sS -o /dev/null -w "request ${i}: HTTP %{http_code}\n" -X POST "http://${IP}/v1/completions" \
        -H "Content-Type: application/json" \
        -d "{\"model\": \"${MODEL}\", \"prompt\": \"${P} Question ${i}: what is llm-d?\", \"max_tokens\": 16}"
    done'
```
<!-- guide:verify.tests.shared_prefix end -->

**Read the offload counters** of every model server pod. What to expect on the pod that served the burst:

<!-- tabs:start group=engine -->
<details open>
<summary><b>vLLM</b></summary>

<!-- guide:verify.tests.offload_metrics[0] start -->
```bash
# Offload counters of every model server pod, read through the
# Kubernetes API server proxy (no port-forward needed). On TPU
# multi-host only LeaderWorkerSet leaders (worker-index 0) serve :8000.
for pod in $(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME} \
    -o go-template='{{range .items}}{{$i := index .metadata.labels "leaderworkerset.sigs.k8s.io/worker-index"}}{{if or (not $i) (eq $i "0")}}{{.metadata.name}} {{end}}{{end}}'); do
  echo "== ${pod}"
  kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${pod}:8000/proxy/metrics" \
    | grep -E '^(vllm:(kv_offload_(store|load)_bytes_total|external_prefix_cache_(hits|queries)_total)|lmcache:(local_cache_usage|retrieve_hit_rate))' || true
done
if [ "${ACCELERATOR_TYPE}" = xpu ] && [ "${CONNECTOR}" = lmcache-connector ]; then
  for pod in $(kubectl get pods -n ${NAMESPACE} \
      -l app.kubernetes.io/name=lmcache,app.kubernetes.io/instance=tiered-prefix-cache-xpu \
      -o jsonpath='{.items[*].metadata.name}'); do
    echo "== ${pod} (LMCache MP)"
    kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${pod}:8080/proxy/metrics" \
      | grep -E '^lmcache_mp_(l1_(write|read|memory_usage)|l2_(store_completed|load_completed|prefetch_load_completed))' || true
  done
fi
```
<!-- guide:verify.tests.offload_metrics[0] end -->

With `CONNECTOR=native`, `vllm:kv_offload_store_bytes_total` is above zero (the prefix blocks were written to the CPU tier) and `vllm:external_prefix_cache_queries_total` counts the prompt tokens looked up in the offload tier. On the TPU, LMCache, and MooncakeStore connectors, look at `vllm:external_prefix_cache_queries_total`. NVIDIA and AMD LMCache overlays also report `lmcache:local_cache_usage` on the model pod.
XPU LMCache MP reports `lmcache_mp_l1_write_chunks_total` on the cache server's HTTP port 8080; `VARIANT=fs` also reports `lmcache_mp_l2_store_completed_objects_chunks_total`. The burst should make the store counters positive. Retrieval needs a separate [XPU MP check](#intel-xpu-lmcache-mp-retrieval).

For `CONNECTOR=native` on GPU, AMD, and Intel XPU, **assert that blocks were offloaded**; the step fails if the stored bytes are still zero:

<!-- guide:verify.tests.offload_gate start -->
```bash
# only when MODEL_SERVER=vllm and CONNECTOR=native and ACCELERATOR_TYPE=gpu or amd or xpu:
# Gate: the native OffloadingConnector writes every computed block to
# the offload tier, so after the burst above the bytes stored, summed
# over all model server pods, must be above zero.
if [ "${MODEL_SERVER}" = vllm ] && [ "${CONNECTOR}" = native ] && [ "${ACCELERATOR_TYPE#tpu/}" = "${ACCELERATOR_TYPE}" ]; then
  STORED=0
  for pod in $(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME} -o jsonpath='{.items[*].metadata.name}'); do
    STORED=$(kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${pod}:8000/proxy/metrics" \
      | awk -v s="${STORED}" '/^vllm:kv_offload_store_bytes_total/ {s += $NF} END {print s + 0}')
  done
  echo "vllm:kv_offload_store_bytes_total (all pods): ${STORED}"
  awk -v s="${STORED}" 'BEGIN {exit !(s > 0)}' \
    || { echo "no KV-cache blocks were written to the offload tier: the connector is not active" >&2; false; }
fi
```
<!-- guide:verify.tests.offload_gate end -->

</details>
<details>
<summary><b>SGLang</b></summary>

<!-- guide:verify.tests.offload_metrics[1] start -->
<!-- llm-d-cicd:skip start -->
```bash
# HiCache counters of every model server pod, read through the
# Kubernetes API server proxy (no port-forward needed). On TPU
# multi-host only LeaderWorkerSet leaders (worker-index 0) serve :8000.
for pod in $(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME} \
    -o go-template='{{range .items}}{{$i := index .metadata.labels "leaderworkerset.sigs.k8s.io/worker-index"}}{{if or (not $i) (eq $i "0")}}{{.metadata.name}} {{end}}{{end}}'); do
  echo "== ${pod}"
  kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${pod}:8000/proxy/metrics" \
    | grep -E '^sglang[:_](hicache_host_used_tokens|evicted_tokens_total|load_back_tokens_total|cached_tokens_total)' || true
done
```
<!-- llm-d-cicd:skip end -->
<!-- guide:verify.tests.offload_metrics[1] end -->

`sglang:hicache_host_used_tokens` is above zero (the `write_through` policy copies every computed block to host memory).

</details>
<!-- tabs:end -->

Hits from the offload tier (`vllm:external_prefix_cache_hits_total`, `vllm:kv_offload_load_bytes_total`, or `sglang:cached_tokens_total{cache_source="host"}` and `sglang:load_back_tokens_total`) appear once a prefix has been evicted from HBM and is requested again, which happens under real cache pressure rather than with 10 requests.

For `CONNECTOR=umbp` the engine has no HiCache tier and the pool serves no metrics; **check that each engine attached to its pool** from the two containers' logs:

<!-- guide:verify.tests.umbp_metrics start -->
```bash
# only when CONNECTOR=umbp:
# The engine attaches to its pod's pool: the linker's topology line in
# the engine log, and one `registered GPU IPC` line per KV buffer of
# each TP rank in the pool log (the standalone pool serves no metrics).
for pod in $(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME} -o jsonpath='{.items[*].metadata.name}'); do
  echo "== ${pod}"
  kubectl logs -n ${NAMESPACE} ${pod} -c modelserver | grep -m 2 'UMBPDirectLinker topology' || true
  echo "pool: $(kubectl logs -n ${NAMESPACE} ${pod} -c umbp-pool | grep -c 'registered GPU IPC') GPU buffers registered"
done
```
<!-- guide:verify.tests.umbp_metrics end -->

The linker copies every computed page to the pool; **assert that a prefix comes back from the pool** once the HBM cache is empty (the step fails if no cached tokens come back, or if the request was aborted):

<!-- guide:verify.tests.umbp_gate start -->
```bash
# only when CONNECTOR=umbp:
# Gate: a prefix served from the pool. Send a prompt to one pod, empty
# every pod's HBM prefix cache (/flush_cache leaves the pools alone),
# send it again: its cached tokens can only come from the pool. A
# failed pool load aborts the request, so the answer must be non-empty.
IPS=$(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME} -o jsonpath='{.items[*].status.podIP}')
kubectl run umbp-gate --rm -i --restart=Never \
  --image=${CURL_TEST_IMAGE} \
  --namespace="${NAMESPACE}" \
  --env="IPS=${IPS}" \
  --env="MODEL=${MODEL}" \
  -- /bin/bash -c 'set -eo pipefail
    IP=${IPS%% *}
    P=$(for i in $(seq 1 100); do printf "Pages in the UMBP pool are loaded back instead of recomputed. "; done)
    BODY=$(jq -n --arg m "${MODEL}" --arg p "${P} Question: what is llm-d?" "{model: \$m, prompt: \$p, max_tokens: 16}")
    curl -sS -o /dev/null -X POST "http://${IP}:8000/v1/completions" -H "Content-Type: application/json" -d "${BODY}"
    sleep 5
    # SGLang refuses the flush (HTTP 400) while requests run; the gate
    # would then read the prefix from HBM, so a failed flush fails it.
    for ip in ${IPS}; do
      CODE=$(curl -sS -o /dev/null -w "%{http_code}" -X POST "http://${ip}:8000/flush_cache")
      echo "flush_cache ${ip}: HTTP ${CODE}"
      [ "${CODE}" = 200 ] || { echo "/flush_cache was refused: retry once the pods are idle" >&2; exit 1; }
    done
    sleep 2
    OUT=$(curl -sS -X POST "http://${IP}:8000/v1/completions" -H "Content-Type: application/json" -d "${BODY}")
    CACHED=$(echo "${OUT}" | jq -r ".usage.prompt_tokens_details.cached_tokens // 0")
    TEXT=$(echo "${OUT}" | jq -r ".choices[0].text // empty")
    echo "cached tokens after /flush_cache: ${CACHED}"
    [ "${CACHED}" -gt 0 ] && [ -n "${TEXT}" ] \
      || { echo "the prefix was not served from the UMBP pool" >&2; exit 1; }'
```
<!-- guide:verify.tests.umbp_gate end -->

With `VARIANT=nvme`, **push a prefix out of the DRAM tier and read it back from NVMe** on one pod: the step fails unless the prefix comes back cached and the pool logged NVMe reads.

<!-- guide:verify.tests.nvme_spill start -->
```bash
# only when CONNECTOR=umbp and VARIANT=nvme:
# Push a prefix out of the 4 GB DRAM tier and read it back from NVMe,
# all on one pod: prompt S, 40 distinct ~25k-token prompts (~3.4 GB of
# DeepSeek-V4-Flash KV, past the tier's 60% offload watermark),
# /flush_cache, S again. The pool logs one `[SsdPerf/tier] GET` line
# per NVMe read.
POD=$(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME} -o jsonpath='{.items[0].metadata.name}')
kubectl run nvme-spill-test --rm -i --restart=Never \
  --image=${CURL_TEST_IMAGE} \
  --namespace="${NAMESPACE}" \
  --env="IP=$(kubectl get pod ${POD} -n ${NAMESPACE} -o jsonpath='{.status.podIP}')" \
  --env="MODEL=${MODEL}" \
  -- /bin/bash -c 'set -eo pipefail
    long() { for j in $(seq 1 1500); do printf "%s keeps its own context; pages that leave the DRAM tier move to NVMe. " "$1"; done; }
    req() { jq -n --arg m "${MODEL}" --arg p "$1" --argjson n "$2" "{model: \$m, prompt: \$p, max_tokens: \$n}" \
      | curl -sS -X POST "http://${IP}:8000/v1/completions" -H "Content-Type: application/json" -d @-; }
    S="$(long "Session S") Question: what is llm-d?"
    req "${S}" 16 > /dev/null
    for i in $(seq 1 40); do req "$(long "Session ${i}")" 1 > /dev/null; echo "filler ${i} sent"; sleep 2; done
    sleep 15
    CODE=$(curl -sS -o /dev/null -w "%{http_code}" -X POST "http://${IP}:8000/flush_cache")
    echo "flush_cache: HTTP ${CODE}"
    [ "${CODE}" = 200 ] || { echo "/flush_cache was refused: retry once the pod is idle" >&2; exit 1; }
    sleep 2
    OUT=$(req "${S}" 16)
    CACHED=$(echo "${OUT}" | jq -r ".usage.prompt_tokens_details.cached_tokens // 0")
    TEXT=$(echo "${OUT}" | jq -r ".choices[0].text // empty")
    echo "cached tokens of S after the spill: ${CACHED}"
    [ "${CACHED}" -gt 0 ] && [ -n "${TEXT}" ] || { echo "S was not served from the pool" >&2; exit 1; }'
READS=$(kubectl logs -n ${NAMESPACE} ${POD} -c umbp-pool | grep -c 'SsdPerf/tier\] GET' || true)
echo "NVMe reads (pool log batches): ${READS}"
[ "${READS}" -gt 0 ] || { echo "S was not read from the NVMe tier" >&2; false; }
```
<!-- guide:verify.tests.nvme_spill end -->

To see the pool outlive the engine, restart the engine container of one pod (`kubectl exec -n ${NAMESPACE} <pod> -c modelserver -- kill 1`), wait for it to become ready again, and resend a prompt from the burst: the pool's get counters grow and the response's `cached_tokens` covers the prefix, although the new engine process never computed it.

For vLLM `native` with `VARIANT=fs` and at least two model server pods (Intel XPU runs one, so the check is skipped there), the shared tier makes a hit easy to provoke: **send a new prefix to one pod, then to a second pod** that has never seen it. The second pod loads the blocks the first one wrote to the filesystem, so its `vllm:external_prefix_cache_hits_total` is above zero:

<!-- guide:verify.tests.shared_tier start -->
```bash
# only when MODEL_SERVER=vllm and VARIANT=fs and CONNECTOR=native:
# Prime a new prefix on the first pod, then send it to the second pod,
# which has never seen it and must load it from the shared filesystem tier
PODS=($(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME} -o jsonpath='{.items[*].metadata.name}'))
IPS=($(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME} -o jsonpath='{.items[*].status.podIP}'))
if [ ${#PODS[@]} -lt 2 ]; then
  echo "needs at least 2 model server pods, found ${#PODS[@]} (e.g. Intel XPU runs 1): skipping"
else
kubectl run shared-tier-test --rm -i --restart=Never \
  --image=${CURL_TEST_IMAGE} \
  --namespace="${NAMESPACE}" \
  --env="FIRST=${IPS[0]}" \
  --env="SECOND=${IPS[1]}" \
  --env="MODEL=${MODEL}" \
  -- /bin/sh -c 'P=$(for i in $(seq 1 100); do printf "The shared filesystem tier lets every replica reuse KV-cache blocks written by another. "; done)
    for ip in ${FIRST} ${SECOND}; do
      curl -sS -o /dev/null -w "${ip}: HTTP %{http_code}\n" -X POST "http://${ip}:8000/v1/completions" \
        -H "Content-Type: application/json" \
        -d "{\"model\": \"${MODEL}\", \"prompt\": \"${P}\", \"max_tokens\": 1}"
      sleep 10
    done'
kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${PODS[1]}:8000/proxy/metrics" \
  | grep -E '^vllm:external_prefix_cache_hits_total' || true
fi
```
<!-- guide:verify.tests.shared_tier end -->

If the store counters stay at zero, the connector is not active: check that the pod started with the expected `--kv-transfer-config` (or the `--hicache-*` flags on SGLang) and see [Common failure modes](#common-failure-modes). Performance benchmarks for this configuration are not part of this guide: they live with the model-specific guides.

#### Intel XPU LMCache MP retrieval

Keep the test model pod on the same Intel node across restarts:

1. Prime a previously uncached long prefix through the router with temperature 0 and a fixed seed. Wait for positive `lmcache_mp_l1_write_chunks_total`; for `fs`, also wait for `lmcache_mp_l2_store_completed_objects_chunks_total`.
2. Keep the cache server running and restart only vLLM to clear HBM. Repeat the request and require increases in `lmcache_mp_l1_read_chunks_total` and `vllm:external_prefix_cache_hits_total`, with identical output.
3. For `fs`, restart both servers while preserving the PVC, then repeat the request. Require `lmcache_mp_l2_prefetch_load_completed_chunks_total` and external prefix hits to increase, with identical output.

The [offload-counter command](#3-verify-kv-cache-offloading) reads MP counters from cache-server port 8080. `MONITORING=true` also installs the [cache-server PodMonitor](./modelserver/xpu/vllm/lmcache-connector/monitoring/).

## Observability & Troubleshooting

Once monitoring is enabled, use the signals below to operate tiered prefix caching under **sustained load in production or benchmark scenarios** (note that the small number of requests in [Verification](#verification) is only a smoke check and does not create real HBM eviction or steady-state offload traffic). Metric definitions are in the [metric reference](../../docs/operations/observability/model-server-metrics.md#vllm-kv-offloading-metrics) and queries are in the [PromQL reference](../../docs/operations/observability/promql.md#tiered-prefix-cache).

Offloading only pays off when blocks evicted from HBM are loaded back later instead of recomputed. Two views need to agree: the router keeps a separate prefix index per tier (`gpu-prefix-cache-producer` and `cpu-prefix-cache-producer` in this guide's router values), and the model server reports what it actually stored and loaded. Most problems show up as a gap between the two.

### Key metrics for this path

| Signal | Why it matters for tiered prefix cache |
| ------ | -------------------------------------- |
| Offload tier hit rate (`vllm:external_prefix_cache_hits_total` / `vllm:external_prefix_cache_queries_total`) | Prompt tokens found in CPU RAM or the filesystem tier at scheduling time, so they are loaded instead of recomputed. Read it next to the HBM hit rate (`vllm:prefix_cache_hits_total`): under cache pressure the HBM rate drops and this one should pick up the difference |
| Store and load volume (`vllm:kv_offload_store_bytes_total`, `vllm:kv_offload_load_bytes_total`) | Steady stores with almost no loads means evicted blocks are written but never reused, so the tier costs memory and copy time without saving any prefill |
| Load speed (`vllm:kv_offload_load_bytes_total` / `vllm:kv_offload_load_time_total`) | A load has to finish faster than the prefill it replaces. This covers the copy from CPU RAM to the accelerator only; on the filesystem path, reading blocks from storage into CPU RAM happens first and is not included |
| Store allocation failures (`vllm:kv_offload_allocation_failure_total`) | Stores that could not get CPU blocks because too little of the CPU tier was free or evictable. Those chunks are not offloaded, and the model server logs `cannot store chunks` |
| Router prefix index by tier (`llm_d_epp_prefix_indexer_size`, `llm_d_epp_prefix_indexer_hit_ratio`, split by `plugin_name`) | What the router believes each tier holds. The size gauge is the total across pods, so a full CPU index reads about pods × `lruCapacityPerServer` |
| TTFT (`vllm:time_to_first_token_seconds`) | The user-facing payoff of this path. Compare against an HBM-only run at the same load before attributing a change to offloading |

vLLM does not export how full the CPU tier is, which is why `lruCapacityPerServer` on the CPU producer is set by hand; `vllm:kv_offload_cpu_cache_usage_perc` is the share of the CPU tier pinned by in-flight transfers, not its occupancy. SGLang HiCache does export occupancy (`sglang:hicache_host_used_tokens` / `sglang:hicache_host_total_tokens`) and attributes hits by tier with `sglang:cached_tokens_total{cache_source="host"}`. NVIDIA and AMD LMCache overlays report `lmcache:retrieve_hit_rate` and `lmcache:local_cache_usage`.
XPU LMCache MP exports `lmcache_mp_*` metrics from the cache servers, including L1 occupancy and L1/L2 store and read counters; its optional PodMonitor scrapes HTTP port 8080.
A standalone UMBP pool exposes no metrics in this release (`mori_umbp_*` series come from a UMBP master, which a single-node pool does not run). Watch pool hits through the engine's `sglang:cached_tokens_total{cache_source="host"}`, the pool's attach and NVMe activity through its log.

### Common failure modes

- **Offload tier hit rate near zero while the HBM hit rate falls**: blocks are not reaching the offload tier, or they are evicted from it before reuse. If `vllm:kv_offload_store_bytes_total` is flat, confirm the pod started with the connector in `--kv-transfer-config`. If stores are steady but loads stay near zero, either the workload rarely repeats prefixes or the CPU tier is too small for the working set; for the second case, raise `cpu_bytes_to_use`, keeping it within the pod's memory limit.
- **Router CPU index hit ratio well above what the model server reports**: the CPU index records the same prefixes as the HBM index with a larger capacity, so its hit ratio should roughly track HBM plus offload hits. If it runs well above that, the router is steering requests toward blocks the model servers no longer hold. The likely cause is `lruCapacityPerServer` on `cpu-prefix-cache-producer` being larger than what `cpu_bytes_to_use` actually fits, so lower it.
- **TTFT worse than the HBM-only baseline**: loads are slower than recomputing. Check load speed (`vllm:kv_offload_load_bytes_total` / `vllm:kv_offload_load_time_total`), and on filesystem paths check read throughput on the storage backend.
- **Steady store allocation failures**: the CPU tier has no free or evictable blocks when a store is prepared, usually because too many blocks are held by in-flight transfers under high concurrency. `vllm:kv_offload_cpu_cache_usage_perc` staying near 1.0 confirms it. Increase `cpu_bytes_to_use`.

The bundled [alerting rules](../../docs/operations/observability/alerting.md) do not cover offloading yet.

## Cleanup

To remove the deployed components:

<!-- guide:cleanup.modelserver start -->
```bash
# only when HOST_TYPE=single-host:
kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${CONNECTOR}/${VARIANT}/${INFRA_PROVIDER}
```
<!-- llm-d-cicd:skip start -->
```bash
# only when HOST_TYPE=multi-host:
kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/tpu/v7/vllm/native/cpu/multi-host
```
<!-- llm-d-cicd:skip end -->
<!-- guide:cleanup.modelserver end -->

<!-- guide:cleanup.storage start -->
```bash
# only when VARIANT=fs and CONNECTOR=native or lmcache-connector and INFRA_PROVIDER=base or gke:
kubectl delete -n ${NAMESPACE} -f ${REPO_ROOT}/guides/${GUIDE_NAME}/manifests/pvc.yaml --ignore-not-found=true

# only when VARIANT=nvme and CONNECTOR=umbp and INFRA_PROVIDER=base:
kubectl delete -n ${NAMESPACE} -f ${REPO_ROOT}/guides/${GUIDE_NAME}/manifests/pvc-nvme.yaml --ignore-not-found=true
```
<!-- guide:cleanup.storage end -->

<!-- guide:cleanup.mooncake start -->
<!-- llm-d-cicd:skip start -->
```bash
# only when CONNECTOR=mooncake-store and VARIANT=fs:
kubectl delete -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/gpu/vllm/mooncake-store/fs/mooncake-client/ --ignore-not-found=true

# only when CONNECTOR=mooncake-store:
kubectl delete -k ${REPO_ROOT}/helpers/mooncake-master-store/base/ --ignore-not-found=true
```
<!-- llm-d-cicd:skip end -->
<!-- guide:cleanup.mooncake end -->

<!-- guide:cleanup.rest start -->
```bash
helm uninstall ${GUIDE_NAME} -n ${NAMESPACE}

kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/recipes/modelserver/components/monitoring --ignore-not-found=true

# only when ACCELERATOR_TYPE=xpu and MODEL_SERVER=vllm and CONNECTOR=lmcache-connector:
if [ "${ACCELERATOR_TYPE}" = xpu ] && [ "${MODEL_SERVER}" = vllm ] && [ "${CONNECTOR}" = lmcache-connector ]; then
  kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/xpu/vllm/lmcache-connector/monitoring --ignore-not-found=true
fi
```
<!-- llm-d-cicd:skip start -->
```bash
kubectl delete namespace ${NAMESPACE}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:cleanup.rest end -->
