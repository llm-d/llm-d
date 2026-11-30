# P/D Disaggregation

Prefill/decode (P/D) disaggregation splits inference into separate **prefill** and **decode** pools. Prefill pods process the prompt and produce its KV cache; decode pods pull that KV cache over a KV transfer connector (NIXL by default) and generate the output tokens. The two pools scale independently, so heavy prompts never stall token generation.

For why P/D disaggregation helps, how requests flow between the two pools, and tuning guidance, see [Disaggregated Serving](../../docs/architecture/disaggregation/pd-disaggregation.md).

## Choose a guide

llm-d drives the two phases of a request in one of two ways. Each has its own guide:

| | [Coordinator](coord/README.md) | [Routing sidecar](sidecar/README.md) |
| --- | --- | --- |
| Who drives the phases | A standalone Coordinator service runs a `prefill → decode` pipeline per request and calls the router once per phase | A routing sidecar in front of each decode engine: the request lands on the decode pod, whose sidecar sends the prompt to the prefill pod and then decodes locally |
| When the decode pod is picked | After prefill has finished, based on the pool's state at that time | Together with the prefill pod, in one scheduling cycle, before prefill starts |
| Router | One EPP with the `header-profile-handler`, or one EPP per phase (see [Coordinator Disaggregation](../coord-disaggregation/README.md)); Gateway Mode, with Standalone Mode coming | One EPP with the `disagg-profile-handler`; Standalone or Gateway Mode |
| Model servers | vLLM; SGLang support is coming | vLLM and SGLang |

Both guides deploy the prefill and decode roles as one [`DisaggregatedSet`](https://lws.sigs.k8s.io/docs/concepts/disaggregatedset/) and use the same prefill and decode scheduling profiles.

To decide between them, see [When to use the Coordinator](../coord-disaggregation/README.md#when-to-use-the-coordinator) in the Coordinator Disaggregation guide.

## Prerequisites

Both guides list their full prerequisites; these cluster requirements are shared by both:

- The [LeaderWorkerSet controller](https://lws.sigs.k8s.io/docs/installation/) `v0.11.1` or newer with the `DisaggregatedSet` API enabled (`--set enableDisaggregatedSet=true` when installing with Helm). Each guide's environment step installs it.
- Prefill and decode pods exchange KV cache over the network, so place them on nodes connected by a high-bandwidth fabric. NIXL works over TCP, but RDMA networking (InfiniBand, RoCE, EFA) is **highly recommended** for production.

### Platform prerequisites

Each guide selects the platform with `INFRA_PROVIDER`. `base`, `nixl/base`, `moriio/base`, and the TPU and community accelerators need nothing beyond the accelerator's device plugin (see the [sidecar guide's model server tabs](sidecar/README.md#2-deploy-the-model-server)); the other platforms need:

| Accelerator | `INFRA_PROVIDER` | Cluster requirements | Setup |
| --- | --- | --- | --- |
| NVIDIA GPU | `gke`, `gke/a4x`, `gke/a4xmax` | GPU DRA (manual node labels and driver install, not yet GKE-managed) and managed DRANET for RoCE; `gke` targets A3/A4, `gke/a4x` / `gke/a4xmax` target A4X / A4X Max (GB200 / GB300); DRANet must support hairpin (same-node) and cross-rail (inter-node multi-rail) routing | [GKE: GPU DRA and DRANET](../../docs/infrastructure/providers/gke/README.md#gpu-dynamic-resource-allocation-dra-and-dranet-roce-on-gke), [GKE A4X setup](../../docs/infrastructure/providers/gke/README.md#gke-a4x-gb200-setup) |
| | `coreweave` | An RDMA device plugin exposing `rdma/ib` inside pods (one per pod); a default StorageClass supporting `ReadWriteMany` for the model cache PVC | [CoreWeave](../../docs/infrastructure/providers/coreweave/README.md), [RDMA resources](../../docs/infrastructure/rdma/README.md#rdma-resources-and-capabilities) |
| | `cks-mooncake` | vLLM only. GPUs via `nvidia.com/gpu`; InfiniBand devices exposed inside pods via an `rdma/ib` device plugin (NVIDIA Network Operator, Multus with SR-IOV, or equivalent); a vLLM image with `mooncake-transfer-engine` (the standard image may not include it); `VLLM_MOONCAKE_BOOTSTRAP_PORT` (default `8998`) unique per co-located instance. Configures `MooncakeConnector` transport only, not Mooncake Store | [RDMA resources](../../docs/infrastructure/rdma/README.md#rdma-resources-and-capabilities), [verify RDMA in a pod](../../docs/infrastructure/rdma/README.md#2-inter-pod-network), [Mooncake installation](https://kvcache-ai.github.io/Mooncake/) |
| | `aws` | `p5en.48xlarge` nodes with the EFA device plugin exposing `vpc.amazonaws.com/efa` | [AWS EFA notes](../../docs/infrastructure/rdma/README.md#aws-efa-deprecated---use-upstream-aws-images) |
| AMD GPU | `nixl/oci` | OKE `BM.GPU.MI300X.8` nodes; NVIDIA Network Operator SR-IOV VFs as `nvidia.com/sriov-rdma-vf`, with a `sriov-rdma-vf` SriovNetwork in namespace `default` | [RDMA resources](../../docs/infrastructure/rdma/README.md#rdma-resources-and-capabilities) |
| | `nixl/tensorwave` | An RDMA device plugin exposing `rdma/ib` inside pods | [RDMA resources](../../docs/infrastructure/rdma/README.md#rdma-resources-and-capabilities) |
| Intel XPU | `rdma` | A network DRA driver publishing a `dranet-rdma` DeviceClass with RDMA-capable NICs (`dra.net` `rdma` attribute); each claim aligns the NIC with its GPU's PCIe root | [RDMA resources](../../docs/infrastructure/rdma/README.md#rdma-resources-and-capabilities) |

### Intel XPU with RDMA

The RDMA overlay ([`sidecar/modelserver/xpu/vllm/rdma/`](sidecar/modelserver/xpu/vllm/rdma/)) carries KV-cache transfer on Intel XPU over RDMA instead of TCP. It requires:

- An RDMA DRA driver exposing the `dranet-rdma` device class (e.g., [Intel Network Operator for Kubernetes](https://github.com/intel/network-operator)).
- GPU-NIC PCIe alignment for optimal transfer performance.
- UCX transport configured with `ib,rc,ze_copy`.

The overlay reuses the standard XPU vLLM base and adds one RDMA DRA claim per pod plus RDMA-specific UCX transport settings. Deploy it with `ACCELERATOR_TYPE=xpu` and `INFRA_PROVIDER=rdma` in the [sidecar guide](sidecar/README.md).

## Layout

```
guides/pd-disaggregation/
  modelserver/      model servers shared by both guides, with no routing sidecar
    gpu/vllm/base/                    prefill + decode DisaggregatedSet on NVIDIA GPU
    gpu/vllm/components/gke/          GPU DRA + DRANet RoCE, used by both guides' gke overlays
    tpu/v7-dynamic-slice/vllm/base/   prefill + decode DisaggregatedSet on TPU7x sub-slices
  sidecar/          guide.yaml, README.md, router/,
    modelserver/    every overlay of the sidecar guide: gpu/vllm and tpu/v7-dynamic-slice/vllm
                    add the routing sidecar to the shared base (components/routing-sidecar);
                    the other accelerators include it directly
  coord/            guide.yaml, README.md, router/, coordinator/,
    modelserver/    gpu/vllm/{base,gke} and tpu/v7-dynamic-slice/vllm/gke over the shared base
```
