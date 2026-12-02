# Disaggregated Serving

## Functionality

Disaggregated serving separates the **prefill** and **decode** stages of LLM inference onto different model server instances, enabling:

* **Specialization of P and D** - LLM inference is composed of two distinct phases of inference - prefill (FLOPs-bound) and decode (memory bandwidth-bound). Disaggregation enables specialization, e.g. using a larger TP for the memory-bound decoding phase while a smaller TP for the computation-bound prefill phase.
* **Avoidance of Request Interference** - For long context requests, prefills can slow down processing of existing requests in the decode phase. Separating the prefill phase of these long requests into dedicated prefill instances allows the ongoing decoding requests to be efficiently processed without being blocked by these long prefills, improving quality-of-service.
* **Compatibility with DP/EP** - For DP/EP deployments of Mixture of Experts models, disaggregated serving is essential to avoid pipeline bubbles and leveraging the specialized "MaskedGEMM" format for decode.

These benefits are largest for long-context workloads (e.g. 10:1 ISL:OSL) and medium-to-large models; see [When to use P/D and how to tune it](#when-to-use-pd-and-how-to-tune-it).

An implementation of disaggregated serving requires two key components:

* **Request Flow Orchestration** - select and route the requests to the correct prefill and decode pods
* **Efficient KV Transfer** - transfer the KV cache from the P instance to the D instance, typically over RDMA

> [!NOTE]
> Disaggregated Serving requires high performance (RDMA) interconnects between nodes for efficient KV transfer. Without RDMA, NIXL falls back to TCP for transfer which is not efficient and should only be used for testing and development.

## Request Flow Orchestration

<p align="center">
  <picture>
    <img src="../../assets/pd-disaggregation.svg" alt="P/D Disaggregation">
  </picture>
</p>

Prefill and decode instances run as separate roles that are all part of the same `InferencePool`:

* The **prefill** role runs the prefill instances, labeled with `llm-d.ai/role=prefill`.
* The **decode** role runs the decode instances, labeled with `llm-d.ai/role=decode`. These pods have a routing proxy sidecar in front of the engine.

llm-d's EPP supports the concept of P/D disaggregation by selecting a prefill and decode worker pair, using these labels to tell the two roles apart, with the following request flow:

```mermaid
sequenceDiagram
    participant Client
    participant Proxy
    participant EPP
    participant DSidecar as Routing Sidecar
    participant DWorker as Decode Worker
    Note over DSidecar,DWorker: Same Pod
    participant PWorker as Prefill Worker

    Client->>Proxy: Request
    Proxy-->>EPP: Run EPP protocol
    EPP-->>Proxy: Selects P Worker and D Worker
    Proxy->>DSidecar: Request
    DSidecar->>PWorker: Request with max_tokens=1, do_remote_decode=True
    PWorker-->>PWorker: Run prefill
    PWorker->>DSidecar: Response with KVTransferParams
    DSidecar->>DWorker: Request with KVTransferParams and do_remote_prefill=True
    DWorker-->>PWorker: Pull KV Cache (NIXL RDMA)
    PWorker-->>PWorker: Release KV Cache
    DWorker-->>DWorker: Run decodes
    DWorker->>DSidecar: Response
    DSidecar->>Proxy: Response
```

Next we will discuss the design of the EPP and Routing Sidecar for disaggregated serving.

### EPP

The llm-d EPP supports disaggregation via the `disagg-profile-handler`.

> [!NOTE]
> Rather than hardcoding a single scheduling algorithm, the EPP delegates execution to one or more `Profile Handlers`, each of which represents a complete scheduling strategy. They can be thought of as "the dispatcher", which maps each incoming inference request to the right scheduling strategy before the scorers and pickers do their work of selecting the actual endpoint. By default, llm-d uses the `single-profile-handler` for simple aggregated serving.

When configured with `disagg-profile-handler`, the EPP processes requests in the following steps:

* `proxy` forwards request metadata to the EPP.
* `disagg-profile-handler` runs the `decode-profile`, which executes the `filter`, `score`, `pick` scheduler profile to select D endpoint.
* `disagg-profile-handler` consults the `decider` — given how much of the prompt is cached on D, should this request run disagg?
* If `no`: `disagg-profile-handler` returns only the D endpoint to the `proxy`
* If `yes` (large uncached suffix), `disagg-profile-handler` also runs the `prefill-profile`, which executes the `filter`, `score`, `pick` scheduler profile to select the P endpoint and returns both the P and D endpoints to the proxy.

The flow looks like this:

```mermaid
sequenceDiagram
    participant Proxy
    box EPP
        participant Disagg-Profile-Handler
        participant Decider
        participant Decode-Profile
        participant Prefill-Profile
    end

    Proxy-->>Disagg-Profile-Handler: Request
    Disagg-Profile-Handler-->>Decode-Profile: Request
    Decode-Profile-->>Decode-Profile: Filter, Score, Pick
    Decode-Profile-->>Disagg-Profile-Handler: D Endpoint
    Disagg-Profile-Handler-->>Decider: Num uncached tokens on D
    Decider-->>Disagg-Profile-Handler: [do-pd] BOOL
    opt do-pd=FALSE
        Disagg-Profile-Handler-->>Proxy: D Endpoint
    end

    Disagg-Profile-Handler-->>Prefill-Profile: Request
    Prefill-Profile-->>Prefill-Profile: Filter, Score, Pick
    Prefill-Profile-->>Disagg-Profile-Handler: P Endpoint
    Disagg-Profile-Handler-->>Proxy: D, P Endpoint
```

In this way, disaggregated serving functionality composes with the existing set of scheduling functionality, enabling use of the existing set of scorers for prefix and load aware routing in the disaggregated setting.

Note that both the prefill and decode endpoints are part of one `InferencePool`. The `decode-profile` and `prefill-profile` are responsible for selecting only D workers or P workers in the `filter` step. llm-d uses the label `llm-d.ai/role` with the following values to filter:

* `prefill` → prefill-only pods
* `decode` → decode-capable pods
* `prefill-decode` → pods capable of both prefill and decode

> [!NOTE]
> To use a different label key, replace the role-specific filters with named `label-selector-filter` plugins in the `prefill` and `decode` profiles. Apply the same labels to the model-server Pods and keep the profile names `prefill` and `decode`; the `disagg-profile-handler` uses those names when it selects the profile.

The guides label monolithic (single-stage) model servers `prefill-decode`, since they run both phases. A pod labeled `decode` is treated as decode-only: with `addEstimatedOutputTokens: true`, the `inflight-load-producer` charges it only the estimated output when a prefill worker takes the prompt.

> [!NOTE]
> Monolithic guide deployments created before this change carry `llm-d.ai/role: decode`, including in the Deployment's selector. A Deployment's selector is immutable, so `kubectl apply` of the updated manifests fails with `field is immutable`: delete the model server Deployment (for example `kubectl delete deployment -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME},llm-d.ai/role=decode`) and apply again, or use `kubectl replace --force`.
> Either way the model server is unavailable until the new pods are Ready. Fresh installs are unaffected, and multi-host `LeaderWorkerSet` deployments only change their pod labels, so they upgrade in place.

### Routing Proxy Sidecar

The Routing Proxy is deployed as a sidecar in each decode pod, with a two-fold role:

* Facilitate the multi-step inference request
* Mutate the requests to follow each model server's KV transfer protocol

#### Request Flow

When a request arrives, the sidecar inspects a routing header set by the proxy:

| Header | Purpose |
| --- | --- |
| `x-llm-d-prefiller-host-port` | One or more prefill pod addresses (comma-separated or multi-value) |

Based on which headers are present, the sidecar selects one of two execution paths:

1. **Prefiller → Decoder (P/D)** — The standard disaggregated path. The request is sent to a remote prefiller, KV transfer metadata is collected, and the enriched request is forwarded to the local decoder.
2. **Decoder-only** — No routing headers present; the request is proxied directly to the local model server instance.

All non-completion routes (`GET /health`, and any other path) pass through to the decoder unchanged.

#### KV Transfer Protocol

vLLM and SGLang use slightly different protocols for KV Transfer between the P and D instance, inserting additional parameters in the body of the requests to facilitate the transfer:

* **vLLM** (`nixlv2`, default) — A two-phase sequential protocol. The sidecar sends a prefill request with `kv_transfer_params` containing remote-decode metadata, and `max_tokens=1` to suppress output. It captures the KV transfer parameters from the prefiller's response and injects them into the decode request before forwarding it to the local decoder. If the prefiller returns a server error, the sidecar falls back to decoder-only mode (client errors are not retried).
* **SGLang** (`sglang`) — Uses a concurrent prefill/decode model. Instead of waiting for prefill to complete, the sidecar injects bootstrap coordination parameters (`bootstrap_host`, `bootstrap_port`, `bootstrap_room`) into both requests, fires the prefill asynchronously in a goroutine (with `context.WithoutCancel` to prevent premature cancellation), and immediately sends the decode request synchronously. The decoder and prefiller coordinate KV transfer out-of-band via the bootstrap room.

## Efficient KV Transfer

In addition to the **Request Flow Orchestration** which coordinates the metadata and RPC calls to each instance, efficient **KV Transfer** (which moves the KVs from the P instance to the D instance) is critical to a high performance disaggregated deployment.

vLLM and SGLang both support multiple KV transfer engines - in llm-d we currently focus on NIXL.

### NIXL Integration

[NVIDIA Inference Transfer Library (NIXL)](https://github.com/ai-dynamo/nixl) accelerates point to point communications in AI inference frameworks.

NIXL provides a standardized API for transferring memory between remote instances offering multiple backends (e.g. UCX, UCCL, libfabric) each of which support multiple underlying transports (NVLink, RoCE, IB, EFA, etc).

| | IB | RoCE | TCP-X | EFA |
| --- | :---: | :---: | :---: | :---: |
| **UCX** | ✓ | ✓ | | |
| **UCCL** | ✓ | ✓ | ✓ | ✓ |
| **libfabric** | | | | ✓ |

> [!NOTE]
> UCX also supports transfer via TCP and NVLINK. TCP is extremely slow and is targeted for local development. NVLINK transfer is used for local development and cannot be used in Kubernetes deployments as it cannot cross pod boundaries.

### Direct KV Cache Transfer

vLLM and SGLang both reserve RAM ahead of time for KV cache memory. NIXL directly registers this KV cache memory and transfers the data directly between the KV caches. This avoids the need for additional buffers and memory management. With GPUDirect RDMA enabled (GPU memory registered with NIC), the transfers bypass the CPU, enabling high throughput, low latency transfers.

```text
┌─────────────────────────────┐              ┌─────────────────────────────┐
│          NODE 1             │              │          NODE 2             │
│                             │              │                             │
│  ┌───────────────────────┐  │              │  ┌───────────────────────┐  │
│  │     Prefill Pod       │  │              │  │     Decode Pod        │  │
│  │                       │  │              │  │                       │  │
│  │  ┌─────────────────┐  │  │              │  │  ┌─────────────────┐  │  │
│  │  │ KV Cache (VRAM) │  │  │              │  │  │ KV Cache (VRAM) │  │  │
│  │  └────────┬────────┘  │  │              │  │  └────────┬────────┘  │  │
│  │           │           │  │              │  │           │           │  │
│  └───────────┼───────────┘  │              │  └───────────┼───────────┘  │
│              │              │              │              │              │
│              ▼              │              │              ▼              │
│  ┌───────────────────────┐  │   Network    │  ┌───────────────────────┐  │
│  │         NIC           │  │              │  │         NIC           │  │
│  │  InfiniBand / RoCE    │──┼──────────────┼──│  InfiniBand / RoCE    │  │
│  └───────────────────────┘  │              │  └───────────────────────┘  │
│                             │              │                             │
└─────────────────────────────┘              └─────────────────────────────┘
```

## When to use P/D and how to tune it

P/D disaggregation provides more flexibility in navigating the trade-off between throughput and interactivity ([ref](https://arxiv.org/html/2506.05508v1)).
In particular, due to the elimination of prefill interference to the decode phase, P/D disaggregation can achieve lower inter token latency (ITL), thus improving interactivity. For a given ITL goal, P/D disaggregation can benefit overall throughput by:

* Specializing P and D workers for compute-bound vs latency-bound workloads
* Reducing the number of copies of the model (increasing KV cache RAM) with wide parallelism

However, P/D disaggregation is not a target for all workloads. We suggest exploring P/D disaggregation for workloads with:

* Medium-large models (e.g. gpt-oss-120b)
* Longer input sequence lengths (e.g 10k ISL | 1k OSL, not 200 ISL | 200 OSL)
* Sparse MoE architectures with opportunities for wide-ep

As you tune your P/D deployments, we suggest focusing on the following parameters:

* **Heterogeneous Parallelism**: deploy P workers with less parallelism and more replicas and D workers with more parallelism and fewer replicas, see the TP ratio warning below.
* **xPyD Ratios**: tune the ratio of P workers to D workers to ensure balance for your ISL|OSL ratio, scaling the two roles independently. For example, 8 TP=1 prefill pods and 2 TP=4 decode pods (16 GPUs) suit a 5k ISL | 250 OSL workload on gpt-oss-120b. In the [P/D Disaggregation guide](../../../guides/pd-disaggregation/README.md), set the per-role `replicas` in the NVIDIA GPU [DisaggregatedSet](../model-server-orchestration/disaggregatedset.md) (`disaggregatedset.yaml`), or `replicas` in the other overlays' `patch-prefill.yaml` / `patch-decode.yaml`.

> [!WARNING]
> The NixlConnector has known issues and limitations around TP ratio direction and stale agent caching after prefill pod restarts. See [Known NIXL Connector Issues and Limitations](../../operations/disaggregation/vllm.md#known-nixl-connector-issues-and-limitations) for details.

## Operations

Disaggregated serving introduces operational considerations that are specific to each model server's KV transfer mechanism: dynamic connections, request cancellation, fault tolerance, and rollouts. See the workload and operations guides:

* [DisaggregatedSet](../model-server-orchestration/disaggregatedset.md) — Workload controller managing multi-role topologies as versioned slices.
* [LeaderWorkerSet (LWS)](../model-server-orchestration/leaderworkerset.md) — Pod group controller for multi-node accelerator workloads.
* [Disaggregated Serving: Operations (DisaggregatedSet)](../../operations/disaggregation/disaggregatedset.md)
* [Disaggregated Serving: Operations (vLLM)](../../operations/disaggregation/vllm.md)
* [Disaggregated Serving: Operations (SGLang)](../../operations/disaggregation/sglang.md)
