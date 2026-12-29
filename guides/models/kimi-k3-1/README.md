# Kimi-K3.1-Pro on NVIDIA GB300 GPU (vLLM) and Google TPU 7x (SGLang)

`Kimi-K3.1-Pro` on NVIDIA GB300 GPUs via vLLM using 3P1D P/D disaggregation (`3× TP=8 × EP=8` Prefill + `1× DP=16 × EP=16` Decode), DSpark speculative decoding, NIXL + Mooncake RDMA KV cache sharing, and ZMQ precise prefix-cache routing, alongside TPU 7x via SGLang using 480K long-context multi-host parallelism (`TP=32 × EP=8`) with prefix-aware routing and HiCache host-DRAM KV offloading.

## Overview

This guide deploys [moonshotai/Kimi-K3.1-Pro](https://huggingface.co/moonshotai/Kimi-K3.1-Pro) (MXFP4 experts, 1.56 TB; 69 KDA + 24 sparse-MLA layers with a DSA indexer) behind the `llm-d` router:

- **3P1D P/D disaggregated GPU serving (vLLM on NVIDIA GB300)**: Kimi-K3.1-Pro runs as a 10-node (40× GB300 GPU)
  P/D disaggregated pool (`modelserver/gpu/vllm/`) connected over cross-node NVLink (`ComputeDomain` MNNVL/IMEX) and 8-NIC RoCEv2 RDMA:
  - **Prefill Pool (`3` replicas × `2` nodes = `6` nodes / `24`× GB300 GPUs, `TP=8 × EP=8`)**: Each prefill replica spans 2 nodes × 4 GPUs (`--nnodes 2 --tensor-parallel-size 8 --enable-expert-parallel --enable-ep-weight-filter --kv-cache-dtype nvfp4_ds_mla`), publishes ZMQ KV-cache events on `:5557` (`PYTHONHASHSEED=42`), and runs a co-located `vllm launch render` sidecar on `:8089` for EPP's `token-producer`.
  - **Decode Pool (`1` replica × `4` nodes = `4` nodes / `16`× GB300 GPUs, `DP=16 × EP=16`)**: Spans 4 nodes × 4 GPUs (`--data-parallel-size 16 --data-parallel-size-local 4 --enable-expert-parallel --enable-ep-weight-filter --kv-cache-dtype nvfp4_ds_mla --use-replayssm`) with MXFP8 attention/expert projections and `llm-d-router-disagg-sidecar` (`--kv-connector=nixlv2`) fronting ports `8000..8003` -> `8200..8203`.
  - **DSpark speculative decoding**: Both pools use the `Inferact/Kimi-K3.1-Pro-DSpark-preview` EAGLE3 drafter (`num_speculative_tokens=5`, `method=dspark`, `draft_sample_method=probabilistic`) and `fastsafetensors` weight loading.
  - **NIXL + Mooncake RDMA KV cache sharing**: `MultiConnector` combines `NixlConnector` (`kv_producer` -> `kv_consumer`) with `MooncakeStoreConnector` (`protocol=rdma`, `global_segment_size=160GB/worker`, plus optional 500 GB/node `mooncake-donor` DRAM donors) coordinated by `mooncake-master`.
- **Multi-host TPU serving (SGLang on Google TPU 7x)**: Kimi-K3.1-Pro runs as one TP=32 × EP=8 engine per
  `tpu7x` `2x2x4` slice (4 hosts × 4 chips), as a LeaderWorkerSet of 4 pods (`modelserver/tpu/sglang/`).
  SGLang HiCache over TPU Sync keeps evicted prefixes (sparse-MLA / DSA pages and KDA recurrent-state slots)
  in a host-DRAM pool twice the size of the HBM pool.
- **1P1D P/D disaggregated serving with decode context parallelism and a host-memory KV pool (vLLM on AMD Instinct MI355X)**: Kimi-K3.1-Pro runs as one
  `DisaggregatedSet` on 2 nodes (16× MI355X GPUs): one prefill engine and one decode engine, each `TP=8` with `DCP=8` on one 8-GPU node, so the MLA
  KV is stored once per node instead of once per GPU and a 1M-token context fits (`modelserver/amd/vllm/`). MoRI-IO moves the KV over RDMA (WRITE mode, as in the
  [P/D disaggregation guide](../../pd-disaggregation/README.md)) and a 1.5 TB host-memory KV pool on the prefill engine lets a session's prefix survive HBM eviction
  and be reloaded instead of recomputed. `CONNECTOR` selects the pool: `umbp` (default), the AMD MORI UMBP pool server in a privileged sidecar, or `native`, vLLM's
  `OffloadingConnector` as in the [tiered prefix cache guide](../../tiered-prefix-cache/README.md) (UMBP is not yet a path of that foundation guide).
- **Precise & prefix-aware routing**: On GPU, the `llm-d` router (`kimi-k3-1-gpu.values.yaml`) runs `disagg-profile-handler` (`always-disagg-pd-decider`), `token-producer` (`:8089`), and `precise-prefix-cache-producer` (`blockSizeTokens=2048`, `hashSeed="42"`, ZMQ `:5557`) to route prefill turns to cache-warm replicas (`prefix-cache-scorer`) and balance decode across the 16 DP ranks. On TPU (`kimi-k3-1.values.yaml`), `approx-prefix-cache-producer` + `prefix-cache-affinity-filter` + `token-load-scorer` route turns to warm `tpu7x` slices.
  On AMD (`kimi-k3-1-amd.values.yaml`), the same approximate prefix-cache chain runs behind `disagg-profile-handler`, with the index sized for the GPU and CPU KV tiers of the prefill engine.

## Default Configuration

<!-- tabs:start group=accelerator -->
<details open>
<summary><b>NVIDIA GB300 GPU (vLLM)</b></summary>

| Parameter | Value |
| --- | --- |
| Model | [moonshotai/Kimi-K3.1-Pro](https://huggingface.co/moonshotai/Kimi-K3.1-Pro) (MXFP4 experts, 1.56 TB; 69 KDA + 24 sparse-MLA layers with a DSA indexer) |
| Speculative drafter | [Inferact/Kimi-K3.1-Pro-DSpark-preview](https://huggingface.co/Inferact/Kimi-K3.1-Pro-DSpark-preview) (`num_speculative_tokens: 5`, `method: dspark`, `draft_sample_method: probabilistic`) |
| Topology (3P1D) | 10 nodes (40× NVIDIA GB300 GPUs): 3× 2-node Prefill LeaderWorkerSet groups (24 GPUs) + 1× 4-node Decode LeaderWorkerSet group (16 GPUs) |
| Accelerator | NVIDIA GB300 NVL72 (4 GPUs per node) with NVIDIA DRA `ComputeDomain` (`numNodes: 10`, MNNVL / IMEX) and 8-NIC RoCEv2 RDMA |
| Prefill parallelism | `TP=8 × EP=8` (`--nnodes 2 --tensor-parallel-size 8 --enable-expert-parallel --enable-ep-weight-filter --kv-cache-dtype nvfp4_ds_mla --max-num-seqs 32`) + co-located `vllm launch render` on `:8089` |
| Decode parallelism | `DP=16 × EP=16` (`--data-parallel-size 16 --data-parallel-size-local 4 --enable-expert-parallel --enable-ep-weight-filter --kv-cache-dtype nvfp4_ds_mla --use-replayssm` + MXFP8 projections) behind `llm-d-router-disagg-sidecar` (`--kv-connector=nixlv2`) |
| KV cache transfer & sharing | `MultiConnector`: `NixlConnector` (`kv_producer` -> `kv_consumer`, port `5600..5615`) + `MooncakeStoreConnector` (`protocol: rdma`, `mooncake-master` on `:8700`) |
| Routing | Disaggregated P/D (`always-disagg-pd-decider`) + ZMQ `precise-prefix-cache-producer` (`blockSizeTokens: 2048`, `hashSeed: "42"`, `:5557`) + `token-producer` (`:8089`) ([`kimi-k3-1-gpu.values.yaml`](router/kimi-k3-1-gpu.values.yaml)) |
| Model server | vLLM (`docker.io/vllm/vllm-openai:kimi-k31`, pinned by digest) |

</details>
<details>
<summary><b>Google TPU 7x (SGLang)</b></summary>

| Parameter | Value |
| --- | --- |
| Model | [moonshotai/Kimi-K3.1-Pro](https://huggingface.co/moonshotai/Kimi-K3.1-Pro) (MXFP4 experts, 1.56 TB; 69 KDA + 24 sparse-MLA layers with a DSA indexer) |
| Replicas | 2 LeaderWorkerSet groups (4 pods each) |
| Accelerator | Google TPU 7x (`tpu7x`) |
| Topology | `2x2x4` (4 hosts × 4 chips, 32 TensorCores) per replica; 32 chips for the default 2 replicas |
| Parallelism | TP=32 × EP=8 (SGLang's Kimi-K3.1 TPU recipe) |
| Context length | 491,520 tokens (480K). The batch-64 decode kernel's SMEM caps the context at about 496K tokens; the HBM KV pool holds 532,352 tokens |
| KV cache | fp8, `--page-size 128`, radix cache; HiCache host tier with `--hicache-ratio 2` (1,064,832 host tokens per rank) |
| Model weights | `ReadOnlyMany` Hyperdisk ML volume hydrated once from a GCS copy of the Hugging Face repo |
| Model server | SGLang on Torch TPU (`docker.io/lmsysorg/sglang:dev-kimi-k31-pro-tpu`, pinned by digest) |

> [!NOTE]
> On TPU 7x (`ACCELERATOR_TYPE=tpu`), serving is text only, and OpenAI tool calling does not work in this configuration yet.
> This SGLang TPU recipe runs with `--grammar-backend none`, so requests that carry an OpenAI `tools` array are
> rejected with HTTP 400, and coding-agent clients that send tools will fail. The `kimi_k3`
> reasoning parser works. The server keeps `--tool-call-parser=kimi_k3` so tool calling works
> without a manifest change once SGLang on TPU supports it; until then it has no effect.

</details>
<details>
<summary><b>AMD Instinct MI355X (vLLM)</b></summary>

| Parameter | Value |
| --- | --- |
| Model | [moonshotai/Kimi-K3.1-Pro](https://huggingface.co/moonshotai/Kimi-K3.1-Pro) (MXFP4 experts, 1.56 TB; 69 KDA + 24 sparse-MLA layers with a DSA indexer) |
| Topology (1P1D) | 2 nodes (16× AMD Instinct MI355X GPUs): one `DisaggregatedSet` (`pd-disagg-kimi-k3-1`) with a `prefill` role and a `decode` role of 1 replica each, every replica a `TP=8`, `DCP=8` engine on one 8-GPU node |
| Accelerator | AMD Instinct MI355X (8 GPUs per node) with RDMA NICs that MoRI-IO can reach between the nodes |
| Parallelism | `TP=8` and decode context parallelism `DCP=8` per engine (`--decode-context-parallel-size 8 --dcp-comm-backend a2a`, MXFP4 indexer cache, `--kv-cache-dtype fp8 --mamba-ssm-cache-dtype float32`, fused KDA prefill, AITER sparse-MLA and DSA kernels, `--max-num-batched-tokens 16384`) |
| Context length | 1,048,576 tokens (`MAX_MODEL_LEN`). KV is sized by `GPU_MEMORY_UTILIZATION`: 0.85 on prefill (41 GiB per GPU, 18.6M tokens) and 0.97 on decode (70 GiB per GPU, 30.9M tokens). Needs amdgpu >= 7.2.3 (see [Prerequisites](#prerequisites)) |
| KV cache transfer | MoRI-IO over RDMA in WRITE mode (`MoRIIOConnector`, `kv_producer` -> `kv_consumer`) behind `llm-d-router-disagg-sidecar` (`--moriio-write-mode --moriio-tp-size=8`, serial dispatch) |
| Host-memory KV pool | 1.5 TB on the prefill engine (about 83M tokens at DCP=8), `MultiConnector` with MoRI-IO. `CONNECTOR=umbp` (default): the AMD MORI UMBP standalone server in a privileged `umbp-pool` sidecar (1520Gi) next to the engine (300Gi requested, 1700Gi limit); the pool survives engine restarts and exports its own metrics on `:9092`. `CONNECTOR=native`: vLLM `OffloadingConnector` inside the engine (`KV_OFFLOAD_CPU_BYTES`, pinned, 2000Gi prefill pod), no extra privileges |
| Routing | Disaggregated P/D (`always-disagg-pd-decider`) + `approx-prefix-cache-producer` (`blockSizeTokens: 9216`, `lruCapacityPerServer: 11314`) with `prefix-cache-affinity-filter` and `token-load-scorer` for prefill and `active-request-scorer` for decode ([`kimi-k3-1-amd.values.yaml`](router/kimi-k3-1-amd.values.yaml)) |
| Model server | AMD pre-release vLLM build for Kimi-K3.1 (`docker.io/vllm/vllm-openai-rocm`, tag `kimi-k31-278c367`, pinned by digest; vLLM commit `278c367a1d20`, based on vLLM main of 2026-10-29, ROCm 10.0) |

</details>
<!-- tabs:end -->

## Supported Accelerators and Model Servers

This guide includes configurations for the following accelerator and model server combinations:

<!-- guide:support start -->
| Accelerator | `ACCELERATOR_TYPE` | Served model | vLLM | SGLang | Notes |
| --- | --- | --- | --- | --- | --- |
| NVIDIA GB300 NVL72 | `gpu` | `moonshotai/Kimi-K3.1-Pro` | 🟡 community | — | vLLM (`vllm/vllm-openai:kimi-k31`) · 3P1D P/D disaggregated LeaderWorkerSets on 10 nodes / 40× GB300 GPUs: 3× 2-node Prefill (`TP=8 × EP=8`) + 1× 4-node Decode (`DP=16 × EP=16`, MXFP8 projections, ReplaySSM) · MXFP4 experts, `nvfp4_ds_mla` KV cache, `Inferact/Kimi-K3.1-Pro-DSpark-preview` speculative decoding (`num_speculative_tokens=5`, `dspark`), fastsafetensors · NIXL + MooncakeStore RDMA KV cache sharing (`MultiConnector`) and ZMQ precise prefix-cache routing (`blockSizeTokens=2048`) |
| Google TPU v7x | `tpu` | `moonshotai/Kimi-K3.1-Pro` | — | 🟡 community | GKE only · SGLang on Torch TPU · 2 replicas, each a LeaderWorkerSet of 4 pods on one `tpu7x` `2x2x4` slice (16 chips): TP=32 × EP=8, MXFP4 experts, sparse-MLA (DSA) attention, fp8 KV cache, 480K context, host-DRAM HiCache over TPU Sync (2× the HBM pool) · text only (`--grammar-backend=none` in this SGLang recipe; OpenAI `tools` requests are not yet enabled) · weights on a ReadOnlyMany Hyperdisk ML volume hydrated from GCS |
| AMD Instinct MI355X | `amd` | `moonshotai/Kimi-K3.1-Pro` | 🟡 community | — | AMD pre-release vLLM build for Kimi-K3.1 (`kimi-k31-278c367`, vLLM main of 2026-10-29 + AMD kernels) · 2 nodes / 16 GPUs: 1P (TP=8, DCP=8) + 1D (TP=8, DCP=8), one `DisaggregatedSet` · MoRI-IO KV transfer (WRITE mode, serial dispatch) over RDMA · fp8 KV with an MXFP4 indexer cache, fp32 KDA state, 1M context (18.6M tokens on prefill, 30.9M on decode) · needs amdgpu >= 7.2.3 · 1.5 TB host-memory KV pool on prefill: `CONNECTOR=umbp` (AMD MORI UMBP standalone server sidecar, default) or `native` (vLLM `OffloadingConnector`) · `INFRA_PROVIDER`: `base`, `amd-ci` |

✅ validated: covered by a nightly E2E workflow · 🟡 community: maintained by the hardware vendor or community, not covered by nightly E2E · ❌ not supported: tracked in the linked issue · — no configuration.
<!-- guide:support end -->

## Prerequisites

- Have the [proper client tools installed on your local system](../../../helpers/client-setup/README.md) to use this guide.

- **For NVIDIA GB300 GPU (`ACCELERATOR_TYPE=gpu`, `MODEL_SERVER=vllm`)**:
  - A Kubernetes cluster with 10× 4-GPU NVIDIA GB300 NVL72 nodes (40 GPUs total: 6 nodes for the 3× 2-node `TP=8 × EP=8` Prefill pool and 4 nodes for the 1× 4-node `DP=16 × EP=16` Decode pool).
  - On GKE A4X-MAX (`modelserver/gpu/vllm/gke/`), enable the [NVIDIA DRA driver](https://github.com/NVIDIA/k8s-dra-driver-gpu) (`ComputeDomain` CRD `computedomains.resource.nvidia.com` for Multi-Node NVLink MNNVL / IMEX) and DRANET GPUDirect RDMA so `kimi-k3-1-compute-domain` and the 8-NIC `mrdma.google.com` `ResourceClaimTemplate` (`kimi-k3-1-gpu-vllm-rdma-nic`) resolve.

- **For Google TPU 7x (`ACCELERATOR_TYPE=tpu`, `MODEL_SERVER=sglang`)**:
  - A GKE cluster with two TPU 7x (`tpu7x`) `2x2x4` node pools (4 nodes of 4 chips each), with
    [Workload Identity Federation for GKE](https://cloud.google.com/kubernetes-engine/docs/how-to/workload-identity)
    enabled. Each node needs about 800 GiB of allocatable host memory (weight loading peaks at about
    660 GiB per pod, plus the HiCache host pools).

- **For AMD Instinct MI355X (`ACCELERATOR_TYPE=amd`, `MODEL_SERVER=vllm`)**:
  - A Kubernetes cluster with 2× 8-GPU AMD Instinct MI355X nodes (16 GPUs: 1 prefill + 1 decode engine, `TP=8` and `DCP=8` each) and RDMA NICs that MoRI-IO can use between the nodes; the LWS controller must have the `DisaggregatedSet` API enabled (`--set enableDisaggregatedSet=true`, installed below).
  - Allocatable host memory for the pods: 2000Gi on the prefill node (`CONNECTOR=native`: the engine plus the 1.5 TB pinned pool in one container; `CONNECTOR=umbp`: the engine's 300Gi request plus the 1520Gi pool sidecar) and 1700Gi on the decode node (the checkpoint prefetch into the page cache).
  - `CONNECTOR=umbp` (the default) runs the pool server in a privileged sidecar: it needs the engine's GPUs, which the device plugin cannot allocate to a second container, and it reclaims page cache node-wide before building the pool (see [Observability & Troubleshooting](#observability--troubleshooting)). On a cluster that forbids privileged pods set `CONNECTOR=native`.
  - amdgpu driver >= 7.2.3 (31.70.1) on both nodes. Older drivers (6.14.14) count the VRAM that MoRI-IO registers with the NIC twice, so the high `GPU_MEMORY_UTILIZATION` values below make the engines die under load; on those drivers set `KV_CACHE_MEMORY_BYTES` (explicit bytes per GPU; 24e9 on prefill and 38e9 on decode held) instead.
  - The image `kimi-k31-278c367` is an AMD pre-release build (it carries the DCP=8 DSA/KDA kernels and the MoRI-IO DCP support that the vLLM ROCm nightlies do not have yet). Its tag can move: the overlays pin it by digest. When a nightly or release has these kernels, set the digest in `modelserver/amd/vllm/common/kustomization.yaml` to that image.
  - `CONNECTOR=native` on this image runs vLLM's offloading scheduler as the pre-release build ships it, which predates four upstream fixes (vLLM PRs [#58618](https://github.com/vllm-project/vllm/pull/58618), [#67152](https://github.com/vllm-project/vllm/pull/67152), [#58619](https://github.com/vllm-project/vllm/pull/58619) and [#69048](https://github.com/vllm-project/vllm/pull/69048)) that let the native pool resume a hybrid model's prompt at its latest 1152-token checkpoint under DCP.
  - Without those fixes the native pool matches only whole GPU blocks (9216 tokens at DCP=8) and recomputes the previous turn's addition on every pool load; the UMBP path is unaffected. For the native path's full benefit use an image whose vLLM carries those PRs.
  - `INFRA_PROVIDER=amd-ci` only: a ReadWriteMany PVC `kimi-k3-model-pvc` in the target namespace that holds the checkpoint in Hugging Face cache layout (`hub/models--moonshotai--Kimi-K3.1-Pro/snapshots/80aff651e9b2d2f5b9f70f92a0a7a77054418e16`); the engines run with `HF_HUB_OFFLINE=1`. With `INFRA_PROVIDER=base` each engine downloads the 1.56 TB checkpoint from the Hub into its container filesystem; to mount a pre-populated volume instead, add the recipe `model-cache` component as `amd-ci/` does.

- The [LeaderWorkerSet (LWS) controller](../../../docs/infrastructure/model-server-orchestration.md).

- A Google Cloud Storage bucket in the cluster's region, exported as `MODEL_BUCKET`, and a
  Hyperdisk ML quota of at least 2 TB in the cluster's zone (or a pre-populated `/models` volume).

- Create a [HuggingFace token](../../../helpers/hf-token.md) and export it as `HF_TOKEN` in your shell.

- (Optional) Install the [monitoring stack](../../../docs/operations/observability/setup.md) if you plan to enable Prometheus monitoring.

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

**Set the guide-specific environment variables** (defaults to `ACCELERATOR_TYPE=gpu` and `MODEL_SERVER=vllm`; set `ACCELERATOR_TYPE=tpu` and `MODEL_SERVER=sglang` for the TPU 7x recipe; on AMD, `CONNECTOR` picks the host-memory pool implementation, `umbp` by default or `native`):

<!-- guide:env.static start -->
```bash
export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))
export GUIDE_NAME=kimi-k3-1
export NAMESPACE=llm-d-kimi-k3-1
export MONITORING=false # options: false, true
export MONITORING_VALUES=
export ACCELERATOR_TYPE=gpu # options: gpu, tpu, amd
export MODEL_SERVER=vllm # options: vllm, sglang
export INFRA_PROVIDER=base # options: base, amd-ci
export CONNECTOR=umbp # options: umbp, native; amd only: umbp = AMD MORI UMBP pool server sidecar (privileged), native = vLLM OffloadingConnector
export MODEL=moonshotai/Kimi-K3.1-Pro # the served model name
export MODEL_BUCKET=my-model-bucket # GCS bucket that holds the moonshotai/Kimi-K3.1-Pro copy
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

**Install the LeaderWorkerSet controller** (skip if your cluster already runs LWS):

<!-- guide:prerequisites.lws start -->
<!-- variants:start -->
<details open data-when="ACCELERATOR_TYPE=gpu,tpu">
<summary><b>NVIDIA GB300 NVL72 / Google TPU v7x</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
# helm upgrade never updates CRDs, so apply the chart's CRDs first (see LWS
# "Upgrade by Helm"); this upgrades them on clusters that run an older LWS.
helm pull oci://registry.k8s.io/lws/charts/lws --version=${LWS_VERSION} --untar
kubectl apply --server-side --force-conflicts -f lws/crds
helm upgrade --install lws oci://registry.k8s.io/lws/charts/lws \
  --version=${LWS_VERSION} \
  --namespace lws-system --create-namespace \
  --wait --timeout 300s
```
<!-- llm-d-cicd:skip end -->

</details>
<details data-when="ACCELERATOR_TYPE=amd">
<summary><b>AMD Instinct MI355X</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
helm pull oci://registry.k8s.io/lws/charts/lws --version=${LWS_VERSION} --untar
kubectl apply --server-side --force-conflicts -f lws/crds
helm upgrade --install lws oci://registry.k8s.io/lws/charts/lws \
  --version=${LWS_VERSION} \
  --namespace lws-system --create-namespace \
  --set enableDisaggregatedSet=true \
  --wait --timeout 300s
```
<!-- llm-d-cicd:skip end -->

</details>
<!-- variants:end -->
<!-- guide:prerequisites.lws end -->

**Create a target namespace for the installation:**

<!-- guide:prerequisites.namespace start -->
```bash
kubectl create namespace ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -
```
<!-- guide:prerequisites.namespace end -->

**Create the `llm-d-hf-token` secret** in your target namespace with the key [`HF_TOKEN`](../../../helpers/hf-token.md) matching a valid HuggingFace token to pull models:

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

### Stage the weights

At 1.56 TB the checkpoint is far larger than a node's boot disk, and reading it over a network
filesystem dominates start-up. Copy it once into `MODEL_BUCKET` (in the cluster's region):

<!-- guide:prerequisites.model_bucket start -->
<!-- variants:start -->
<details open data-when="ACCELERATOR_TYPE=gpu,tpu">
<summary><b>NVIDIA GB300 NVL72 / Google TPU v7x</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
# One-time copy of the 1.56 TB checkpoint and DSpark speculative drafter into a bucket in
# the cluster's region. The download needs about 1.6 TB of free local disk; run it on a GCE
# VM in the same region with a large enough disk if your workstation does not have it.
hf download moonshotai/Kimi-K3.1-Pro --local-dir ./Kimi-K3.1-Pro
HF_HOME=./hf-cache hf download Inferact/Kimi-K3.1-Pro-DSpark-preview
gcloud storage cp -r ./Kimi-K3.1-Pro ./hf-cache gs://${MODEL_BUCKET}/moonshotai/
```
<!-- llm-d-cicd:skip end -->

</details>
<!-- variants:end -->
<!-- guide:prerequisites.model_bucket end -->

Then create the model volume: a `ReadOnlyMany`
[Hyperdisk ML](https://cloud.google.com/kubernetes-engine/docs/how-to/persistent-volumes/hyperdisk-ml)
PVC that the [GKE Volume Populator](https://cloud.google.com/kubernetes-engine/docs/how-to/persistent-volumes/volume-populator)
hydrates from the bucket once. Every model-server pod mounts it read-only at `/models`. Give the
populator's transfer job read access to the bucket:

<!-- guide:prerequisites.model_storage_access start -->
<!-- variants:start -->
<details open data-when="ACCELERATOR_TYPE=gpu,tpu">
<summary><b>NVIDIA GB300 NVL72 / Google TPU v7x</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
# The GKE Volume Populator's transfer job reads the bucket as this Kubernetes ServiceAccount.
kubectl create serviceaccount kimi-k3-1-model-populator -n ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -
export PROJECT_ID=$(gcloud config get-value project)
export PROJECT_NUMBER=$(gcloud projects describe ${PROJECT_ID} --format='value(projectNumber)')
gcloud storage buckets add-iam-policy-binding gs://${MODEL_BUCKET} \
  --member="principal://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${PROJECT_ID}.svc.id.goog/subject/ns/${NAMESPACE}/sa/kimi-k3-1-model-populator" \
  --role=roles/storage.objectViewer
```
<!-- llm-d-cicd:skip end -->

</details>
<!-- variants:end -->
<!-- guide:prerequisites.model_storage_access end -->

**Create the StorageClass, data source and PVC.** The PVC hydrates when the first pod that mounts it is scheduled:

<!-- guide:prerequisites.model_storage start -->
<!-- variants:start -->
<details open data-when="ACCELERATOR_TYPE=gpu,tpu">
<summary><b>NVIDIA GB300 NVL72 / Google TPU v7x</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
# A ReadOnlyMany Hyperdisk ML volume that every model-server pod mounts at /models,
# hydrated once from gs://${MODEL_BUCKET}/moonshotai by the GKE Volume Populator.
kubectl apply -n ${NAMESPACE} -f - <<EOF
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: kimi-k3-1-hyperdisk-ml
provisioner: pd.csi.storage.gke.io
parameters:
  type: hyperdisk-ml
  provisioned-throughput-on-create: "6400Mi"
allowVolumeExpansion: false
volumeBindingMode: WaitForFirstConsumer
---
apiVersion: datalayer.gke.io/v1
kind: GCPDataSource
metadata:
  name: kimi-k3-1-models
spec:
  cloudStorage:
    serviceAccountName: kimi-k3-1-model-populator
    uri: gs://${MODEL_BUCKET}/moonshotai/
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: kimi-k3-1-models
spec:
  accessModes: [ReadOnlyMany]
  storageClassName: kimi-k3-1-hyperdisk-ml
  resources:
    requests:
      storage: 2000Gi
  dataSourceRef:
    apiGroup: datalayer.gke.io
    kind: GCPDataSource
    name: kimi-k3-1-models
EOF
```
<!-- llm-d-cicd:skip end -->

</details>
<!-- variants:end -->
<!-- guide:prerequisites.model_storage end -->

## Installation Instructions

### 1. Deploy the llm-d Router

**Prepare the paths to the `helm` values files** for the `llm-d` router:

<!-- guide:deploy.router_values start -->
<!-- variants:start -->
<details open data-when="ACCELERATOR_TYPE=gpu;MODEL_SERVER=vllm">
<summary><b>NVIDIA GB300 NVL72 · vLLM</b></summary>

```bash
export ROUTER_BASE_VALUES="${REPO_ROOT}/guides/recipes/router/base.values.yaml"
export ROUTER_VALUES="${REPO_ROOT}/guides/models/${GUIDE_NAME}/router/${GUIDE_NAME}-gpu.values.yaml"
```

</details>
<details data-when="ACCELERATOR_TYPE=tpu;MODEL_SERVER=sglang">
<summary><b>Google TPU v7x · SGLang</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
export ROUTER_BASE_VALUES="${REPO_ROOT}/guides/recipes/router/base.values.yaml"
export ROUTER_VALUES="${REPO_ROOT}/guides/models/${GUIDE_NAME}/router/${GUIDE_NAME}.values.yaml"
```
<!-- llm-d-cicd:skip end -->

</details>
<details data-when="ACCELERATOR_TYPE=amd;MODEL_SERVER=vllm">
<summary><b>AMD Instinct MI355X · vLLM</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
export ROUTER_BASE_VALUES="${REPO_ROOT}/guides/recipes/router/base.values.yaml"
export ROUTER_VALUES="${REPO_ROOT}/guides/models/${GUIDE_NAME}/router/${GUIDE_NAME}-amd.values.yaml"
```
<!-- llm-d-cicd:skip end -->

</details>
<!-- variants:end -->
<!-- guide:deploy.router_values end -->

**(Optional) Enable Prometheus monitoring on the `llm-d` router** by defining the `helm` values file (requires installing the monitoring stack mentioned in [Prerequisites](#prerequisites)):

<!-- guide:deploy.monitoring_values start -->
```bash
# only when MONITORING=true:
export MONITORING_VALUES="-f ${REPO_ROOT}/guides/recipes/router/features/monitoring.values.yaml"
```
<!-- guide:deploy.monitoring_values end -->

> [!NOTE]
> On GPU (`kimi-k3-1-gpu.values.yaml`), the router configures `disagg-profile-handler` (`always-disagg-pd-decider`),
> `token-producer` (targeting prefill leaders' `vllm launch render` sidecar on `:8089`), and `precise-prefix-cache-producer`
> (`blockSizeTokens: 2048`, `hashSeed: "42"`, ZMQ `kvEventsConfig` on `:5557`) with `prefix-cache-scorer`,
> `active-request-scorer`, and `token-load-scorer` on the `prefill` profile and
> `active-request-scorer`, `queue-scorer`, and `kv-cache-utilization-scorer` across ports `8000..8003` on the `decode` profile.
> On TPU (`kimi-k3-1.values.yaml`), `blockSizeTokens: 128` matches SGLang's `--page-size`, `maxPrefixTokensToMatch: 491520`
> matches `--context-length`, `lruCapacityPerServer: 12478` covers the HBM + HiCache host pools of one TP rank, and
> `peakPrefillThroughput: 4209` was calibrated on `tpu7x` `2x2x4`.

**Deploy the router** in [Standalone Mode](../../../docs/architecture/router/proxy.md), with an Envoy sidecar in front of the router. Keep the release name `${GUIDE_NAME}`: the verification steps look up the `${GUIDE_NAME}-epp` Service by that name. To front the router with a Kubernetes Gateway instead, see Gateway Mode in the [Optimized Baseline](../../optimized-baseline/README.md#1-deploy-the-llm-d-router).

<!-- guide:deploy.standalone start -->
```bash
helm install ${GUIDE_NAME} \
  ${ROUTER_STANDALONE_CHART} \
  -f ${ROUTER_BASE_VALUES} \
  ${MONITORING_VALUES} \
  -f ${ROUTER_VALUES} \
  -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
```
<!-- guide:deploy.standalone end -->

### 2. Deploy the Model Server

**Apply the Kustomize overlay** (`ACCELERATOR_TYPE=gpu` and `MODEL_SERVER=vllm` deploys the 3P1D P/D disaggregated `prefill` + `decode` LeaderWorkerSets and `mooncake-master`; `ACCELERATOR_TYPE=tpu` and `MODEL_SERVER=sglang` deploys the 4-host `tpu7x` `2x2x4` LeaderWorkerSet; `ACCELERATOR_TYPE=amd` deploys the 1P1D `DisaggregatedSet` with the host-memory pool that `CONNECTOR` selects):

<!-- guide:deploy.modelserver start -->
<!-- variants:start -->
<details open data-when="ACCELERATOR_TYPE=gpu,tpu">
<summary><b>NVIDIA GB300 NVL72 / Google TPU v7x</b></summary>

```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/models/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/
```

</details>
<details data-when="ACCELERATOR_TYPE=amd">
<summary><b>AMD Instinct MI355X</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/models/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${CONNECTOR}/${INFRA_PROVIDER}/
```
<!-- llm-d-cicd:skip end -->

</details>
<!-- variants:end -->
<!-- guide:deploy.modelserver end -->

#### 3P1D Disaggregated GPU Architecture and GKE Overlay (`ACCELERATOR_TYPE=gpu`)

Under [`modelserver/gpu/vllm/`](modelserver/gpu/vllm/), the 3P1D Disaggregated + Mooncake RDMA + Precise Prefix Cache Routing recipe deploys:

| Component | Replicas × Size | Parallelism & Role | Key vLLM Flags & Sidecars |
| --- | --- | --- | --- |
| [`prefill-lws.yaml`](modelserver/gpu/vllm/base/prefill-lws.yaml) | `3` × `2` nodes (`24`× GB300 GPUs) | `TP=8 × EP=8` (`kv_both`) | `--nnodes 2 --tensor-parallel-size 8 --enable-expert-parallel --enable-ep-weight-filter --enable-cumem-allocator --enable-prefix-caching --load-format fastsafetensors --gpu-memory-utilization 0.95 --kv-cache-dtype nvfp4_ds_mla --language-model-only --max-num-seqs 32 --speculative-config '{"model":"Inferact/Kimi-K3.1-Pro-DSpark-preview","num_speculative_tokens":5,"method":"dspark","draft_sample_method":"probabilistic"}'` + `MultiConnector` (`NixlConnector` + `MooncakeStoreConnector`), ZMQ KV events (`:5557`), and co-located `vllm launch render` (`:8089`) |
| [`decode-lws.yaml`](modelserver/gpu/vllm/base/decode-lws.yaml) | `1` × `4` nodes (`16`× GB300 GPUs) | `DP=16 × EP=16` (`kv_consumer`) | `--data-parallel-size 16 --data-parallel-size-local 4 --data-parallel-multi-port-external-lb --data-parallel-supervisor-port 8208 --enable-expert-parallel --enable-ep-weight-filter --enable-cumem-allocator --load-format fastsafetensors --gpu-memory-utilization 0.95 --kv-cache-dtype nvfp4_ds_mla --max-num-seqs 32 --max-num-batched-tokens 512 --max-cudagraph-capture-size 512 --no-enable-prefix-caching --use-replayssm` + MXFP8 quantization config, `MultiConnector`, and `llm-d-router-disagg-sidecar` (`--kv-connector=nixlv2`, ports `8000..8003` -> `8200..8203`) |
| [`mooncake.yaml`](modelserver/gpu/vllm/base/mooncake.yaml) | `1` Deployment | Mooncake RDMA coordinator | `mooncake_master --port=8700 --enable_http_metadata_server=true --http_metadata_server_port=8080 --rpc_thread_num=32` + `mooncake-store-config` ConfigMap (`protocol: "rdma"`, `device_name: ""` for RDMA topology auto-discovery) |
| [`modelserver/gpu/vllm/gke/`](modelserver/gpu/vllm/gke/) | Overlay | GKE A4X-MAX DRA + DRANET + Donors | Adds NVIDIA DRA `ComputeDomain` (`compute-domain.yaml`, `numNodes: 10`), 8-NIC `mrdma.google.com` `ResourceClaimTemplate` (`rdma-nic.yaml`), and optional `mooncake-donor` DaemonSet (`--global_segment_size=500GB`) |

On GKE A4X-MAX clusters with NVIDIA DRA (`ComputeDomain`) and DRANET RDMA NIC claims (`mrdma.google.com`), apply the `gke/` overlay instead:

```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/models/${GUIDE_NAME}/modelserver/gpu/vllm/gke/
```

Wait for the model server to become ready:

```bash
kubectl wait --for=condition=Available leaderworkerset/kimi-k3-1-${ACCELERATOR_TYPE}-${MODEL_SERVER}-decode -n ${NAMESPACE} --timeout=7200s
```

#### 1P1D with DCP=8 and a Host-Memory KV Pool on AMD MI355X (`ACCELERATOR_TYPE=amd`)

[`modelserver/amd/vllm/`](modelserver/amd/vllm/) deploys one `DisaggregatedSet` (`pd-disagg-kimi-k3-1`) with a `prefill` role and a `decode` role of 1 replica each, every replica a `TP=8`, `DCP=8` vLLM engine on one 8-GPU node. The overlay is `<CONNECTOR>/<INFRA_PROVIDER>/`:

| Directory | Holds |
| --- | --- |
| [`common/`](modelserver/amd/vllm/common/) | The engines (`patch-prefill.yaml`, `patch-decode.yaml`: DCP=8 flags and environment, utilization-based KV sizing, the `OFFLOADING_MODE` cases for both pools), the routing sidecar in MoRI-IO WRITE mode with serial dispatch (`patch-sidecar.yaml`), and the image digests; on its own, no host-memory pool |
| [`components/offloading-umbp/`](modelserver/amd/vllm/components/offloading-umbp/) | `CONNECTOR=umbp`: adds the privileged `umbp-pool` sidecar (`umbp_standalone_server` with a 1.5 TB DRAM pool on transparent 2 MiB pages, metrics on `:9092`) and switches the prefill engine to `MultiConnector` (`UMBPStoreConnector` in standalone mode + MoRI-IO). The sidecar builds the pool after the engine has loaded its weights and reclaims page cache first (see [Observability & Troubleshooting](#observability--troubleshooting)) |
| [`components/offloading-cpu/`](modelserver/amd/vllm/components/offloading-cpu/) | `CONNECTOR=native`: switches the prefill engine to `MultiConnector` (`OffloadingConnector` + MoRI-IO) with a 1.5 TB pinned host-memory pool and raises the prefill pod to 2000Gi |
| [`components/amd-ci/`](modelserver/amd/vllm/components/amd-ci/) | The llm-d AMD CI cluster: 8 `amd.com/vnic` NICs per pod via `amd-host-device-nad`, the MoRI fabric settings, and the weights from the `kimi-k3-model-pvc` PVC |
| [`umbp/base/`](modelserver/amd/vllm/umbp/base/), [`umbp/amd-ci/`](modelserver/amd/vllm/umbp/amd-ci/), [`native/base/`](modelserver/amd/vllm/native/base/), [`native/amd-ci/`](modelserver/amd/vllm/native/amd-ci/) | The `<CONNECTOR>/<INFRA_PROVIDER>` leaves: `common/` plus the connector's component; the `amd-ci/` leaves add the model-cache and cluster components |

The controller runs each role as a LeaderWorkerSet whose name carries the revision, so wait on both by label:

```bash
kubectl wait --for=condition=Available leaderworkerset -l disaggregatedset.x-k8s.io/name=pd-disagg-kimi-k3-1 -n ${NAMESPACE} --timeout=7200s
```

**Sizing and layouts.** With `DCP=8` the KV of a session is stored once per node instead of once per GPU: prefill holds 18.6M tokens (17 contexts of 1M tokens) and decode 30.9M tokens, against 1.9M tokens per engine at `TP=8`. The layout and settings below are what the default deploys; each is a few field changes:

- **Decode engines.** `replicas` under `spec.roles[].spec` of the `DisaggregatedSet` (`patch-decode.yaml` in `common/`). One decode engine is not the limit up to the prefill compute wall; add replicas for more decode batch.
- **KV per GPU.** `GPU_MEMORY_UTILIZATION` on each role (0.85 prefill, 0.97 decode), or `KV_CACHE_MEMORY_BYTES` for an explicit byte count that takes precedence. Prefill must stay lower than decode because a 1M-token prefill needs about 24 GiB of working memory above its idle footprint, which the engine's startup profile does not see; decode needs none. Raising prefill above about 0.87 risks the engine failing under 1M-token load.
- **Pool.** `CONNECTOR` picks the implementation (table below); both hold 1.5 TB. To drop the pool, set `OFFLOADING_MODE=off` on the prefill container, or build the leaf from `common/` without an offloading component; the prefill pod then needs no more memory than the decode pod. Keep the pool below about two thirds of the node's host memory.
- **Pool size.** With `umbp`, change `UMBP_DRAM_CAPACITY` and the sidecar's memory in `components/offloading-umbp/`; with `native`, `KV_OFFLOAD_CPU_BYTES` and the pod memory in `components/offloading-cpu/`. Registering the pool with the GPUs costs HBM: about 2 MiB per GiB of pool on every GPU with `native` (1.2 GiB at 1.5 TB); with `umbp` the prefill ends up with about 0.5% fewer KV tokens than with `native`.
- **`TP=8` without DCP** (the previous default of this guide: 1P3D, 2 TB pool, 262,144 tokens, vLLM ROCm nightly): remove the three DCP flags and the DCP environment from both patches, set `MAX_MODEL_LEN=262144`, `KV_CACHE_MEMORY_BYTES=38e9`, `VLLM_USE_BREAKABLE_CUDAGRAPH=1`, a nightly image digest in `common/kustomization.yaml`, decode `replicas: 3` and the pool to 2e12 with 2300Gi. DCP shrinks decode KV pressure, which is why that layout needed three decode engines.
- `lruCapacityPerServer` in the router values sizes the prefix index per prefill engine (GPU blocks plus about 6.2 pool blocks per GB of pool, both in 9,216-token blocks; the same for either `CONNECTOR`). It only changes routing with more than one prefill engine.

**Choosing the pool implementation (`CONNECTOR`).** Both pools hold the same 1.5 TB and serve the same prefixes; they differ in how the pool is run:

| | `umbp` (default) | `native` |
| --- | --- | --- |
| Where the pool lives | `umbp_standalone_server` in the `umbp-pool` sidecar; the engine attaches over a Unix socket and shares its KV buffers through HIP IPC | pinned host memory inside the 8 engine workers |
| Privileges | privileged sidecar: sees all GPUs of the node, reclaims page cache node-wide | none beyond the engine's |
| Startup | pool built after the weights load, page cache reclaimed first; about the same time to ready as `native` with a warm checkpoint | pool pinned after the weights load; no reclaim needed |
| Engine restart | the pool and its contents survive and the new engine reattaches; a sidecar restart needs an engine restart | the pool is rebuilt empty |
| Pool failure | the engine keeps serving and recomputes (`kv_load_failure_policy: recompute`) | in-process |
| Metrics | connector counters on `:8000` plus the server's on `:9092` | connector counters on `:8000` |
| Pool hits in `vllm:prompt_tokens_cached_by_source_total` | `source="external_unspecified"` | `source="host"` |

**(Optional) Deploy the monitoring resources for model servers** (requires installing the monitoring stack mentioned in [Prerequisites](#prerequisites)):

<!-- guide:deploy.monitoring start -->
```bash
# only when MONITORING=true:
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/recipes/modelserver/components/monitoring
```
<!-- guide:deploy.monitoring end -->

## Verification

### 1. Get the IP of the Proxy

<!-- guide:verify.endpoint.standalone start -->
```bash
export IP=$(kubectl get service ${GUIDE_NAME}-epp -n ${NAMESPACE} -o jsonpath='{.spec.clusterIP}')
```
<!-- guide:verify.endpoint.standalone end -->

### 2. Send Test Requests

**Send a completion request from a temporary pod inside the cluster:**

<!-- guide:verify.tests.request start -->
```bash
kubectl run curl-test --rm -i --restart=Never \
  --image=${CURL_TEST_IMAGE} \
  --namespace="${NAMESPACE}" \
  --env="IP=${IP}" \
  --env="MODEL=${MODEL}" \
  -- /bin/sh -c 'curl -sS -X POST "http://${IP}/v1/completions" -H "Content-Type: application/json" -d "{\"model\": \"${MODEL}\", \"prompt\": \"Explain how a simple agent loop works in 3 sentences.\"}"'
```
<!-- guide:verify.tests.request end -->

**Check that the router reaches a model server that serves `MODEL`:** the response must name the model and carry generated tokens:

<!-- guide:verify.tests.served_model start -->
```bash
# The router must reach a model server that serves MODEL and returns tokens
kubectl run serve-check --rm -i --restart=Never \
  --image=${CURL_TEST_IMAGE} \
  --namespace="${NAMESPACE}" \
  --env="IP=${IP}" \
  --env="MODEL=${MODEL}" \
  -- /bin/sh -c 'R=$(curl -sS -X POST "http://${IP}/v1/completions" -H "Content-Type: application/json" -d "{\"model\": \"${MODEL}\", \"prompt\": \"Say hello.\", \"max_tokens\": 16}")
    echo "${R}" | grep -q "\"model\":\"${MODEL}\"" && echo "${R}" | grep -q "\"choices\"" \
      && echo "OK: ${MODEL} served through the router" \
      || { echo "FAIL: ${R}"; exit 1; }'
```
<!-- guide:verify.tests.served_model end -->

**Check that requests flow through prefill and decode** (`ACCELERATOR_TYPE=amd`):

<!-- guide:verify.tests.pd_requests start -->
<!-- variants:start -->
<details data-when="ACCELERATOR_TYPE=amd">
<summary><b>AMD Instinct MI355X</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
# The same ~1.7K-token prompt 3 times: each request is prefilled on the
# prefill pod, which writes its KV cache into the decode pod over MoRI-IO;
# the repeats hit the prefix cache
kubectl run pd-test --rm -i --restart=Never \
  --image=${CURL_TEST_IMAGE} \
  --namespace="${NAMESPACE}" \
  --env="IP=${IP}" \
  --env="MODEL=${MODEL}" \
  -- /bin/sh -c 'P=$(for i in $(seq 1 100); do printf "The prefill pod computes the KV cache and writes it to the decode pod for generation. "; done)
    for i in 1 2 3; do
      curl -sS -o /dev/null -w "request ${i}: HTTP %{http_code}\n" -X POST "http://${IP}/v1/completions" \
        -H "Content-Type: application/json" \
        -d "{\"model\": \"${MODEL}\", \"prompt\": \"${P} Question: what is llm-d?\", \"max_tokens\": 16}"
    done'
```
<!-- llm-d-cicd:skip end -->

</details>
<!-- variants:end -->
<!-- guide:verify.tests.pd_requests end -->

### 3. Verify the Host-Memory Pool

**Read the pool counters of the prefill engine** (`ACCELERATOR_TYPE=amd`; the metrics are explained under [Observability & Troubleshooting](#observability--troubleshooting)):

<!-- guide:verify.tests.offload_metrics start -->
<!-- variants:start -->
<details data-when="ACCELERATOR_TYPE=amd">
<summary><b>AMD Instinct MI355X</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
# Offload counters of the prefill engine, read through the Kubernetes API
# server proxy: bytes stored to and loaded from the host-memory pool and the
# prompt tokens served from each cache tier (pool hits are source="host" with
# CONNECTOR=native and source="external_unspecified" with CONNECTOR=umbp).
# With CONNECTOR=umbp the pool server's counters on :9092 follow; its commit
# bytes are the real writes (the connector's store bytes also count blocks the
# pool already held).
POD=$(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME},llm-d.ai/role=prefill -o jsonpath='{.items[0].metadata.name}')
echo "== ${POD}"
kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${POD}:8000/proxy/metrics" \
  | grep -E '^vllm:(kv_offload_(store|load)_bytes_total|umbp_transfer_bytes_total|prompt_tokens_cached_by_source_total)' || true
if [ "${CONNECTOR}" = umbp ]; then
  echo "== ${POD} (umbp-pool)"
  kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${POD}:9092/proxy/metrics" \
    | grep -E '^mori_umbp_(backend_bytes_total|client_capacity_(total|used)_bytes)' || true
fi
```
<!-- llm-d-cicd:skip end -->

</details>
<!-- variants:end -->
<!-- guide:verify.tests.offload_metrics end -->

**Check that the pool received KV blocks** from the requests above; the step fails if nothing was written:

<!-- guide:verify.tests.offload_gate start -->
<!-- variants:start -->
<details data-when="ACCELERATOR_TYPE=amd">
<summary><b>AMD Instinct MI355X</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
# Gate: every block the prefill computes is written to the pool, so after the
# requests above the bytes stored must be above zero (CONNECTOR=umbp: the
# pool server's commits; native: the connector's store counter).
POD=$(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME},llm-d.ai/role=prefill -o jsonpath='{.items[0].metadata.name}')
if [ "${CONNECTOR}" = umbp ]; then
  STORED=$(kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${POD}:9092/proxy/metrics" \
    | awk '/^mori_umbp_backend_bytes_total\{[^}]*op="commit"/ {s += $NF} END {print s + 0}')
else
  STORED=$(kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${POD}:8000/proxy/metrics" \
    | awk '/^vllm:kv_offload_store_bytes_total/ {s += $NF} END {print s + 0}')
fi
echo "bytes written to the host-memory pool (CONNECTOR=${CONNECTOR}): ${STORED}"
awk -v s="${STORED}" 'BEGIN {exit !(s > 0)}' \
  || { echo "no KV-cache blocks were written to the pool: the ${CONNECTOR} connector is not active" >&2; false; }
```
<!-- llm-d-cicd:skip end -->

</details>
<!-- variants:end -->
<!-- guide:verify.tests.offload_gate end -->

## Benchmarking

This guide comes with an `inference-perf` benchmark preset (defined in [inference-perf.yaml](inference-perf.yaml)):
multi-turn coding-style sessions over a shared system prompt, a large per-session repository context,
and simulated pauses between turns (`tool_call_latency_sec`, client-side think time only; the requests
carry no `tools` array). The configuration parameters include:

| Workload Characteristic | Metric / Distribution Type | Min | Max | Mean / Constant | Std Dev | Description |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Shared System Prompt** | Constant | - | - | 3,000 tokens | - | Common base instructions, libraries, and API schemas shared across all sessions. Highly cacheable. |
| **Dynamic System Prompt** | Lognormal | 32,000 | 420,000 | 220,000 tokens | 160,000 | Repository context, file indexes, and session-specific code context, sized so sessions reach ~460K tokens and active KV spills into the host-DRAM HiCache tier. |
| **Turns per Conversation** | Lognormal | 20 | 200 | 50 turns | 30 | Depth of the multi-turn conversational loop, avoiding premature Turn-0 resets during 20-turn benchmark stages. |
| **Input Tokens per Turn** | Lognormal | 100 | 10,000 | 1,500 tokens | 1,200 | Incremental prompt extensions (test logs, follow-ups, modified code blocks) on each turn. |
| **Output Tokens per Turn** | Lognormal | 50 | 4,096 | 425 tokens | 825 | Model generations per turn. |
| **Tool Call Latency** | Lognormal | 1s | 100s | 15 seconds | 55 | Simulated client-side delay between turns (compilation, unit tests, search). |

```bash
# CONCURRENCY_LEVEL is the number of concurrent coding sessions (at 16, active KV fills the
# 1.60M-token/replica HBM + HiCache tier); NUM_REQUESTS is 20 per session; SEED is varied per
# concurrency level so prompts don't overlap across runs.
export CONCURRENCY_LEVEL=16
export NUM_REQUESTS=$((20 * CONCURRENCY_LEVEL))
export SEED=$((7 + CONCURRENCY_LEVEL))

kubectl delete job inference-perf -n ${NAMESPACE} --ignore-not-found
envsubst < ${REPO_ROOT}/guides/models/${GUIDE_NAME}/inference-perf.yaml | kubectl apply -n ${NAMESPACE} -f -
kubectl logs -n ${NAMESPACE} job/inference-perf -f
```

## Benchmark Results

Results for `moonshotai/Kimi-K3.1-Pro` on multi-node NVIDIA GB300 GPUs (vLLM) and Google TPU 7x
(`2x2x4`, SGLang) are being collected with the workload above and will be published here with the
image digest and benchmark parameters of each run.

## Observability & Troubleshooting

For the AMD overlays (`ACCELERATOR_TYPE=amd`). The verification steps above print the counters named here.

### Key metrics for this path

| Metric | Where | Meaning |
| --- | --- | --- |
| `vllm:prompt_tokens_cached_by_source_total{source=...}` | prefill `:8000` | Prompt tokens served from each tier: `device` (HBM), `host` (`native` pool), `external_unspecified` (`umbp` pool) |
| `vllm:prompt_tokens_by_source_total{source="local_compute"}` | prefill `:8000` | Prompt tokens recomputed (missed every tier) |
| `vllm:kv_offload_store_bytes_total`, `vllm:kv_offload_load_bytes_total` | prefill `:8000` | `native`: bytes written to and read from the pool |
| `vllm:umbp_transfer_bytes_total{operation="store"}`, `{operation="load"}` | prefill `:8000` | `umbp`: bytes the connector offered to and loaded from the pool. Stores include blocks the pool already held: the connector offers every block of a request on each turn and the server keeps only what it lacks |
| `mori_umbp_backend_bytes_total{op="commit"}`, `{op="evict"}`, `{op="resolve"}` | `umbp-pool` `:9092` | `umbp`: the pool server's real writes, evictions and reads |
| `mori_umbp_client_capacity_total_bytes`, `mori_umbp_client_capacity_used_bytes` | `umbp-pool` `:9092` | `umbp`: pool size and fill |
| `vllm:kv_offload_config_info{cpu_num_chunks=...}` | prefill `:8000` | `native`: pool geometry (one 9,216-token block per chunk at DCP=8), the number behind `lruCapacityPerServer` |

### What the UMBP sidecar does at startup

With `CONNECTOR=umbp` the prefill pod comes up in this order; the sidecar logs each step (`kubectl logs <prefill pod> -c umbp-pool -n ${NAMESPACE}`):

1. **The engine loads its weights first.** vLLM prefetches the 1.56 TB checkpoint into the page cache when the pod has that much memory free and then loads it in a few minutes; a pool pinned before that would leave less free memory than the checkpoint and force a cold read from network storage (tens of minutes to hours). The engine touches `/run/umbp/weights-loaded` when vLLM logs `Model loading took`; the sidecar waits for it (`UMBP_WAIT_FOR_WEIGHTS_S`, 3600 s).
2. **The sidecar frees room for the pool.** The pool wants 1.5 TB in transparent 2 MiB pages. On a node whose page cache holds the checkpoint every page fault would reclaim and compact synchronously, and the pool would take over an hour.
   The sidecar compacts, counts the free memory in blocks of 2 MiB or more on each NUMA node (`/proc/buddyinfo`; the pool is interleaved over the nodes, so the scarcest node counts) plus a margin for what the engine still allocates (`UMBP_RECLAIM_MARGIN_BYTES`, 192 GiB), reclaims the deficit through the root cgroup's `memory.reclaim` and repeats; only if that falls short does it drop all clean page cache.
   The reclaim is node-wide, one of the two reasons the sidecar is privileged, and the compaction briefly stalls the GPU queues of the engine, whose registered host pages get moved, during its profiling run; `UMBP_RECLAIM_PAGE_CACHE=0` disables it.
3. **The pool is built and registered**: prefault (about a minute on free memory), then registration with the 8 GPUs (seconds). The engine's connector attaches at KV-cache setup, after vLLM's profiling run, and waits up to `UMBP_STARTUP_TIMEOUT_MS` (30 min) for the server; `UMBP standalone worker attached` in the prefill log confirms it.

Time to ready is then about the same as with `CONNECTOR=native` (about 13 minutes with the checkpoint in the page cache; the first start on a node reads the checkpoint from storage and takes longer).

### Common failure modes

- **Pods rejected because of `privileged: true`** (Pod Security Admission `baseline` or `restricted`): set `CONNECTOR=native`.
- **The pool takes very long to build** (the sidecar log stays at `page cache reclaim`, or the server's memory grows at a few MB/s after a fast start): the prefault ran out of 2 MiB blocks, on one NUMA node or on both. The reclaim log prints the per-node figures; if they stayed low, the pod probably does not run in the host cgroup namespace and `/sys/fs/cgroup/memory.reclaim` is not the root's. The fallback drops all clean page cache, which makes the next engine start read the checkpoint cold. Clearing a node's page cache between deployments is an operator task; the guide does not do it.
- **Engine restart while the sidecar keeps running** (crash, rollout): the pool and its contents survive and the new engine reattaches; the engine forces `--safetensors-load-strategy=prefetch` so the weights still go through the page cache. The reverse does not hold: after a sidecar restart the engine must be restarted to attach again.
- **`UMBP lookup unavailable` or `transfers are refused while ...` in the prefill log**: the connector could not reach the server in time; the affected prefixes are recomputed, no request fails (`kv_load_failure_policy: recompute`). Check the sidecar's log and `UMBP_LOOKUP_TIMEOUT_MS`.
- **`UMBP standalone deregister_memory(...) failed: standalone DeregisterMemory RPC failed` at engine shutdown**: the server was torn down first; harmless.
- **No pool hits in a dashboard built for the native connector**: `umbp` hits are `source="external_unspecified"`, not `host`.
- **Prefill KV tokens about 0.5% below the `native` figure**: expected with `umbp` (the standalone attach keeps a little HBM per GPU).

## Cleanup

To remove the deployed components:

<!-- guide:cleanup.modelserver start -->
<!-- variants:start -->
<details open data-when="ACCELERATOR_TYPE=gpu,tpu">
<summary><b>NVIDIA GB300 NVL72 / Google TPU v7x</b></summary>

```bash
kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/models/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/
```

</details>
<details data-when="ACCELERATOR_TYPE=amd">
<summary><b>AMD Instinct MI355X</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/models/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${CONNECTOR}/${INFRA_PROVIDER}/
```
<!-- llm-d-cicd:skip end -->

</details>
<!-- variants:end -->
<!-- guide:cleanup.modelserver end -->

<!-- guide:cleanup.rest start -->
```bash
helm uninstall ${GUIDE_NAME} -n ${NAMESPACE}

# only when MONITORING=true:
kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/recipes/modelserver/components/monitoring --ignore-not-found=true
```
<!-- variants:start -->
<details open data-when="ACCELERATOR_TYPE=gpu,tpu">
<summary><b>NVIDIA GB300 NVL72 / Google TPU v7x</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
# The Hyperdisk ML volume holds a copy of the weights; delete it when you no longer need it.
kubectl delete pvc kimi-k3-1-models -n ${NAMESPACE} --ignore-not-found=true
kubectl delete gcpdatasource kimi-k3-1-models -n ${NAMESPACE} --ignore-not-found=true
kubectl delete serviceaccount kimi-k3-1-model-populator -n ${NAMESPACE} --ignore-not-found=true
kubectl delete storageclass kimi-k3-1-hyperdisk-ml --ignore-not-found=true
export PROJECT_ID=$(gcloud config get-value project)
export PROJECT_NUMBER=$(gcloud projects describe ${PROJECT_ID} --format='value(projectNumber)')
gcloud storage buckets remove-iam-policy-binding gs://${MODEL_BUCKET} \
  --member="principal://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${PROJECT_ID}.svc.id.goog/subject/ns/${NAMESPACE}/sa/kimi-k3-1-model-populator" \
  --role=roles/storage.objectViewer
```
<!-- llm-d-cicd:skip end -->

</details>
<!-- variants:end -->

<!-- llm-d-cicd:skip start -->
```bash
kubectl delete namespace ${NAMESPACE}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:cleanup.rest end -->
