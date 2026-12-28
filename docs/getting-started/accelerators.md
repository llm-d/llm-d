# llm-d Accelerators

llm-d supports multiple accelerator vendors and we are expanding our coverage.

## Support

Maintainers for each accelerator type are listed below. See our well-lit path guides for details of deploying on each hardware type.

| Vendor | Models | Maintainers |
| --- | --- | --- |
| AMD | ROCm | Kenny Roche (<Kenny.Roche@amd.com>), Vincent Cave (<Vincent.Cave@amd.com>) |
| Biren | 166M | FengSibo (@fengsibo, <fengsiboacer@gmail.com>), Mengxuan Li (@archlitchi, <mengxuan.li@dynamia.ai>) |
| Enflame | GCU | Da Ma(@sea10094, <sea10094@gmail.com>), Mengxuan Li(@archlitchi, <mengxuan.li@dynamia.ai>) |
| CPU | x86_64 | Hongming Zheng (@ZhengHongming888, <hongming.zheng@intel.com>) |
| Google | [TPU](../infrastructure/providers/gke/README.md) | Edwin Hernandez (@Edwinhr716), Cong Liu (@liu-cong, <congliu.thu@gmail.com>) |
| Iluvatar | BI-V150 | ShiChun Yu, <shichun.yu@iluvatar.com>, Mengxuan Li(@archlitchi,<mengxuan.li@dynamia.ai>) |
| Intel | XPU | Yuan Wu (@yuanwu2017, <yuan.wu@intel.com>) |
| Hygon | HCU | kinglong08 (@kinglong08, <ise_longlong@163.com>), Mengxuan Li (@archlitchi, <mengxuan.li@dynamia.ai>) |
| MetaX | C500X, C600 | Lianjie Zhang (@lianjiezh, <lianjie.zhang@metax-tech.com>), Mengxuan Li (@archlitchi, <mengxuan.li@dynamia.ai>) |
| Moore Threads | MTT S5000 GPU | Jingzhi Xue (@gingerXue, <jingzhi.xue@mthreads.com>), Mengxuan Li (@archlitchi, <mengxuan.li@dynamia.ai>) |
| NVIDIA | GPU | Will Eaton (<weaton@redhat.com>), Greg (<grpereir@redhat.com>) |
| Rebellions | NPU | Jinmoo Seok (@rebel-jinmoo, <jinmoo_seok@rebellions.ai>), Minwook Ahn (@rebel-minwook, <minwook.ahn@rebellions.ai>), Minho Park (@rebel-minhopark, <minho.park@rebellions.ai>) |

## Requirements

We welcome contributions from accelerator vendors. To be referenced as a supported hardware vendor we require at minimum a publicly available container image that launches vLLM.

For integration into the well-lit paths our standard for contribution is higher, **requiring**:

- A named maintainer responsible for keeping guide contents up to date
- Manual or automated verification of the guide deployment for each release

> [!NOTE]
> We aim to increase our requirements to have active CI coverage for all hardware guide variants in a future release.

<!-- -->

> [!NOTE]
> The community can assist but is not responsible for keeping hardware guide variants updated. We reserve the right to remove stale examples and documentation with regard to hardware support.

## NVIDIA GPUs

NVIDIA GPUs are the default accelerator for all llm-d guides. Any NVIDIA GPU is supported, with the specific capabilities determined by the inference container image used. No special cluster configuration is required beyond the NVIDIA device plugin or DRA driver.

### CUDA Runtime and Driver Requirements

llm-d no longer builds its own CUDA images (`ghcr.io/llm-d/llm-d-cuda` is deprecated, see [#2338](https://github.com/llm-d/llm-d/issues/2338)). The NVIDIA GPU guides deploy the upstream model server images set in the [default image components](../../guides/recipes/modelserver/components/images/README.md), so the CUDA runtime, and with it the minimum driver, comes from the image you deploy. The current defaults, `vllm/vllm-openai` and `lmsysorg/sglang`, are built on **CUDA 13.0** for both amd64 and arm64. To check an image, read the `CUDA_VERSION` environment variable in its image config.

| CUDA Version | Minimum Driver |
| --- | --- |
| CUDA 13.x | R580 or newer |
| CUDA 12.x | R525 or newer |

Newer drivers keep running images built with older CUDA versions, so an R580+ driver runs both CUDA 12 and CUDA 13 images. See NVIDIA's [minor version compatibility](https://docs.nvidia.com/deploy/cuda-compatibility/minor-version-compatibility.html) table.

On NVIDIA Data Center GPUs (and select NGC Server Ready RTX SKUs), CUDA 13 images can also run on some older driver branches through [CUDA forward compatibility](https://docs.nvidia.com/deploy/cuda-compatibility/forward-compatibility.html); check NVIDIA's table for the branches that are supported. The vLLM image ships the forward compatibility libraries but leaves them off by default; see [running vLLM on systems with older CUDA drivers](https://docs.vllm.ai/en/latest/getting_started/installation/gpu/#running-on-systems-with-older-cuda-drivers) for how to enable them.

Some guides list driver prerequisites of their own, for example the [GPU driver notes of the wide expert parallelism guide on GKE](../../guides/wide-ep/modelserver/gpu/vllm/gke/README.md#gpu-driver). Check the prerequisites of the guide you deploy.

For the full CUDA/driver compatibility matrix, see the [CUDA Toolkit Release Notes](https://docs.nvidia.com/cuda/cuda-toolkit-release-notes/index.html).

## Google TPU

Google Cloud TPUs (v6e, v7) are supported when running on GKE. See the [GKE infrastructure provider docs](../infrastructure/providers/gke/README.md) for cluster setup.

On TPU7x, model servers can be scheduled onto dynamically formed sub-slices (`2x2x1` through `2x4x4`) instead of statically provisioned node pool topologies. See [TPU Dynamic Slicing on GKE](../infrastructure/providers/gke/README.md#tpu-dynamic-slicing-on-gke).

## AMD ROCm

AMD GPUs are supported via ROCm. The specific GPU models supported are determined by the inference container image. Depending on your cluster, the GPU resource is exposed as `amd.com/gpu` (AMD GPU device plugin — the default in the guides) or through a Dynamic Resource Allocation `ResourceClaimTemplate` (AMD GPU DRA driver, used by the `tiered-prefix-cache` AMD overlays). See the [AMD Instinct K8s Device Plugin](https://instinct.docs.amd.com/projects/k8s-device-plugin/en/latest/) or [AMD GPU Operator](https://instinct.docs.amd.com/projects/gpu-operator/en/latest/) documentation for cluster setup.

## Intel XPU

Intel Data Center GPU Max 1550 and Intel BMG GPUs (Battlemage G21) are supported. Intel XPU deployments use DRA with a unified accelerator type that automatically handles driver selection for both i915 and xe drivers.

For cluster prerequisites, ensure you have the [Intel Resource Drivers for Kubernetes](https://github.com/intel/intel-resource-drivers-for-kubernetes) installed.

### XPU with RDMA

For P/D disaggregation with RDMA-accelerated KV-cache transfer on Intel XPU, the following additional prerequisites apply:

- An RDMA DRA driver exposing the `dranet-rdma` device class (e.g., [Intel Network Operator for Kubernetes](https://github.com/intel/network-operator)).
- GPU-NIC PCIe alignment for optimal transfer performance.
- UCX transport configured with `ib,rc,ze_copy`.

The RDMA overlay (`modelserver/xpu/vllm/rdma/`) reuses the standard XPU vLLM base and adds one RDMA DRA claim per pod plus RDMA-specific UCX transport settings. See the [P/D Disaggregation guide](../../guides/pd-disaggregation/README.md) for deployment instructions.

## Iluvatar GPU

Iluvatar BI-V150 GPUs are supported via the CoreX runtime (Iluvatar's CUDA-compatible stack) with a vLLM fork and a vendor-specific NIXL connector (`IluNixlConnector`). Each board is dual-die (32&nbsp;GiB per die, 64&nbsp;GiB per board); with ix-device-plugin `splitboard: false`, `iluvatar.com/gpu` counts boards and vLLM parallel sizes count CUDA devices (2 per board).

The CoreX image defaults to eager unless `VLLM_ENFORCE_CUDA_GRAPH=1` is set. The P/D overlay serves `Qwen/Qwen3-32B` on 4 boards / 8 CUDA devices (1× TP=4 prefill + 1× TP=4 decode). The optimized-baseline overlay serves `deepseek-ai/DeepSeek-V4-Flash` on 4 boards / 8 CUDA devices (DP=8 + EP).

**UCX transport (required for P/D):**

`IluNixlConnector` transfers KV cache over NIXL/UCX with `kv_buffer_device=cuda` (KV stays in VRAM). UCX must be configured with CUDA-aware transports:

```yaml
- name: UCX_TLS
  value: "cuda_copy,cuda_ipc,tcp,self,posix,sysv"
- name: UCX_CUDA_IPC_ENABLE_SAME_PROCESS
  value: "y"
```

Without `cuda_copy`/`cuda_ipc`, UCX misdetects VRAM as host memory and the prefill engine crashes (SIGSEGV) during the KV read.

## Hygon HCU

Hygon Z100, K100, BW100, BW150, BW151, BW1000, BW1101, and BW1300 HCUs are supported for community-contributed paths. All types use the device plugin resource `hygon.com/hcunum`, the same SGLang image, and the `hygon` overlays; pods must be scheduled by `hami-scheduler`. The overlays were brought up on BW1000 (64&nbsp;GiB).
The SGLang image comes from the [`hygon-sglang` release component](../../guides/recipes/modelserver/components/images/hygon-sglang/release/kustomization.yaml). Download it from <https://sourcefind.cn/#/service-list>; the download requires a mainland China IP address.

P/D disaggregation uses SGLang with Mooncake over RoCE; see the [P/D Disaggregation guide](../../guides/pd-disaggregation/README.md) Hygon overlay (`modelserver/hygon/sglang/`). That overlay serves `Qwen3-32B` as one `DisaggregatedSet` with a prefill and a decode role, each TP=4, with `--model-path Qwen/Qwen3-32B`, and needs the [HCU device plugin](https://github.com/HYGON-AI/k8s-hcu-device-plugin) `v3.0.2` or newer.

The [optimized baseline](../../guides/optimized-baseline/README.md) overlay (`modelserver/hygon/sglang/`) serves `Qwen3-32B` colocated, two replicas at TP=4 (8 HCUs), with the same `--model-path`. Set `MODEL=Qwen3-32B` for both the P/D guide and the optimized baseline.

## MetaX GPU

MetaX C500X and C600 GPUs are supported for community-contributed well-lit paths. Both cards use the device plugin resource `metax-tech.com/gpu`, the [`metax-vllm` release image](../../guides/recipes/modelserver/components/images/metax-vllm/release/kustomization.yaml), and the `metax` overlays. Register and download the image from <https://developer.metax-tech.com/softnova/docker> before use; the registry does not serve this image anonymously.

P/D disaggregation uses vLLM `NixlConnector` over TCP; see the [P/D Disaggregation guide](../../guides/pd-disaggregation/README.md) MetaX overlay (`modelserver/metax/vllm/`). Set `ACCELERATOR_TYPE=metax` for either card.

## Enflame GCU

Enflame S60 GCUs are supported for a community optimized-baseline path. The vLLM image comes from the [`enflame-vllm` release component](../../guides/recipes/modelserver/components/images/enflame-vllm/release/kustomization.yaml). Download it from <https://egc.enflame-tech.com/#/containerDetail/TopsRider3.8.107_Image_S60> before use. The Enflame DRA driver must publish DeviceClass `gcu.gcu-dra.enflame.com`.

## Biren GPU

Biren 166M GPUs are supported for community-contributed well-lit paths. The device plugin must expose `birentech.com/gpu`; the P/D overlay also requests InfiniBand through an RDMA device plugin (`rdma/ib`).
The vLLM image comes from the [`biren-vllm` release component](../../guides/recipes/modelserver/components/images/biren-vllm/release/kustomization.yaml).
Download it from <https://developers.birentech.com/resources/images/detail/?tag=26.11.rc1-py310-pt2.9.0-vllm0.16.0-br1xx&digest=sha256%3Afdbef043dea25d99f6baccadf765a761080f24eef7413c0f31f0c8baa1ac151e&listReturn=%2Fresources%2Fimages%2F%3Fseries%3Dbr1xx%26family%3Dinfer%26arch%3Dx86_64&slug=birensupa-smartinfer-vllm> before use.

- [Optimized Baseline](../../guides/optimized-baseline/README.md) `modelserver/biren/vllm/` — co-located P+D, two `TP=8` replicas of Qwen3-32B.
- [P/D Disaggregation](../../guides/pd-disaggregation/README.md) `modelserver/biren/vllm/` — 1P+1D `NixlConnector` over RDMA (`UCX_TLS=rc_v`).

## Moore GPU

Moore Threads MTT S5000 GPUs are supported for community-contributed well-lit
paths. The device plugin must expose `mthreads.com/gpu`.

### vLLM

- **Colocated** (one 8-S5000-GPU node): [`guides/optimized-baseline/modelserver/mthreads/vllm/base`](../../guides/optimized-baseline/modelserver/mthreads/vllm/base/) — Qwen3-32B, TP=8.
- **P/D disaggregation** (one 8-S5000-GPU node): [`guides/pd-disaggregation/modelserver/mthreads/vllm/base`](../../guides/pd-disaggregation/modelserver/mthreads/vllm/base/) — 1P TP=4 + 1D TP=4, vLLM `MooncakeConnector` over TCP/MUSA. The [`rdma-sriov`](../../guides/pd-disaggregation/modelserver/mthreads/vllm/rdma-sriov/) overlay switches the same topology to RDMA over an SR-IOV VF.

### SGLang

- **Colocated** (one 8-S5000-GPU node): [`guides/optimized-baseline/modelserver/mthreads/sglang/base`](../../guides/optimized-baseline/modelserver/mthreads/sglang/base/) — Prefill and Decode in one process (`--tp 8 --ep 8`).
- **P/D disaggregation** (two 8-S5000-GPU nodes): [`guides/pd-disaggregation/modelserver/mthreads/sglang/base`](../../guides/pd-disaggregation/modelserver/mthreads/sglang/base/) — 1P+1D, each TP=8, Mooncake KV transfer.

See the [P/D Disaggregation guide](../../guides/pd-disaggregation/README.md) and the [optimized-baseline guide](../../guides/optimized-baseline/README.md).

## Rebellions NPU

Rebellions NPUs are supported through `vllm-rbln`, an out-of-tree vLLM platform
plugin that registers on the `vllm.platform_plugins` entry point, shipped in a publicly
pullable container image. The optimized-baseline overlay (`modelserver/npu/vllm/`)
serves `openai/gpt-oss-120b` on two replicas of one NPU each, so the router balances
across two model servers.

**Cluster prerequisites:**

- [RBLN NPU Operator](https://docs.rbln.ai/latest/software/system_management/kubernetes/about_npu_operator.html),
  which installs the driver and the `npu.rebellions.ai` DRA DeviceClass
- Kubernetes 1.34 with the `resource.k8s.io/v1` DRA APIs

**Device allocation.** NPUs are requested through DRA, not an extended resource. One
DeviceClass serves every Rebellions product, so a claim reaches a specific NPU only by
filtering on `productName` in a CEL selector — see
`resource-claim-template.yaml` in the overlay. Omitting the selector lets the claim bind to
a different Rebellions product than the guide was measured on.

**NUMA alignment.** This overlay claims one NPU and no NIC, so it sets no
`resource.kubernetes.io/numaNode` match constraint — such a constraint needs two or more
requests in one claim to bind together.

**Layer the NPU router values.** The runtime reuses prefixes in 512-token sub-blocks of
each 4096-token KV block, but its `vllm:cache_config_info` reports `prefix_match_unit` as
`None`, so the router's autotune would hash prompts at 4096 tokens and find no shared
prefix in a shorter one. Apply
[`router/npu.rbln.values.yaml`](../../guides/optimized-baseline/router/npu.rbln.values.yaml)
after the guide's own values: it turns autotune off, matches at 512 tokens, and sets the
`peakPrefillThroughput` measured on this NPU.

**Set `MODEL` when running the guide's steps.** The overlay pins
`openai/gpt-oss-120b`, while the guide defaults `MODEL` to `Qwen/Qwen3-32B`. Export
`MODEL=openai/gpt-oss-120b` so the validation and benchmark steps address the served model.

**Out of scope for this release:** [fast model actuation](../../guides/fast-model-actuation/README.md),
because the runtime does not support sleep and wake; LoRA adapters; and multimodal models,
which on this runtime need a code path that cannot run alongside a KV connector.

**Verification.** The maintainers listed above stand up the optimized-baseline overlay once
per llm-d release tag against the release image and record the result.

## CPU Inferencing

CPU-only inference is supported for deployments without GPU accelerators. This expects 4th Gen Intel Xeon processors (Sapphire Rapids) or later, or equivalent AMD processors. Each replica requires a minimum of 64 CPU cores and 64GB RAM.

**Set `MODEL` when running the guide's steps.** The CPU overlay serves
`Qwen/Qwen3-1.7B`, while the guide defaults `MODEL` to `Qwen/Qwen3-32B`. Export
`MODEL=Qwen/Qwen3-1.7B` so the validation and benchmark steps address the served model.

## Huawei Ascend

The Ascend community profiles load `Qwen/Qwen3-32B` on one Linux ARM64 node. Set `MODEL=Qwen3-32B` for requests.
[Optimized Baseline](../../guides/optimized-baseline/README.md#2-deploy-the-model-server) uses one vLLM replica at TP=2.
[P/D Disaggregation](../../guides/pd-disaggregation/README.md#2-deploy-the-model-server) uses one Prefill and one Decode at TP=2 per role with Mooncake for vLLM or MemFabric for SGLang.

| `ACCELERATOR_TYPE` | Optimized Baseline | P/D Disaggregation |
| --- | --- | --- |
| `ascend/910b3` | Two whole NPUs | Four whole NPUs (two per role) |
| `ascend/910c` | One dual-die Atlas A3 card | Two dual-die Atlas A3 cards (one per role) |
