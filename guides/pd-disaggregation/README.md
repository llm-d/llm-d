# P/D Disaggregation

[![E2E (CKS GPU)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-cks-acc-gpu-vllm-x.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-cks-acc-gpu-vllm-x.yaml)
[![E2E (GKE GPU)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-gke-acc-gpu-vllm-x.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-gke-acc-gpu-vllm-x.yaml)
[![E2E (GKE GPU SGLang)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-gke-acc-gpu-sglang-x.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-gke-acc-gpu-sglang-x.yaml)
[![E2E (GKE TPU)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-gke-acc-tpu-vllm-x.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-gke-acc-tpu-vllm-x.yaml)
[![E2E (OCP GPU)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-ibm-acc-gpu-vllm-x.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-ibm-acc-gpu-vllm-x.yaml)
[![E2E (Intel XPU)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-intel-acc-xpu-vllm-x.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-intel-acc-xpu-vllm-x.yaml)
[![E2E (AMD ROCM NIXL)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-amd-ci-acc-rocm-vllm-nixl.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-amd-ci-acc-rocm-vllm-nixl.yaml)
[![E2E (AMD ROCM MORI)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-amd-ci-acc-rocm-vllm-moriio.yaml/badge.svg)](https://github.com/llm-d/llm-d/actions/workflows/consolidate-status-pd-disaggregation-amd-ci-acc-rocm-vllm-moriio.yaml)

## Overview

This guide splits inference into separate **prefill** and **decode** pools. Prefill pods process the prompt and produce its KV cache; decode pods pull that KV cache over a KV transfer connector (NIXL by default) and generate the output tokens. Both pools belong to one `InferencePool`, and the llm-d Router schedules every request twice: once onto a prefill pod and once onto a decode pod. Because disaggregation is built into the router, it composes with its other scorers:

- **Prefill** — the `prefix-cache-affinity-filter` keeps prefix groups on cache-warm prefill pods (gated by a calibrated `peakPrefillThroughput`), and the `token-load-scorer` picks the prefill pod with the least queued prompt work.
- **Decode** — the `active-request-scorer` picks the decode pod with the fewest in-flight requests, since pure decode is bound by concurrency rather than prompt throughput.

The default deployment serves `openai/gpt-oss-120b` on NVIDIA GPUs with **1 prefill pod (TP=1) and 1 decode pod (TP=4)**, 5 GPUs in total: the smallest topology that exercises the full P/D path. Production deployments scale the two pools independently (see [When to use P/D and how to tune it](../../docs/architecture/disaggregation/pd-disaggregation.md#when-to-use-pd-and-how-to-tune-it)).

How the two pools are deployed depends on the accelerator:

- **All accelerators**: one [`DisaggregatedSet`](https://lws.sigs.k8s.io/docs/concepts/disaggregatedset/) (`pd-disagg-vllm` or `pd-disagg-sglang` on NVIDIA GPU, `pd-disagg-tpu-vllm` on TPU7x dynamic sub-slices, `pd-disagg-<accelerator>` elsewhere) with a `prefill` and a `decode` role, in a single slice.
  The set rolls both roles out as one version and can replicate the whole topology into independent copies (`slices`); it requires the LeaderWorkerSet controller (see [Prerequisites](#prerequisites)) and is covered in [Operating the DisaggregatedSet](#operating-the-disaggregatedset).

For why P/D disaggregation helps, how requests flow between the two pools, and tuning guidance, see [Disaggregated Serving](../../docs/architecture/disaggregation/pd-disaggregation.md).

## Supported Accelerators and Model Servers

This guide includes configurations for the following accelerator and model server combinations (set `ACCELERATOR_TYPE` and `MODEL_SERVER` accordingly). Each accelerator serves one model; its platform overlays are selected with `INFRA_PROVIDER` (see [Configure the environment](#configure-the-environment)):

<!-- guide:support start -->
| Accelerator | `ACCELERATOR_TYPE` | Served model | vLLM | SGLang | Notes |
| --- | --- | --- | --- | --- | --- |
| NVIDIA GPU | `gpu` | `openai/gpt-oss-120b` | ✅ validated | ✅ validated | H200 · 1P (TP=1) + 1D (TP=4), 5 GPUs; SGLang 1P (TP=2) + 1D (TP=2) · NIXL |
| AMD GPU | `amd` | `openai/gpt-oss-120b` | ✅ validated | — | AMD Instinct · 1P (TP=1) + 1D (TP=4), 5 GPUs · NIXL |
| Intel XPU | `xpu` | `Qwen/Qwen3-0.6B` | ✅ validated | 🟡 community | Intel GPU via DRA · 1P + 1D, 1 GPU each · NIXL (SGLang: TP=1, TCP or RDMA) |
| Google TPU v5p | `tpu/v5p` | `Qwen/Qwen3-32B` | ✅ validated | — | `2x2x1` v5p nodes on GKE · 1P + 1D, 4 chips each (TP=4) · TPUConnector · nightly runs on Spot capacity |
| Google TPU v6e | `tpu/v6` | `Qwen/Qwen3-32B` | 🟡 community | — | `2x4` v6e nodes on GKE · 1P + 1D, 8 chips each (TP=8) · Torch TPU vLLM (`torch-tpu-vllm` image, 16k context) · `vllm_torchtpu` TPUConnector · nightly moved to `tpu/v5p` while v6e capacity is unavailable |
| Google TPU v7 | `tpu/v7` | `Qwen/Qwen3.5-397B-A17B-FP8` | 🟡 community | 🟡 community | `2x2x1` TPU7x nodes on GKE · 1P + 1D, 4 chips each · vLLM (`torch-tpu-vllm`): Qwen3.5-397B-A17B-FP8 (prefill PCP=8 → decode DP=8, TPURaidenConnector + 64 GiB prefill host KV offload); SGLang (`sglang:v0.1.0-tpu`): `openai/gpt-oss-120b` (TP=8 + EP on each role, raiden transfer backend, 32 GB/rank HiCache host tier on both roles) |
| Google TPU v7 (dynamic slicing) | `tpu/v7-dynamic-slice` | `Qwen/Qwen3-Coder-480B-A35B-Instruct-FP8` | 🟡 community | — | TPU7x sub-slices via dynamic slicing + Kueue · `DisaggregatedSet` with 1P + 1D, one `2x2x1` sub-slice each · TPUConnectorHMA |
| Iluvatar GPU | `iluvatar` | `Qwen/Qwen3-32B` | 🟡 community | — | BI-V150 · 1P + 1D, 2 boards each (TP=4) · IluNixlConnector |
| MetaX GPU | `metax` | `Qwen/Qwen3-32B` | 🟡 community | — | C500X, C600 · 1P (TP=2) + 1D (TP=4) · NIXL over TCP |
| Hygon HCU | `hygon` | `Qwen3-32B` | — | 🟡 community | Hygon HCU · SGLang 1P (TP=4) + 1D (TP=4) · Mooncake over RoCE |
| Biren GPU | `biren` | `Qwen/Qwen2.5-72B-Instruct-GPTQ-Int8` | 🟡 community | — | 166M · 1P+1D, each TP=4 · NixlConnector over RDMA (UCX_TLS=rc_v) |
| Moore Threads GPU | `mthreads` | `Qwen/Qwen3-32B` | 🟡 community | 🟡 community | MTT S5000 · vLLM 1P TP=4 + 1D TP=4, Mooncake TCP; SGLang 1P+1D TP=8, Mooncake RDMA |
| Huawei Ascend | `ascend/910b3` | `Qwen3-32B` | 🟡 community | 🟡 community | 910B3 ARM64 · reference setup with HAMi · loads `Qwen/Qwen3-32B` and serves it as `Qwen3-32B` · same-node 1P+1D (TP=2 per role) · vLLM host networking/Mooncake; SGLang native Ascend/MemFabric |
| Rebellions NPU | `npu` | `MiniMaxAI/MiniMax-M2.7` | 🟡 community | — | 4 NPUs + 1 RoCE VF per pod via DRA · 1P (PP=4) + 1D (DP=4, EP) · RblnNixlConnector |
| Simulator (CPU-only) | `sim` | `Qwen/Qwen3-32B` | 🟡 community | — | `llm-d-inference-sim` · 1P + 1D · routing sidecar · no GPU, RDMA, or HF token |

✅ validated: covered by a nightly E2E workflow · 🟡 community: maintained by the hardware vendor or community, not covered by nightly E2E · ❌ not supported: tracked in the linked issue · — no configuration.
<!-- guide:support end -->

Community rows are compatibility configurations maintained by their hardware vendors, often with reduced sizing (smaller models, fewer accelerators); review and adjust them for your environment before production use.

### KV Transfer Connectors

P/D disaggregation requires a KV transfer connector to move KV cache blocks from prefill workers to decode workers. On vLLM it is configured with the `--kv-transfer-config` flag:

| Connector | Overlays | Transport | Notes |
| --------- | -------- | --------- | ----- |
| NixlConnector | default on NVIDIA GPU, AMD GPU, Intel XPU and MetaX | UCX (RDMA / TCP) | Supports heterogeneous TP across P/D. |
| RblnNixlConnector | `npu/vllm/base` | NIXL over a RoCE VF | Rebellions' NIXL connector with `kv_buffer_device=rbln`. See the [Rebellions NPU tab](#2-deploy-the-model-server). |
| MooncakeConnector | `gpu/vllm/cks-mooncake` | RDMA via Mooncake Transfer Engine | CKS with InfiniBand. See the platform table in [Prerequisites](#prerequisites). |
| MoRIIOConnector | `amd/vllm/moriio/*` | RDMA via MoRI-IO | AMD GPU. |
| TPUConnector / TPUConnectorHMA | `tpu/*` | TPU ICI / DCN | From `tpu_inference`; HMA on TPU7x. |
| IluNixlConnector | `iluvatar/vllm/base` | UCX with CUDA-aware transports | Iluvatar's fork of NixlConnector. See the [Iluvatar tab](#2-deploy-the-model-server). |
| NixlConnector | `biren/vllm/base` | RDMA (`UCX_TLS=rc_v`) | Biren 166M, `kv_buffer_device=cpu`. See the [Biren tab](#2-deploy-the-model-server). |
| MooncakeConnector | `mthreads/vllm/base` | TCP via Mooncake MUSA transport | MTT S5000 compatibility path; requires the same TP on prefill and decode. The `mthreads/vllm/rdma-sriov` overlay switches the same topology to RDMA over an SR-IOV VF. See the [Moore Threads tab](#2-deploy-the-model-server). |
| SGLang mooncake | `mthreads/sglang/base`, `hygon/sglang/base` | RDMA via Mooncake Transfer Engine | SGLang `--disaggregation-transfer-backend mooncake` (not vLLM `MooncakeConnector`). Same TP on prefill and decode. |
| MooncakeConnectorV1 | `ascend/910b3/vllm/base` | Host networking on the same node | Two whole NPUs per role. See the [Huawei Ascend tab](#2-deploy-the-model-server). |
| SGLang ascend | `ascend/910b3/sglang/base` | Ascend MemFabric | Headless Service for the MemFabric store. See the [Huawei Ascend tab](#2-deploy-the-model-server). |
| SGLang raiden | `tpu/v7/sglang` | TCP over DCN via tpu-sync | SGLang `--disaggregation-transfer-backend raiden` on Torch TPU; the decode pulls each chunk's pages as the prefill commits them. See the [Google TPU tab](#2-deploy-the-model-server). |

NIXL works over TCP, but RDMA networking (InfiniBand, RoCE, EFA) is **highly recommended** for production.

### vLLM vs SGLang

Both engines run on NVIDIA GPU with the same router configuration and move KV cache over NIXL, but they disaggregate differently:

| Aspect | vLLM | SGLang |
| --- | --- | --- |
| P/D decider | Can disaggregate conditionally (`prefix-based-pd-decider`); this guide's router uses `always-disagg-pd-decider` | Must use `always-disagg-pd-decider`: a decode worker has no local-prefill path. See [Unconditional Disaggregation](../../docs/operations/disaggregation/sglang.md#unconditional-disaggregation) |
| Peer discovery | NIXL side-channel handshake (TCP 5600) | Prefill bootstrap server on port `8998`. To change it, set `SGLANG_BOOTSTRAP_PORT` on the sidecar and `--disaggregation-bootstrap-port` on the engine so the two match |
| Request cancellation | Prefill-side free notification releases the KV cache | No prefill-side free notification or reclaim timeout: a request cancelled before decode pulls the KV cache can strand it on the prefill until the pod restarts |
| Engine flags | `--kv-transfer-config` (see above) | `--disaggregation-mode={prefill,decode}`, `--disaggregation-transfer-backend=nixl`; the decode routing sidecar runs with `--kv-connector=sglang` |
| Operations | [Disaggregated Serving: Operations (vLLM)](../../docs/operations/disaggregation/vllm.md) | [Disaggregated Serving: Operations (SGLang)](../../docs/operations/disaggregation/sglang.md) |

## Prerequisites

- Have the [proper client tools installed on your local system](../../helpers/client-setup/README.md) to use this guide.

- Ensure your cluster has enough accelerators for your configuration (default NVIDIA GPU configuration: 1 prefill pod with tensor parallelism 1 and 1 decode pod with tensor parallelism 4, 5 GPUs in total). The prefill and decode pods exchange KV cache over the network, so place them on nodes connected by a high-bandwidth fabric.

- Create a [HuggingFace token](../../helpers/hf-token.md) and export it as `HF_TOKEN` in your shell.

- (Optional) Set up the [monitoring stack](../../docs/operations/observability/setup.md) if you plan to enable Prometheus monitoring.

- The [LeaderWorkerSet controller](https://lws.sigs.k8s.io/docs/installation/) `v0.11.1` or newer with the `DisaggregatedSet` API enabled (`--set enableDisaggregatedSet=true` when installing with Helm, which also installs its validating webhook and RBAC). The [environment step](#configure-the-environment) below installs it; skip that step if your cluster already runs it.
  For TPU7x dynamic sub-slices, install or upgrade it through the [GKE dynamic slicing](../../docs/infrastructure/providers/gke/README.md#tpu-dynamic-slicing-on-gke) cluster preparation instead, whose GKE-documented minimum LWS version is older.

- Prepare the cluster for your platform (`INFRA_PROVIDER`). `base`, `nixl/base`, `moriio/base`, and the TPU and community accelerators need nothing beyond the accelerator's device plugin (see the [model server tabs](#2-deploy-the-model-server)); the other platforms need:

  | Accelerator | `INFRA_PROVIDER` | Cluster requirements | Setup |
  | --- | --- | --- | --- |
  | NVIDIA GPU | `gke`, `gke/a4x`, `gke/a4xmax` | GPU DRA (manual node labels and driver install, not yet GKE-managed) and managed DRANET for RoCE; `gke` targets A3/A4, `gke/a4x` / `gke/a4xmax` target A4X / A4X Max (GB200 / GB300); DRANet must support hairpin (same-node) and cross-rail (inter-node multi-rail) routing | [GKE: GPU DRA and DRANET](../../docs/infrastructure/providers/gke/README.md#gpu-dynamic-resource-allocation-dra-and-dranet-roce-on-gke), [GKE A4X setup](../../docs/infrastructure/providers/gke/README.md#gke-a4x-gb200-setup) |
  | | `coreweave` | An RDMA device plugin exposing `rdma/ib` inside pods (one per pod); a default StorageClass supporting `ReadWriteMany` for the model cache PVC | [CoreWeave](../../docs/infrastructure/providers/coreweave/README.md), [RDMA resources](../../docs/infrastructure/rdma/README.md#rdma-resources-and-capabilities) |
  | | `cks-mooncake` | vLLM only. GPUs via `nvidia.com/gpu`; InfiniBand devices exposed inside pods via an `rdma/ib` device plugin (NVIDIA Network Operator, Multus with SR-IOV, or equivalent); a vLLM image with `mooncake-transfer-engine` (the standard image may not include it); `VLLM_MOONCAKE_BOOTSTRAP_PORT` (default `8998`) unique per co-located instance. Configures `MooncakeConnector` transport only, not Mooncake Store | [RDMA resources](../../docs/infrastructure/rdma/README.md#rdma-resources-and-capabilities), [verify RDMA in a pod](../../docs/infrastructure/rdma/README.md#2-inter-pod-network), [Mooncake installation](https://kvcache-ai.github.io/Mooncake/) |
  | | `aws` | `p5en.48xlarge` nodes with the EFA device plugin exposing `vpc.amazonaws.com/efa` | [AWS EFA notes](../../docs/infrastructure/rdma/README.md#aws-efa-deprecated---use-upstream-aws-images) |
  | AMD GPU | `nixl/oci` | OKE `BM.GPU.MI300X.8` nodes; NVIDIA Network Operator SR-IOV VFs as `nvidia.com/sriov-rdma-vf`, with a `sriov-rdma-vf` SriovNetwork in namespace `default` | [RDMA resources](../../docs/infrastructure/rdma/README.md#rdma-resources-and-capabilities) |
  | | `nixl/tensorwave` | An RDMA device plugin exposing `rdma/ib` inside pods | [RDMA resources](../../docs/infrastructure/rdma/README.md#rdma-resources-and-capabilities) |
  | Intel XPU | `rdma` | A network DRA driver publishing a `dranet-rdma` DeviceClass with RDMA-capable NICs (`dra.net` `rdma` attribute); each claim aligns the NIC with its GPU's PCIe root | [RDMA resources](../../docs/infrastructure/rdma/README.md#rdma-resources-and-capabilities) |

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

`INFRA_PROVIDER` selects the platform overlay for your `ACCELERATOR_TYPE` and, where an accelerator offers more than one, the KV transfer connector. Valid values per accelerator:

| `ACCELERATOR_TYPE` | `INFRA_PROVIDER` values |
| --- | --- |
| `gpu` | `base`, `gke`, `gke/a4x`, `gke/a4xmax`, `coreweave`, `aws`, `cks-mooncake` (SGLang: `base`, `gke`, `coreweave`, `aws`) |
| `amd` | `nixl/base`, `nixl/oci`, `nixl/tensorwave`, `moriio/base` |
| `xpu` | `base`, `rdma` |
| `tpu/v5p`, `tpu/v6`, `tpu/v7`, `tpu/v7-dynamic-slice` | `gke` |
| `iluvatar`, `metax`, `hygon`, `biren`, `ascend/910b3`, `npu` | `base` |
| `sim` | `base`, `gke` |
| `mthreads` | `base`, `rdma-sriov` |

- `base`: generic Kubernetes cluster.
- `gke`: on NVIDIA GPU, GKE A3/A4 with GPU DRA and DRANet RoCE (see the platform table in [Prerequisites](#prerequisites)); `gke/a4x` and `gke/a4xmax` target GKE A4X / A4X Max (GB200 / GB300). On TPU, the GKE TPU node pools described in the model server step.
- `coreweave`: CoreWeave with `rdma/ib`. `aws`: AWS with EFA.
- `cks-mooncake`: CoreWeave CKS with `MooncakeConnector` over InfiniBand, vLLM only (see the platform table in [Prerequisites](#prerequisites)).
- `nixl/*`: `NixlConnector` on AMD; `nixl/oci` targets OCI OKE `BM.GPU.MI300X.8` with SR-IOV RDMA VFs, and `nixl/tensorwave` targets TensorWave.
- `moriio/base`: `MoRIIOConnector` instead of NIXL, serving `Qwen/Qwen3-32B` (set `MODEL` accordingly).
- `rdma` (Intel XPU): NIXL over RDMA instead of TCP.
- `rdma-sriov` (Moore Threads): the same P/D topology with `MooncakeConnector` over RDMA on a per-pod SR-IOV VF, vLLM only.

**Set the guide-specific environment variables:**

<!-- guide:env.static start -->
```bash
export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))
export GUIDE_NAME=pd-disaggregation
export NAMESPACE=llm-d-pd-disaggregation
export MONITORING=false # options: false, true
export MONITORING_VALUES=
export ACCELERATOR_VALUES=
export ACCELERATOR_TYPE=gpu # options: gpu, amd, xpu, tpu/v5p, tpu/v6, tpu/v7, tpu/v7-dynamic-slice, iluvatar, metax, hygon, biren, mthreads, ascend/910b3, npu, sim
export MODEL_SERVER=vllm # options: vllm, sglang
export INFRA_PROVIDER=base # options: base, gke, gke/a4x, gke/a4xmax, coreweave, aws, cks-mooncake, nixl/base, nixl/amd-ci, nixl/oci, nixl/tensorwave, moriio/base, moriio/amd-ci, moriio/amd-ci-1p1d-tp8, rdma, rdma-sriov; valid values per accelerator: table above
export MODEL=openai/gpt-oss-120b # set to the model your accelerator serves (Supported Accelerators and Model Servers table); the AMD MoRIIO overlays (INFRA_PROVIDER=moriio/*) serve Qwen/Qwen3-32B
source ${REPO_ROOT}/guides/env.sh # defines GAIE_VERSION, ROUTER_CHART_VERSION, router chart URLs, and CURL_TEST_IMAGE
```
<!-- guide:env.static end -->

**Install the LeaderWorkerSet controller with the `DisaggregatedSet` API** (skip if your cluster already runs LWS `v0.11.1` or newer with `enableDisaggregatedSet=true`):

<!-- guide:prerequisites.lws[0] start -->
<!-- llm-d-cicd:skip start -->
```bash
# helm upgrade never updates CRDs, so apply the chart's CRDs first (see LWS
# "Upgrade by Helm"); this upgrades them on clusters that run an older LWS.
helm pull oci://registry.k8s.io/lws/charts/lws --version=${LWS_VERSION} --untar
kubectl apply --server-side --force-conflicts -f lws/crds
helm upgrade --install lws oci://registry.k8s.io/lws/charts/lws \
  --version=${LWS_VERSION} \
  --namespace lws-system --create-namespace \
  --set enableDisaggregatedSet=true \
  --wait --timeout 300s
```
<!-- llm-d-cicd:skip end -->
<!-- guide:prerequisites.lws[0] end -->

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

**On CoreWeave, create the model cache PVC** before applying the model server overlay, which mounts the HuggingFace cache from an RWX PVC named `model-pvc` rather than a node-local `hostPath`. See [Caching model weights on a shared PVC](../../docs/infrastructure/providers/coreweave/README.md#caching-model-weights-on-a-shared-pvc) for why, and for the cold-cache caveat with multiple replicas.

<!-- guide:prerequisites.model-cache start -->
```bash
# only when INFRA_PROVIDER=coreweave:
kubectl apply -n ${NAMESPACE} -f ${REPO_ROOT}/guides/recipes/modelserver/components/model-cache/model-cache-pvc.yaml
```
<!-- guide:prerequisites.model-cache end -->

**Create the `llm-d-hf-token` secret** in your target namespace with the key [`HF_TOKEN`](../../helpers/hf-token.md) matching a valid HuggingFace token to pull models:

<!-- guide:prerequisites.secrets start -->
<!-- variants:start -->
<details open data-when="ACCELERATOR_TYPE=gpu,amd,xpu,tpu/v5p,tpu/v6,tpu/v7,tpu/v7-dynamic-slice,iluvatar,metax,hygon,biren,mthreads,ascend/910b3,npu">
<summary><b>NVIDIA GPU / AMD GPU / Intel XPU / Google TPU v5p / Google TPU v6e / Google TPU v7 / Google TPU v7 (dynamic slicing) / Iluvatar GPU / MetaX GPU / Hygon HCU / Biren GPU / Moore Threads GPU / Huawei Ascend / Rebellions NPU</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
kubectl create secret generic llm-d-hf-token \
  --from-literal="HF_TOKEN=${HF_TOKEN}" \
  --namespace "${NAMESPACE}" \
  --dry-run=client -o yaml | kubectl apply -f -
```
<!-- llm-d-cicd:skip end -->

</details>
<!-- variants:end -->
<!-- guide:prerequisites.secrets end -->

## Installation Instructions

### 1. Deploy the llm-d Router

**Prepare the paths to the `helm` values files** for the `llm-d` router (used in the deployment command below):

<!-- guide:deploy.router_values start -->
```bash
# Paths to values files
export ROUTER_BASE_VALUES="${REPO_ROOT}/guides/recipes/router/base.values.yaml"
export ROUTER_VALUES="${REPO_ROOT}/guides/${GUIDE_NAME}/router/${GUIDE_NAME}.values.yaml"
```
<!-- guide:deploy.router_values end -->

The router configuration in [`router/pd-disaggregation.values.yaml`](router/pd-disaggregation.values.yaml) disaggregates every request (`always-disagg-pd-decider`) and schedules it with a `prefill` and a `decode` profile, which select pods by their `llm-d.ai/role` label.

> [!NOTE]
> The `prefix-cache-affinity-filter` uses a `peakPrefillThroughput` of `33821`, calibrated for gpt-oss-120b on TP=1 H200 prefill workers through the full P/D path (including the NIXL KV transfer). On a different model or accelerator, measure and set your value with the [calibration guide](../recipes/router/calibration/README.md) before performance work.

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

**(Rebellions NPU only) Layer the NPU router values**, which list every decode rank port, match prefixes at the runtime's 512-token sub-block, and set the NPU's measured `peakPrefillThroughput`:

<!-- guide:deploy.accelerator_values[0] start -->
<!-- llm-d-cicd:skip start -->
```bash
export ACCELERATOR_VALUES="-f ${REPO_ROOT}/guides/${GUIDE_NAME}/router/npu.rbln.values.yaml"
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.accelerator_values[0] end -->

**(Google TPU7x vLLM only) Layer the TPU7x router values**, which hash prefixes on the prefill engine's 4352-token blocks, track the full 262k context, and use the affinity gate measured on this topology (skip for SGLang on TPU7x, which serves `openai/gpt-oss-120b` with 64-token pages and the shared router values):

<!-- guide:deploy.accelerator_values[1] start -->
<!-- llm-d-cicd:skip start -->
```bash
export ACCELERATOR_VALUES="-f ${REPO_ROOT}/guides/${GUIDE_NAME}/router/tpu-v7.values.yaml"
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.accelerator_values[1] end -->

**(Huawei Ascend 910B3 vLLM only) Set the router target ports** for the Decode sidecar and Prefill API on the shared node IP:

<!-- guide:deploy.accelerator_values[2] start -->
<!-- llm-d-cicd:skip start -->
```bash
export ACCELERATOR_VALUES="--set router.modelServers.targetPorts[0].number=8001 --set router.modelServers.targetPorts[1].number=8002"
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.accelerator_values[2] end -->

**(Simulator only) Layer the lightweight simulator router values**, which size EPP and Envoy for Kind clusters and standard CI runners:

<!-- guide:deploy.accelerator_values[3] start -->
<!-- llm-d-cicd:skip start -->
```bash
export ACCELERATOR_VALUES="-f ${REPO_ROOT}/guides/recipes/router/features/sim.values.yaml"
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.accelerator_values[3] end -->

**Deploy the router** in [Standalone Mode](../../docs/architecture/router/proxy.md), with an Envoy sidecar in front of the router. The release name `${GUIDE_NAME}` is mandatory: the `InferencePool` selector matches a guide label that pairs with this release. To front the router with a Kubernetes Gateway instead, see Gateway Mode in the [Optimized Baseline](../optimized-baseline/README.md#1-deploy-the-llm-d-router).

<!-- guide:deploy.standalone start -->
```bash
helm install ${GUIDE_NAME} \
  ${ROUTER_STANDALONE_CHART} \
  -f ${ROUTER_BASE_VALUES} \
  ${MONITORING_VALUES} \
  -f ${ROUTER_VALUES} \
  ${ACCELERATOR_VALUES} \
  -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
```
<!-- guide:deploy.standalone end -->

### 2. Deploy the Model Server

For model sources, caching, and startup optimization, see the [Model Loading and Startup Acceleration operations guide](../../docs/operations/startup/model-loading-and-startup.md).

**Apply the Kustomize overlay** for your accelerator and model server. Each overlay deploys a prefill role (pods labeled `llm-d.ai/role=prefill`) and a decode role (`llm-d.ai/role=decode`, with the routing sidecar in front of the engine): the `prefill` and `decode` roles of a `DisaggregatedSet`. See [Configure the environment](#configure-the-environment) for the `INFRA_PROVIDER` values of each accelerator.

On NVIDIA GPU and TPU7x dynamic sub-slices, the decode routing sidecar runs with `--enable-ssrf-protection=true`.
It accepts a prefill target only when the target is a pod of the `${GUIDE_NAME}` InferencePool on a pool target port, and rejects any other value of the prefill header with `403`.
The overlay gives the decode service account a `Role` to list and watch all InferencePools and pods in the namespace.
The sidecar filters those watches by pool name and pod selector.
The overlay mounts a service account token in the sidecar container only.
See [SSRF Protection](https://github.com/llm-d/llm-d-router/blob/main/docs/disaggregation.md#ssrf-protection) in the router docs.

<!-- tabs:start group=modelserver -->
<details open>
<summary><b>Default (NVIDIA GPU, AMD)</b></summary>

<!-- guide:deploy.modelserver.standard[0] start -->
```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/
```
<!-- guide:deploy.modelserver.standard[0] end -->

The GPU overlays enable tool calling and reasoning parsing: vLLM with `--enable-auto-tool-choice --tool-call-parser=openai --reasoning-parser=openai_gptoss`, and SGLang with `--tool-call-parser=gpt-oss --reasoning-parser=gpt-oss`.

</details>
<details data-when="ACCELERATOR_TYPE=xpu">
<summary><b>Intel XPU</b></summary>

<!-- guide:deploy.modelserver.xpu[0] start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.modelserver.xpu[0] end -->

The Intel XPU SGLang overlay (`xpu/sglang/base`) uses the upstream `lmsysorg/sglang` XPU release image, which bundles NIXL built against a Level Zero-enabled UCX, and registers the KV cache in XPU memory directly with NIXL; UCX then copies it through host buffers via `ze_copy` over TCP. It sets `UCX_MEMTYPE_CACHE=n` so UCX detects XPU memory instead of treating it as host memory, and `--disaggregation-decode-retraction-backup=cpu_tensor` on decode.
Its prefill liveness and readiness probes allow longer response times because `/health` waits for the scheduler; a long chunked prefill can temporarily make the endpoint return 503. Client disconnects through the Router do not currently cancel the corresponding SGLang P/D work, so plan capacity accordingly.

To transfer KV over RDMA instead of TCP, set `INFRA_PROVIDER=rdma`. This overlay requests an RDMA NIC alongside each XPU using DRA and constrains the pair to the same PCIe root, then sets `UCX_TLS=ib,rc,ze_copy` while retaining `UCX_MEMTYPE_CACHE=n`. It requires the `dranet-rdma` DeviceClass and RDMA-capable NICs on both the prefill and decode nodes; the base overlay does not require DRANet.

</details>
<details data-when="ACCELERATOR_TYPE=tpu/v5p,tpu/v6,tpu/v7">
<summary><b>Google TPU</b></summary>

<!-- guide:deploy.modelserver.tpu[0] start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.modelserver.tpu[0] end -->

The TPU overlays replace `NixlConnector` with a TPU KV connector and run on GKE only (`INFRA_PROVIDER=gke`). The v5p overlay uses `TPUConnector` from `tpu_inference`. The v6e overlay uses the Torch TPU `TPUConnector` (`vllm_torchtpu.distributed.kv_transfer.tpu_connector`, ZMQ + host shared-memory staging). The TPU7x Qwen3.5-397B overlay (`tpu/v7`) uses the vLLM Torch TPU (`tpu-sync`) connectors described below.

The TPU7x SGLang overlay (`tpu/v7`, `MODEL_SERVER=sglang`) serves `openai/gpt-oss-120b` with TP=8 and expert parallelism on each role, with the engine settings of the sglang-torchtpu P/D recipe.
It moves KV with SGLang's `raiden` transfer backend (tpu-sync): the decode pulls each chunk's pages over the pod network as the prefill commits them, after the same bootstrap-server rendezvous the routing sidecar drives for SGLang on GPU. It needs nothing beyond the TPU node pool: no RDMA, DRA, or multi-networking.
Both roles keep a host-DRAM KV tier behind HBM (SGLang HiCache over the same raiden DMA engine, `--hicache-size=32` GB per TP rank, 256 GB per pod inside the 512Gi request): the prefill restores evicted prefixes from host memory instead of recomputing them,
and the decode keeps a radix cache (`--disaggregation-decode-enable-radix-cache`) so a follow-up turn reuses the KV it already holds instead of pulling it from the prefill again. This is the `pd_singlehost_kv_offload` configuration of the sglang-torchtpu CI. The NVIDIA GPU `gke` platform requirements in [Prerequisites](#prerequisites) (GPU DRA / DRANet) do not apply.

Tool calling and reasoning parsing are enabled with the parsers for the model each overlay serves, not the GPU overlays' gpt-oss pair: `--tool-call-parser=hermes` with `--reasoning-parser=qwen3` for `Qwen/Qwen3-32B` on v5p and v6e (the parser [Qwen documents for vLLM](https://qwen.readthedocs.io/en/latest/framework/function_call.html#vllm)),
and `--tool-call-parser=qwen3_coder` with `--reasoning-parser=qwen3` for `Qwen/Qwen3.5-397B-A17B-FP8` on TPU7x, whose chat template emits [XML-style](https://github.com/vllm-project/vllm/blob/main/docs/features/tool_calling.md) rather than Hermes-style tool calls.
The TPU7x SGLang overlay serves `openai/gpt-oss-120b` and uses SGLang's gpt-oss (harmony) parsers, `--tool-call-parser=gpt-oss` with `--reasoning-parser=gpt-oss`, as upstream SGLang's gpt-oss-120b deployment does.

**Requirements:**

- **TPU v5p**: nodes with `2x2x1` topology (`tpu-v5p-slice`, 4 chips per node). Each prefill and decode pod requests all 4 chips (`google.com/tpu: 4`) with `TP=4`.
- **TPU v6e**: nodes with `2x4` topology (`tpu-v6e-slice`, 8 chips per node, 1 core per chip). Each prefill and decode pod requests all 8 chips (`google.com/tpu: 8`).
- **TPU7x**: nodes with `2x2x1` topology (`tpu7x`, 4 chips per node, 2 cores per chip). Each prefill and decode pod requests 4 chips (`google.com/tpu: 4`).
- **TPU7x memory**: the Qwen3.5-397B overlay requests `850Gi` per pod (request = limit) for the 64 GiB pinned host KV tier on prefill plus the runtime; `tpu7x-standard-4t` nodes have about 919Gi allocatable.
- **Boot disk**: weights are cached on the node boot disk (`/var/cache/huggingface`). Size it so the model fits above the kubelet ephemeral-storage eviction threshold, or the pod is evicted during the first download and the node is recycled: the TPU7x model is 406 GB on disk; Qwen3-32B on v6e is ~65 GB and does **not** fit the 100 GB default that GKE node auto-provisioning uses (use ≥ 200 GB, e.g. `storage.bootDiskSize` in a ComputeClass).
- **Cluster autoscaler**: with the `OPTIMIZE_UTILIZATION` profile a one-pod TPU node looks under-utilised by CPU/memory requests and is scaled down under the running model server. Annotate the model-server pods with `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"` (or use a PodDisruptionBudget).

**Configuration notes:**

- Model weights are cached on the node under `/var/cache/huggingface` (a `hostPath` volume, as in the GKE GPU overlays), so restarts and re-creations of a pod do not download them again.
- Prefill and decode run as the two roles of one `DisaggregatedSet` (`pd-disagg-tpu`). TPU node pools are fixed-size: a rollout that needs a spare node to surge onto leaves the new pod `Pending` until the old group is deleted.
- **TPU v6e Qwen3-32B (`tpu/v6`)**:
  - `TPU_KV_SHM_POOL_GB=8` caps the Torch TPU host staging pool; the default (128 GB) does not fit the 100Gi `/dev/shm` emptyDir. Prompts shorter than one KV block are recomputed on decode rather than transferred, so check decode's `vllm:external_prefix_cache_hits_total` with a prompt of several thousand tokens when verifying the transfer path.
- **TPU7x Qwen3.5-397B (`tpu/v7`)**:
  - **Parallelism**: prefill runs prefill context parallelism `PCP=8` (`TP=1`, expert parallel); decode runs `DP=8` (`TP=1`, expert parallel). TPU Sync (`tpu-sync`) Stage-3 reshards the KV from the 8 prefill shards onto the 8 decode engines over TPU interconnect.
  - **KV connectors**: prefill runs a `TPUMultiConnector` that wraps `TPURaidenOffloadingConnector` (host-DRAM KV tier, 64 GiB pinned) followed by `TPURaidenConnector` (`kv_producer`). The first child has the higher priority. Decode runs `TPURaidenConnector` (`kv_consumer`).
  - **Prefix caching**: on for both roles. The hybrid model needs `--mamba-cache-mode=align`, `TPU_VLLM_ENABLE_UNIFIED_BLOCK_POOL=1`, `--block-size=4352` on both roles and `--prefix-cache-retention-interval=0`. `PYTHONHASHSEED=0` keeps block hashes identical across engines.
  - **Host KV tier**: blocks that leave prefill HBM are kept in host DRAM and restored on a later hit. On a prefill pod, `vllm:prefix_cache_hits_total` counts HBM hits and `vllm:external_prefix_cache_hits_total` counts host-tier hits.
  - **Scaling**: each pod takes its `tpu-sync` engine ID from its own name, so raising `replicas` on the `DisaggregatedSet` roles gives xPyD (for example 2P2D) without other changes. `tpu-sync` over IPv6 pod networking has not been tested.
  - **Tool calling** is enabled for this overlay (`--enable-auto-tool-choice --tool-call-parser=qwen3_coder --reasoning-parser=qwen3`).

**Known issues:**

</details>
<details data-when="ACCELERATOR_TYPE=tpu/v7-dynamic-slice">
<summary><b>Google TPU v7 (dynamic slicing)</b></summary>

<!-- guide:deploy.modelserver.dynamic_slice[0] start -->
<!-- llm-d-cicd:skip start -->
```bash
# One DisaggregatedSet; each role's LeaderWorkerSet group gets a 2x2x1 sub-slice, admitted by Kueue
kubectl apply -n ${NAMESPACE} -f ${REPO_ROOT}/docs/infrastructure/providers/gke/dynamic-slicing/kueue-localqueue.yaml
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.modelserver.dynamic_slice[0] end -->

`ACCELERATOR_TYPE=tpu/v7-dynamic-slice` deploys `Qwen/Qwen3-Coder-480B-A35B-Instruct-FP8` (`TP=8` per `2x2x1` sub-slice) as one `DisaggregatedSet` (`pd-disagg-tpu-vllm`) with a `prefill` and a `decode` role of one replica each. The controller generates one `LeaderWorkerSet` per role, and Kueue Topology-Aware Scheduling places each LeaderWorkerSet group on a sub-slice that [GKE dynamic slicing](../../docs/infrastructure/providers/gke/README.md#tpu-dynamic-slicing-on-gke) forms on demand from pre-provisioned `4x4x4` sub-blocks, instead of a statically provisioned `2x2x1` node pool.

This overlay sets `--enable-auto-tool-choice --tool-call-parser=qwen3_xml`, the parser vLLM [documents for Qwen3-Coder](https://github.com/vllm-project/vllm/blob/main/docs/features/tool_calling.md). It sets no reasoning parser: `Qwen3-Coder-480B-A35B-Instruct` does not emit reasoning blocks.

**Requirements:**

- Pre-provisioned TPU7x `4x4x4` sub-blocks to form the sub-slices from.
- The [LeaderWorkerSet controller](https://lws.sigs.k8s.io/docs/installation/) `v0.11.1` or newer with the `DisaggregatedSet` API (see [Prerequisites](#prerequisites)); the GKE page's minimum LWS version is older.
- Cluster preparation, the cluster-scoped Kueue resources, and the per-pod workload requirements from the [GKE dynamic slicing](../../docs/infrastructure/providers/gke/README.md#tpu-dynamic-slicing-on-gke) provider page, which also maps each slice shape to the LWS `size` and maximum TP.

**Configuration notes:**

- Once those prerequisites are in place and the router is deployed, the command above creates the `LocalQueue` and applies the overlay.
- Pods are admitted once their `Slice` resources are `ACTIVE` (`kubectl get slices -n ${NAMESPACE}`).
- Adjust `replicas` of the `prefill` and `decode` roles independently for other xPyD ratios, or `slices` for complete copies of the topology; each LeaderWorkerSet group receives its own `2x2x1` sub-slice. See [Operating the DisaggregatedSet](#operating-the-disaggregatedset). For a worked multi-host (`2x2x2`) example, see the [aggregated dynamic-slice recipes](../optimized-baseline/README.md#2-deploy-the-model-server).
- Two settings are specific to Kueue admission: the `kueue.x-k8s.io/queue-name` label is set in each role's `metadata.labels`, and the roles keep the default `groupIdentity: Ordinal` instead of the `Hash` mode of the NVIDIA GPU overlays. See [Kueue-Scheduled Sets](../../docs/operations/disaggregation/disaggregatedset.md#kueue-scheduled-sets-tpu7x-dynamic-sub-slices) for the reasons.

**Known issues:**

- The dynamic-slice variant is not in the nightly e2e matrix: an end-to-end run requires one full TPU7x `4x4x4` sub-block (64 chips, 16 `tpu7x-standard-4t` nodes) in an All Capacity mode reservation, which is not available to llm-d CI. The manifests are validated by kustomize dry-run in CI and were load tested on internal Google Cloud capacity during the dynamic-slicing beta.

</details>
<details data-when="ACCELERATOR_TYPE=iluvatar">
<summary><b>Iluvatar</b></summary>

<!-- guide:deploy.modelserver.iluvatar[0] start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.modelserver.iluvatar[0] end -->

The `iluvatar` overlay runs vLLM on Iluvatar BI-V150 with `IluNixlConnector`, Iluvatar's fork of vLLM's `NixlConnector`, and `kv_buffer_device=cuda` (KV stays in VRAM).

**Requirements:**

- The Iluvatar device plugin (ix-device-plugin) exposing `iluvatar.com/gpu`. With its default `splitboard: false`, `iluvatar.com/gpu` counts boards.
- CUDA-aware UCX transports: `UCX_TLS=cuda_copy,cuda_ipc,tcp,self,posix,sysv` plus `UCX_CUDA_IPC_ENABLE_SAME_PROCESS=y`, set by the overlay. Without them UCX misdetects VRAM as host memory and the prefill engine crashes (SIGSEGV) during the KV read.

**Configuration notes:**

- Each BI-V150 board is dual-die (32&nbsp;GiB per die, 64&nbsp;GiB per board), and vLLM `--tensor-parallel-size` counts CUDA devices (2 per board). The overlay requests 2 boards per role (4 CUDA devices, TP=4) and expands `IX_VISIBLE_DEVICES` from `ixsmi`.
- Decode sets `VLLM_ENFORCE_CUDA_GRAPH=1` so `--compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY","mode":0}'` is not overridden to eager.
- Prefill keeps `max-model-len` / `block-size` aligned with decode and does not enable `FULL_DECODE_ONLY`.

</details>
<details data-when="ACCELERATOR_TYPE=metax">
<summary><b>MetaX</b></summary>

<!-- guide:deploy.modelserver.metax[0] start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.modelserver.metax[0] end -->

The `metax` overlay runs vLLM on MetaX C500X and C600 over `NixlConnector` and the llm-d routing sidecar. It is a compatibility configuration, not a production xPyD sizing example.

**Requirements:**

- The MetaX device plugin exposing `metax-tech.com/gpu`.
- Register and download the model server image before the cluster can pull it. See [MetaX GPU](../../docs/getting-started/accelerators.md#metax-gpu).
- A pod network that allows Prefill↔Decode **TCP 5600** (NIXL side channel) in addition to HTTP 8000/8200. There is no RDMA requirement; TCP is enough for functional validation.

**Configuration notes:**

- UCX on this path is `maca_ipc,maca_copy,tcp`. Do not copy NVIDIA `cuda_ipc` / `cuda_copy` values.
- `kv_load_failure_policy=fail` makes a failed KV pull error out instead of decode silently recomputing the prompt (which looks like HTTP 200 without a real P/D transfer).

**Known issues:**

- Qwen3 chat completions may emit a `<think>` channel unless the client sets `chat_template_kwargs.enable_thinking=false`.

</details>
<details data-when="ACCELERATOR_TYPE=hygon">
<summary><b>Hygon</b></summary>

<!-- guide:deploy.modelserver.hygon[0] start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.modelserver.hygon[0] end -->

The `hygon` overlay runs SGLang on Hygon HCU with Mooncake KV transfer over RoCE. Prefill and decode are the two roles of one `DisaggregatedSet` (`pd-disagg-hygon-sglang`), each `TP=4`. Both load `Qwen/Qwen3-32B` (`--model-path`) and serve it as `Qwen3-32B`. Set `ACCELERATOR_TYPE=hygon`, `MODEL_SERVER=sglang`, `INFRA_PROVIDER=base`, and `MODEL=Qwen3-32B`. The InferencePool selects both roles by `llm-d.ai/guide=pd-disaggregation` and routes by `llm-d.ai/role`.

**Requirements:**

- The HAMi scheduler and the [Hygon HCU device plugin](https://github.com/HYGON-AI/k8s-hcu-device-plugin) `v3.0.2` or newer. Older plugins fail `Allocate` for pods with init containers, such as the decode pod's routing sidecar.
- An RDMA device plugin exposing `rdma/hca_shared_devices_a`, and Multus `NetworkAttachmentDefinition`s `roce-rail-1` through `roce-rail-8` in namespace `default` so each pod has an address on every RoCE NIC. See [RDMA: Hygon HCU](../../docs/infrastructure/rdma/README.md#hygon-hcu) for the rail objects and how to check them.
- Download the model server image before deploying. See [Hygon HCU](../../docs/getting-started/accelerators.md#hygon-hcu).
- Pods get `IPC_LOCK`, `SYS_RESOURCE`, and `SYS_ADMIN` so Mooncake can pin memory. Prefill and decode are anti-affined onto different nodes.

**Configuration notes:**

- Both roles use `--disaggregation-transfer-backend mooncake` and bootstrap port `8998`. `NCCL_IB_HCA` is `mlx5_0` through `mlx5_7`; change it if the HCAs are named differently. `NCCL_IB_DISABLE=1` keeps intra-node tensor-parallel collectives on the socket path. Mooncake still uses those HCAs through `--disaggregation-ib-device`.
- Prefill sets `--chunked-prefill-size 8192`. The overlay uses the shared [`pd-disaggregation.values.yaml`](./router/pd-disaggregation.values.yaml). A calibration run on this topology (Qwen3-32B, 1 prefill + 1 decode, each TP=4) measured 8690 (`CHUNK_SIZE=8192`, median TTFT 0.9427s). With one prefill replica that gate does not change which pod is picked.
- Decode listens on port `8200` behind the routing sidecar (`--kv-connector=sglang`) on port `8000`. The sidecar runs as a native sidecar init container, as in the other `DisaggregatedSet` overlays.
- `USE_DCU_CUSTOM_ALLREDUCE=1` and `SGLANG_USE_LIGHTOP=1` are the DTK SGLang defaults used on this image. CUDA graphs stay off (`--disable-cuda-graph`).

</details>
<details data-when="ACCELERATOR_TYPE=biren">
<summary><b>Biren</b></summary>

<!-- guide:deploy.modelserver.biren[0] start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.modelserver.biren[0] end -->

The `biren` overlay is a **1 Prefill + 1 Decode** compatibility configuration: each replica is `TP=4` on four Biren 166M GPUs, serving `Qwen/Qwen2.5-72B-Instruct-GPTQ-Int8` over `NixlConnector` (`kv_buffer_device=cpu`) and the llm-d routing sidecar (`nixlv2`). Set `ACCELERATOR_TYPE=biren`, `MODEL_SERVER=vllm`, `INFRA_PROVIDER=base`, and `MODEL=Qwen/Qwen2.5-72B-Instruct-GPTQ-Int8`.

**Requirements:**

- The Biren device plugin exposing `birentech.com/gpu`. Each role requests four GPUs.
- An RDMA device plugin exposing `rdma/ib` inside pods (edit the resource name in the patches if yours differs, e.g. `rdma/hca` or `rdma/roce_gdr`). Each role requests one.
- Download the model server image before the cluster can pull it. See [Biren GPU](../../docs/getting-started/accelerators.md#biren-gpu).

**Configuration notes:**

- KV transfer uses `NixlConnector` over RDMA with `UCX_TLS=rc_v`.
- Verify with Router `/v1/completions` or `/v1/chat/completions` against `Qwen/Qwen2.5-72B-Instruct-GPTQ-Int8`. Confirm decode logs show an external KV transfer rather than decode-only recompute.

</details>
<details data-when="ACCELERATOR_TYPE=npu">
<summary><b>Rebellions NPU</b></summary>

<!-- guide:deploy.modelserver.npu[0] start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.modelserver.npu[0] end -->

The Rebellions configuration serves [MiniMax-M2.7](https://huggingface.co/MiniMaxAI/MiniMax-M2.7) with heterogeneous parallelism across the two roles. Prefill uses pipeline parallelism because it measured faster per prefill chunk than data parallelism on the same four NPUs.

**Requirements:**

- The [RBLN NPU Operator](https://docs.rbln.ai/latest/software/system_management/kubernetes/about_npu_operator.html).
- A network DRA driver publishing a `dranet` DeviceClass, so each role can claim a RoCE VF alongside its NPUs. The DeviceClass config has to give that VF an IPv4 address (for example `interface.dhcp`); without one the NIXL side channel cannot bind.
- Kubernetes 1.34 or later for the `resource.k8s.io/v1` DRA APIs.
- Nodes that can place four NPUs and one RoCE VF on a single NUMA node. A pod whose node cannot supply them stays Pending on `0/3 nodes are available: 1 cannot allocate all claims`.

**Configuration notes:**

| Parameter | Prefill | Decode |
| --- | --- | --- |
| Parallelism | Pipeline, 4 stages | Data, 4 ranks, expert parallel on |
| NPUs | 4 | 4 |
| API servers per pod | 1 (port 8000) | 4 (ports 8200-8203, fronted by the sidecar on 8000-8003) |
| `--max-num-seqs` | 4 | 4 |

- Both roles share `--block-size=4096` and `--kv-cache-dtype=fp8`, and serve the model's own 204800-token context. Prefix caching reuses 512-token sub-blocks of each block, and the runtime sizes the KV cache after warm-up, so neither role sets `--num-gpu-blocks-override`.
- KV transfer uses `RblnNixlConnector` (NIXL) with `kv_buffer_device=rbln`. Expert parallelism is on for decode only: a pipeline-parallel prefill rank holds one stage, so there is no expert group to split.
- Because the decode role runs one API server per data-parallel rank, the router must be given every rank port: with `ACCELERATOR_TYPE=npu`, the [router step](#1-deploy-the-llm-d-router) layers [`router/npu.rbln.values.yaml`](./router/npu.rbln.values.yaml) over the guide's own values file.
- **NUMA alignment**: each role claims four NPUs and one RoCE VF, and NIXL moves KV blocks over that VF. The claim constrains all five devices to one NUMA node on `resource.kubernetes.io/numaNode`, which both the NPU driver and dranet advertise. Without that constraint the scheduler may pair a NUMA-1 NPU with a NUMA-0 VF: the pods reach ready and the transfer is what fails, with `no usable data-plane RoCE NIC on numa=1`.

**Known issues:**

- Neither the DRA allocation nor the NIXL transfer can be checked by a server dry-run against a cluster without these DeviceClasses. Both need a run on the real hardware.

</details>
<details data-when="ACCELERATOR_TYPE=mthreads">
<summary><b>Moore Threads</b></summary>

<!-- guide:deploy.modelserver.mthreads[0] start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.modelserver.mthreads[0] end -->

Both overlays request `mthreads.com/gpu` and run prefill and decode as one `DisaggregatedSet` (`pd-disagg-mthreads` for vLLM, `pd-disagg-mthreads-sglang` for SGLang). Set `ACCELERATOR_TYPE=mthreads` and `INFRA_PROVIDER=base`, then choose `MODEL_SERVER`.

**SGLang** (`MODEL_SERVER=sglang`): **1 Prefill + 1 Decode**, each `TP=8` (prefill also `EP=8`), serving `DeepSeek-V4-Flash-0731-FP8-mt` with `--disaggregation-transfer-backend mooncake`. It needs **two** 8-GPU nodes. For a single 8-GPU node, use the [optimized-baseline colocated overlay](../optimized-baseline/README.md). Set `MODEL=/data/models/DeepSeek-V4-Flash-0731-FP8-mt/`.

**Requirements:**

- Moore Threads GPU Operator / device plugin exposing `mthreads.com/gpu`, plus RuntimeClass `mthreads`.
- InfiniBand device plugin exposing `rdma/ib` (edit the resource name in the patches if yours differs, e.g. `rdma/hca` or `rdma/roce_gdr`). `mt_peermem` is a **node** module for GPUDirect RDMA; load it on the node, do not request it as a Pod resource.
- Image `registry.mthreads.com/devtech/sglang-dsv4:3.1-20260907` (air-gapped sites can retag).
- Pods get `IPC_LOCK` and Unconfined seccomp so Mooncake can pin memory. They are not privileged.
- Prefill↔Decode reachability on HTTP 8000/8200 and Mooncake bootstrap TCP **8998**, plus RDMA between the injected IB devices.

The routing sidecar sets `bootstrap_host` to the InferencePool **Pod IP**. Mooncake then uses that address to pick the RDMA path (QP RTR). Requesting `rdma/ib`, or bind-mounting `/dev/infiniband`, is not enough if the RoCE GID is not on that IP — the transfer fails with `Failed to modify QP to RTR` / `No such device`. Give the Pod an IP on the RoCE NIC (Multus / SR-IOV). `hostNetwork` is a cluster-level fallback so `podIP` equals the node IP; do not bake it into this overlay.

**vLLM** (`MODEL_SERVER=vllm`): single-node compatibility topology for **Qwen3-32B**, a prefill role with `TP=4` and a decode role with `TP=4`. Each role requests four `mthreads.com/gpu` devices, so the topology consumes all eight GPUs on an MTT S5000 node. Keep `MODEL=Qwen/Qwen3-32B`.

**Requirements:**

- MThreads Device Controller exposing `mthreads.com/gpu`.
- The `llm-d-hf-token` Secret with a valid `HF_TOKEN`.
- The MThreads vLLM image configured in `guides/recipes/modelserver/components/images/mthreads-vllm/release/`.
- A vLLM image that includes the built-in `MooncakeConnector` and the `mooncake-transfer-engine-musa` package. The validated MThreads image uses Mooncake's TCP protocol with its MUSA transport; NIXL is not required.
- Pod-to-pod TCP connectivity for the Mooncake bootstrap endpoint on port `8998`, in addition to the Prefill and Decode HTTP ports (`8000` and `8200`). The transfer-engine data-plane RPC ports are allocated dynamically by Mooncake.

**Configuration notes:**

- Prefill: `MooncakeConnector`, `kv_role=kv_producer`, `mooncake_protocol=tcp`.
- Decode: `MooncakeConnector`, `kv_role=kv_consumer`, `mooncake_protocol=tcp`.
- Decode sidecar: `--kv-connector=mooncake`, `--mooncake-bootstrap-port=8998`.
- Prefill and Decode use `kv_load_failure_policy=fail` so a failed KV pull is visible as an inference error instead of silently recomputing the prompt.
- This topology is pure P2P: `MooncakeConnector` moves KV blocks directly from Prefill to Decode. It deploys no Mooncake Master, Store, or Client and needs no `mooncake_config.json`; the transport comes from the connector's `kv_connector_extra_config`.
- `guides/pd-disaggregation/router/pd-disaggregation.values.yaml` is enough for a functional smoke test, but its `peakPrefillThroughput: 33821` is an NVIDIA H200 reference value. Do not use it for MTT S5000 performance claims; measure the MThreads Qwen3-32B TP=4 prefill path with the calibration recipe and override the value.

**RDMA variant** (`mthreads/vllm/rdma-sriov`): the same prefill `TP=4` + decode `TP=4` topology with `mooncake_protocol=rdma` over a per-pod SR-IOV VF. It keeps the base P/D wiring and adds:

- an `isRdma` RDMA device plugin exposing `rdma/rdma_shared_device`, and SR-IOV VFs on the RoCE network;
- one VF NAD per role (the overlay ships `mthreads-sriov-vf0`/`mthreads-sriov-vf1` as examples);
- `rdma/rdma_shared_device` in the role requests. `IPC_LOCK`, which the TCP base already grants, is enough for RDMA memory registration (`ib_umem_get()` does not enforce `RLIMIT_MEMLOCK` with it), so no `ulimit` wrapper is needed.

Edit the overlay's example values before applying: the VF PCI addresses and IPAM in its `network-attachment-definitions.yaml`, the per-role `device_name` (`mlx5_10`/`mlx5_11`) in its role patches, and pin both roles to the same node. Use it only when the cluster provides RDMA; the TCP base needs none of these. On the RDMA path the vLLM log shows `The Mooncake Transfer Engine is using rdma as its protocol.`

Treat the vLLM path as a compatibility smoke test until a clean multi-hour soak and hardware-specific calibration have been completed.

</details>
<details data-when="ACCELERATOR_TYPE=ascend/910b3">
<summary><b>Huawei Ascend</b></summary>

<!-- guide:deploy.modelserver.ascend[0] start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.modelserver.ascend[0] end -->

Set `ACCELERATOR_TYPE=ascend/910b3`, `MODEL_SERVER=vllm` or `sglang`, `INFRA_PROVIDER=base`, and `MODEL=Qwen3-32B`.

**Requirements:**

- One Linux ARM64 Ascend 910B3 node with four whole NPUs (two per role). Decode requires a Prefill Pod from the same deployment on its node. If capacity varies across nodes, constrain Prefill to a node with four free NPUs.
- A device plugin that exposes whole NPUs as `huawei.com/Ascend910B3`.

**Configuration notes:**

- vLLM uses host networking. Set the socket interfaces on both roles to the interface carrying the node IP (default `bond0`). Reserve `8002` for Prefill, `8001` for the Decode sidecar, `8200` for the Decode engine, and `30000–30001` and `30100–30101` for KV handshakes. The sidecar forwards request metadata and the engine transfers KV via `MooncakeConnectorV1`.
- SGLang uses separate Pod IPs and port `8000` for both Router endpoints. Decode discovers the single Prefill's MemFabric store through a headless Service on `22222`. The bootstrap port is `34000`.
- Replacing a role briefly interrupts serving on a four-NPU node.

**Verification notes:**

- For vLLM, Prefill serves metrics on port `8002` (instead of `8000`) and Decode serves on `8200`. Confirm the Router selects both roles on the shared node IP by port (`8002`/`8001`) and Decode logs show successful `MooncakeConnectorV1` KV reads on both Decode ranks.
- For SGLang, check positive deltas on Prefill `sglang:kv_transfer_total_mb_sum` and Decode `sglang:per_stage_req_latency_seconds_count{stage="decode_transferred"}` with no transfer failures.

</details>
<details data-when="ACCELERATOR_TYPE=sim">
<summary><b>Simulator (CPU-only)</b></summary>

<!-- guide:deploy.modelserver.sim[0] start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.modelserver.sim[0] end -->

The simulator overlay deploys plain Prefill and Decode Deployments (`llm-d-inference-sim`) with the routing sidecar in front of Decode. It needs no GPU, RDMA, LWS, or HuggingFace token. Set `ACCELERATOR_TYPE=sim` and `MODEL_SERVER=vllm`.

</details>
<!-- tabs:end -->

### 3. Enable Monitoring (optional)

**(Optional) Deploy the monitoring resources for model servers** (see [Collect Metrics](../../docs/operations/observability/metrics.md)):

<!-- tabs:start group=monitoring -->
<details open>
<summary><b>OSS Prometheus / OpenShift</b></summary>

<!-- guide:deploy.monitoring start -->
```bash
# only when MONITORING=true:
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/recipes/modelserver/components/monitoring-pd
```
<!-- guide:deploy.monitoring end -->

</details>
<details>
<summary><b>GKE (Managed Prometheus)</b></summary>

No manual `PodMonitor` deployment is required when [GKE automatic application monitoring](../../docs/operations/observability/metrics.md#step-1-scrape-model-server-metrics) is enabled; GKE automatically provisions `PodMonitoring` resources for the model servers.

</details>
<!-- tabs:end -->

## Operating the DisaggregatedSet

The overlays run prefill and decode as one [DisaggregatedSet](https://lws.sigs.k8s.io/docs/concepts/disaggregatedset/) (`pd-disagg-vllm` or `pd-disagg-sglang` on NVIDIA GPU, `pd-disagg-<accelerator>` elsewhere) with `groupIdentity: Hash`.
This guide ships `slices: 1` with one prefill and one decode replica; each role of each slice runs as its own LeaderWorkerSet (of size 1 here, so every pod is a leader).
Raise the per-role `replicas` to change the xPyD ratio, or `slices` to add complete, independently rolled copies of the topology.
Scaling, rollouts, placement policy, router slice affinity, and per-role autoscaling are covered in [Disaggregated Serving: Operations (DisaggregatedSet)](../../docs/operations/disaggregation/disaggregatedset.md).

The TPU7x dynamic sub-slice overlay (`ACCELERATOR_TYPE=tpu/v7-dynamic-slice`) runs `pd-disagg-tpu-vllm` the same way, with `groupIdentity: Ordinal` so that Kueue admits the generated LeaderWorkerSets; see [Kueue-Scheduled Sets](../../docs/operations/disaggregation/disaggregatedset.md#kueue-scheduled-sets-tpu7x-dynamic-sub-slices).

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
  -- /bin/sh -c 'curl -sS -X POST "http://${IP}/v1/completions" -H "Content-Type: application/json" -d "{\"model\": \"${MODEL}\", \"prompt\": \"How are you today?\"}"'
```
<!-- guide:verify.tests.request end -->

### 3. Verify P/D disaggregation

A served request only proves the stack is up: the decode pod's routing sidecar can also run a request end to end on its own. To confirm that requests are actually split, send a few requests with a long prompt, then check that the prefill pod processed them and the decode pod received their KV cache from it.

**Send 5 requests with a ~1k-token prompt:**

<!-- guide:verify.tests.pd_requests start -->
```bash
# 5 requests with a ~1k-token prompt: each is prefilled on a prefill
# pod, and its KV cache is transferred to a decode pod
kubectl run pd-test --rm -i --restart=Never \
  --image=${CURL_TEST_IMAGE} \
  --namespace="${NAMESPACE}" \
  --env="IP=${IP}" \
  --env="MODEL=${MODEL}" \
  -- /bin/sh -c 'P=$(for i in $(seq 1 60); do printf "The prefill pod computes the KV cache and the decode pod pulls it to generate tokens. "; done)
    for i in $(seq 1 5); do
      curl -sS -o /dev/null -w "request ${i}: HTTP %{http_code}\n" -X POST "http://${IP}/v1/completions" \
        -H "Content-Type: application/json" \
        -d "{\"model\": \"${MODEL}\", \"prompt\": \"${P} Question ${i}: what is llm-d?\", \"max_tokens\": 16}"
    done'
```
<!-- guide:verify.tests.pd_requests end -->

**Read the request and KV-transfer counters** of the prefill and decode pods:

<!-- guide:verify.tests.pod_metrics start -->
```bash
# Request and KV-transfer counters of the prefill and decode pods, read
# through the Kubernetes API server proxy (no port-forward needed).
# Prefill engines serve on port 8000; decode engines on 8200, behind
# the routing sidecar on 8000.
for role in prefill decode; do
  port=8000; [ "${role}" = decode ] && port=8200
  for pod in $(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME},llm-d.ai/role=${role} -o jsonpath='{.items[*].metadata.name}'); do
    echo "== ${role}: ${pod}"
    kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${pod}:${port}/proxy/metrics" \
      | grep -E '^(vllm:(request_success_total|prompt_tokens_total|external_prefix_cache_hits_total)|sglang:(num_requests_total|prompt_tokens_total))' || true
  done
done
```
<!-- variants:start -->
<details data-when="ACCELERATOR_TYPE=sim">
<summary><b>Simulator (CPU-only)</b></summary>

<!-- llm-d-cicd:skip start -->
```bash
fail=0
prefill_pods=$(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME},llm-d.ai/role=prefill -o jsonpath='{.items[*].metadata.name}')
decode_pods=$(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME},llm-d.ai/role=decode -o jsonpath='{.items[*].metadata.name}')
[ -n "${prefill_pods}" ] && [ -n "${decode_pods}" ] || { echo "FAIL: missing prefill or decode pods"; exit 1; }
prefill_total=0
for pod in ${prefill_pods}; do
  n=$(kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${pod}:8000/proxy/metrics" \
    | awk '/^vllm:prompt_tokens_total/ {s += $NF} END {print s + 0}')
  echo "prefill ${pod} prompt_tokens_total=${n}"
  prefill_total=$((prefill_total + n))
done
transfer_total=0
for pod in ${decode_pods}; do
  n=$(kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${pod}:8200/proxy/metrics" \
    | awk '/^vllm:prompt_tokens_by_source_total/ && /source="external_kv_transfer"/ {s += $NF} END {print s + 0}')
  echo "decode ${pod} external_kv_transfer=${n}"
  transfer_total=$((transfer_total + n))
done
[ "${prefill_total}" -gt 0 ] && [ "${transfer_total}" -gt 0 ] || { echo "FAIL: simulator did not record a KV transfer"; exit 1; }
```
<!-- llm-d-cicd:skip end -->

</details>
<!-- variants:end -->
<!-- guide:verify.tests.pod_metrics end -->

On Rebellions NPU the decode pod runs one API server per data-parallel rank (ports 8200-8203); the loop reads rank 0, which serves a share of the requests.

What to expect:

<!-- tabs:start group=engine -->
<details open>
<summary><b>vLLM</b></summary>

The prefill pods' `vllm:request_success_total` counts the requests (prefill runs them with `max_tokens=1`), and the decode pods' `vllm:external_prefix_cache_hits_total` grows by roughly the prompt length of each request: those tokens were loaded through the KV transfer connector instead of being recomputed.

</details>
<details>
<summary><b>SGLang</b></summary>

`sglang:num_requests_total` and `sglang:prompt_tokens_total` grow on both the prefill and the decode pods: the prefill pod computes each prompt, and the decode pod receives its KV cache over NIXL.

</details>
<!-- tabs:end -->

If the prefill pods count no requests, the router is not disaggregating: check that the pods carry the `llm-d.ai/role` labels (on DisaggregatedSet paths, also that its LeaderWorkerSets are ready: `kubectl get leaderworkerset -n ${NAMESPACE}`) and the router logs (`kubectl logs -n ${NAMESPACE} deploy/${GUIDE_NAME}-epp`). If prefill counts the requests but decode reports no external prefix-cache hits, the KV transfer is failing and decode recomputes the prompt: check the decode pod's logs for connector errors.

**(Optional) Read the router's P/D decisions** (`MONITORING=true` only: without the monitoring values the router's metrics endpoint requires authentication). Each request disaggregated by the router counts under `decision_type="prefill-decode"`:

<!-- guide:verify.tests.router_metrics start -->
```bash
# only when MONITORING=true:
# P/D decisions taken by the router, read through the API server service proxy
kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/services/${GUIDE_NAME}-epp:9090/proxy/metrics" \
  | grep -E '^llm_d_epp_disagg_decision_total' || true
```
<!-- guide:verify.tests.router_metrics end -->

Performance benchmarks for this configuration are not part of this guide: they live with the model-specific guides.

## Observability & Troubleshooting

Once monitoring is enabled, use the signals below to operate P/D disaggregation under **sustained load in production or benchmark scenarios** (note that the small number of requests in [Verification](#verification) is only a smoke check and does not produce steady-state pool utilization or saturation signals). This section covers the metrics that matter **for this path** and how to read them; full metric definitions live in the [metric reference](../../docs/operations/observability/metrics.md#metric-reference) and ready-to-run queries in the [PromQL reference](../../docs/operations/observability/promql.md).

In a P/D deployment the prefill and decode pools scale and fail independently, and every decode step depends on a KV transfer from a prefill worker over the configured KV-transfer backend (NIXL, Mooncake, or MoRIIO). Most problems show up as an **imbalance between the two pools** or as **KV-transfer stalls**, so watch them as a pair rather than as a single aggregate.

### Key metrics for this path

| Signal | Why it matters for P/D | Where to look |
| -------- | ------------------------ | --------------- |
| Prefill worker utilization (`vllm:num_requests_running{pod=~".*prefill.*"}`) | Prefill is short and bursty. Sustained saturation here means prompts queue before decode can even start, inflating TTFT | [PromQL → Prefill/Decode](../../docs/operations/observability/promql.md#prefilldecode-disaggregation) |
| Decode KV cache utilization (`vllm:kv_cache_usage_perc{pod=~".*decode.*"}`) | Decode holds KV for the full generation. Above ~0.9 the decode pool preempts or rejects, so decode — not prefill — is usually the scaling bottleneck | [PromQL → Prefill/Decode](../../docs/operations/observability/promql.md#prefilldecode-disaggregation) |
| P/D decision ratio (`llm_d_epp_disagg_decision_total`) | Confirms the router is actually splitting prefill and decode (`decision_type="prefill-decode"`). A ratio drifting toward `decode-only` means requests are falling back to aggregated serving | [PromQL → Prefill/Decode](../../docs/operations/observability/promql.md#prefilldecode-disaggregation) |
| EPP scheduler e2e latency (`llm_d_epp_scheduler_e2e_duration_seconds`) | Rising scheduler latency with healthy pools points at the routing layer, not the model servers | [PromQL → Tier 1](../../docs/operations/observability/promql.md) |
| TTFT vs. ITL split (`vllm:time_to_first_token_seconds`, `vllm:inter_token_latency_seconds`) | TTFT regressions localize to prefill or KV transfer; ITL regressions localize to decode. Splitting them tells you which pool to investigate | [Metrics → vLLM](../../docs/operations/observability/model-server-metrics.md#vllm) |

> SGLang deployments expose the equivalent signals under `sglang:*` (`sglang:num_running_reqs`, `sglang:token_usage`); the PromQL reference lists both.

### Common failure modes

- **TTFT regression, decode healthy** — prefill pool is saturated or KV transfer is stalling. Check prefill utilization and TTFT together; if prefill is idle but TTFT is high, suspect the configured KV-transfer backend (NIXL, Mooncake, or another backend; see the [SGLang operations doc](../../docs/operations/disaggregation/sglang.md) for the prefill-side KV-strand caveat).
- **ITL regression, prefill healthy** — decode pool is the bottleneck. Check decode KV cache utilization; sustained values near 1.0 mean the decode role needs more replicas or a larger TP degree.
- **Both pools underutilized but latency high** — routing problem. Check the P/D decision ratio (`llm_d_epp_disagg_decision_total`) and EPP scheduler e2e latency (`llm_d_epp_scheduler_e2e_duration_seconds`) before touching the model servers.
- **`cks-mooncake`: no RDMA in pod** — check that `rdma/ib` appears in the node's allocatable resources (`kubectl describe node`) and that the RDMA device plugin is running.
- **`cks-mooncake`: MooncakeConnector fails to initialize** — verify that `mooncake-transfer-engine` is installed in the image (`pip show mooncake-transfer-engine` inside the pod) and that the bootstrap port is free.
- **`cks-mooncake`: KV transfer failures** — confirm that the prefill and decode pods can reach each other over the RDMA network.

For alert rules covering these signals, see [Alerting](../../docs/operations/observability/alerting.md).

## Cleanup

To remove the deployed components:

<!-- guide:cleanup.modelserver start -->
```bash
kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}
```
<!-- guide:cleanup.modelserver end -->

On DisaggregatedSet paths, deleting the set cascades to its LeaderWorkerSets, their pods, and per-slice Services. For TPU dynamic sub-slices, delete the overlay before removing any node pools so that Kueue releases the `Slice` resources it created.

<!-- guide:cleanup.rest start -->
```bash
helm uninstall ${GUIDE_NAME} -n ${NAMESPACE}

# only when MONITORING=true:
kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/recipes/modelserver/components/monitoring-pd --ignore-not-found=true
```
<!-- llm-d-cicd:skip start -->
```bash
kubectl delete namespace ${NAMESPACE}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:cleanup.rest end -->
