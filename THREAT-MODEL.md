# llm-d Threat Model

This document describes the initial threat model for the `llm-d` distributed inference stack, aligned with the [OSSF Security Insights threat-model guidance](https://github.com/ossf/security-insights) and the core request-path components in [COMPONENTS.md](COMPONENTS.md). To report a suspected vulnerability privately, follow [SECURITY.md](SECURITY.md).

## 1. Scope and Trust Boundaries

The scope covers the core request and data paths across a Kubernetes `llm-d` deployment:

- **L7 Proxy / Gateway**: Accepts client HTTP/gRPC inference requests and invokes the Endpoint Picker (EPP) over Envoy `ext-proc` ([Proxy](docs/architecture/router/proxy.md)).
- **Endpoint Picker (EPP)**: Handles request parsing, flow control, scheduling, and KV-cache indexing inside `llm-d-router` ([EPP](docs/architecture/router/epp.md), [KV-Cache Indexer](docs/architecture/kv-management/kv-indexer.md)).
- **Decode Routing Sidecar**: Runs in decode pods for Prefill/Decode (P/D) disaggregation, forwarding prefill requests and coordinating KV transfer metadata ([Disaggregated Serving](docs/architecture/disaggregation/pd-disaggregation.md)).
- **Model Servers**: Accelerator-backed engines (`vLLM`, `SGLang`, TensorRT-LLM) that execute prefill/decode, emit ZMQ `KVEvents`, and transfer KV blocks over NIXL (RDMA or TCP) ([Model Servers](docs/architecture/model-servers/README.md)).
- **Batch Gateway and Async Processor**: OpenAI-compatible batch API (`/v1/files`, `/v1/batches`) backed by PostgreSQL and object/file storage, plus queue-driven dispatch over Redis/Valkey or SQL queues ([Batch Gateway](docs/architecture/batch/batch-gateway.md), [Async Processor](docs/architecture/batch/async-processor.md)).

<p align="center">
  <picture>
    <img src="docs/assets/threat-model.svg" alt="llm-d Trust Boundaries and Threat Map (T1-T7)" />
  </picture>
</p>

## 2. Assets and Threat Actors

### Assets

- **Prompt, completion, and batch payloads**: User inputs, RAG context, tool outputs, and generated text moving through the proxy, EPP, sidecars, batch storage, and async queues.
- **KV-cache state**: Active and offloaded attention blocks in GPU VRAM, Host DRAM, local NVMe, or shared filesystems, plus the EPP KV-cache index mapping block hashes to pods.
- **Model weights and LoRA adapters**: Loaded base parameters and tenant or domain adapters on model servers.
- **Routing and scheduling control signals**: `InferencePool` and `InferenceObjective` resources, EPP flow-control headers (`x-llm-d-*` and deprecated `x-gateway-*` / `x-slo-*` aliases), `x-llm-d-prefiller-host-port`, and `KVEvents`.
- **Cluster credentials and tokens**: Kubernetes ServiceAccount tokens (such as decode sidecar RBAC for `InferencePool` and pod watch) and storage/database credentials for Batch Gateway and Async Processor.

### Threat Actors

- **Unauthenticated or authenticated external API clients**: Callers sending crafted prompts, spoofed control headers, or high-volume bursts across the ingress boundary.
- **Malicious or compromised tenant**: An authorized user on a shared `InferencePool` attempting priority starvation, cross-tenant KV-cache timing probing, or unauthorized batch file access.
- **Compromised in-cluster peer**: A pod on the same Kubernetes network attempting direct requests to decode sidecars, EPP ZMQ sockets, model servers, or internal queues.
- **Supply-chain or configuration attacker**: An actor introducing poisoned model artifacts, unsafe container images, or misconfigured gateway rules.

## 3. Trust Boundaries and Controls

The table maps threat IDs `T1` through `T7` from the diagram to current `llm-d` behavior, required operator controls, and tracked work.

| ID | Boundary & Threat | Current `llm-d` Behavior | Required Operator Control | Tracking |
| :--- | :--- | :--- | :--- | :--- |
| **T1** | **Ingress control header injection**: External clients self-assert priority bands, fairness IDs, target models, or SLO deadlines to escalate priority, trigger in-flight eviction (`enableEviction: true`), or starve non-SLO traffic. | EPP reads `x-llm-d-inference-objective`, `x-llm-d-inference-fairness-id`, `x-llm-d-model-name-rewrite`, `x-llm-d-slo-ttft-ms`, `x-llm-d-slo-tpot-ms`, and five deprecated read aliases (`x-gateway-inference-objective`, `x-gateway-inference-fairness-id`, `x-gateway-model-name-rewrite`, `x-slo-ttft-ms`, `x-slo-tpot-ms`) ([EPP HTTP Headers](docs/api-reference/epp-http-headers.md), [Flow Control](docs/architecture/router/flow-control.md)). | Strip both `x-llm-d-*` and deprecated `x-gateway-*` / `x-slo-*` headers at a trusted upstream auth gateway, then inject verified values from authenticated identity. | Documented in [Flow Control](docs/architecture/router/flow-control.md) and [EPP HTTP Headers](docs/api-reference/epp-http-headers.md) |
| **T2** | **Proxy-to-EPP fail-open bypass**: During an EPP outage or crash, the proxy bypasses flow control, fairness, and saturation gating and routes directly to model servers. | Shared router recipes default to `router.inferencePool.failureMode: "FailOpen"` ([base.values.yaml](guides/recipes/router/base.values.yaml)) and standalone service mode defaults to `router.proxy.failOpen: true` ([Router Operations](docs/operations/components/router.md)). | Set `FailClose` (`failOpen: false`) where strict admission control and multi-tenant isolation take precedence over pass-through availability; run multi-replica EPP HA. | Documented in [Flow Control](docs/architecture/router/flow-control.md) |
| **T3** | **Decode routing sidecar SSRF**: An in-cluster peer reaches a decode pod sidecar port directly and sets `x-llm-d-prefiller-host-port` to proxy requests to arbitrary hosts. | EPP strips the header on the gateway path, but without `--enable-ssrf-protection` the sidecar accepts arbitrary host-port values from direct in-cluster callers ([Disaggregated Serving](docs/architecture/disaggregation/pd-disaggregation.md)). | Enable `--enable-ssrf-protection` with `InferencePool` allowlisting, scope the sidecar ServiceAccount RBAC to its namespace, mount the token only in the sidecar, and restrict pod ingress with `NetworkPolicy`. | [llm-d#3043](https://github.com/llm-d/llm-d/issues/3043), [llm-d#3401](https://github.com/llm-d/llm-d/pull/3401) |
| **T4** | **ZMQ `KVEvents` pod identity spoofing**: A rogue in-cluster publisher injects forged `BlockStored` or `AllBlocksCleared` events to poison the EPP prefix-cache index and steer routing. | Pod-discovery mode (`kvEventsConfig.discoverPods: true`, default) binds identity to the dialed pod endpoint. Centralized mode (`kvEventsConfig.zmqEndpoint: tcp://0.0.0.0:5557`) trusts the event topic string for pod identity ([KV-Cache Indexer](docs/architecture/kv-management/kv-indexer.md)). | Prefer pod-discovery mode over centralized mode, and restrict ZMQ port access (`:5557`) to authorized model-server and EPP pods via `NetworkPolicy`. | [llm-d-router#4105](https://github.com/llm-d/llm-d-router/issues/4105) |
| **T5** | **In-cluster data plane & NIXL KV transfer interception**: Prompts, completions, and raw KV-cache VRAM blocks traverse in-cluster HTTP/gRPC or RDMA/TCP links in cleartext. | TLS is partially supported across EPP and sidecar paths, while end-to-end encryption across Client, Proxy, EPP, Sidecar, Model Servers, and NIXL KV transfers is not enforced everywhere. | Enforce mTLS via service mesh or gateway/cluster PKI on HTTP/gRPC hops and isolate RDMA/RoCE/InfiniBand fabrics on dedicated tenant or cluster networks. | [llm-d-router#1320](https://github.com/llm-d/llm-d-router/issues/1320) |
| **T6** | **Shared-pool KV-cache timing side channels**: On a shared `InferencePool`, one tenant probes Time-To-First-Token (TTFT) latency to infer whether another tenant cached a matching prompt prefix. | KV-cache block keys hash `(base model or LoraName, parent hash, token chunk, multimodal extra_keys)` with no tenant identifier ([KV-Cache Indexer](docs/architecture/kv-management/kv-indexer.md)). | Isolate sensitive tenants into separate `InferencePool` deployments and separate tiered KV offload storage, or disable cross-tenant prefix sharing where tenant boundaries are strict. | Open architectural gap |
| **T7** | **Batch Gateway & Async queue tenant spoofing or exposure**: Direct callers forge `X-MaaS-Username`, or compromised peers access Redis/Valkey queues, PostgreSQL, or shared batch file storage. | Batch Gateway requires `X-MaaS-Username` from an upstream auth proxy (`allowAnonymousTenant=true` is local-dev only), filters queries by tenant ID, and hashes file paths by tenant ([Batch Gateway](docs/architecture/batch/batch-gateway.md)). | Never expose Batch Gateway directly to clients; keep `allowAnonymousTenant=false`; enforce authentication, TLS, and `NetworkPolicy` on PostgreSQL, Redis/Valkey, and S3/GCS/PVC storage. | Documented in [Batch Gateway](docs/architecture/batch/batch-gateway.md) and [Async Processor](docs/architecture/batch/async-processor.md) |

## 4. Security Assumptions and Out-of-Scope Boundaries

`llm-d` orchestrates inference routing, disaggregation, KV-cache management, and batch dispatch on top of Kubernetes and model servers. The following controls sit outside `llm-d` and are the responsibility of the cluster operator or upstream components:

- **End-user authentication and authorization**: `llm-d` relies on an upstream API gateway, identity provider, or Envoy `ext_authz` filter to authenticate callers, enforce per-model access control, and strip/inject trusted routing and tenant headers (`x-llm-d-*`, `x-gateway-*`, `x-slo-*`, `X-MaaS-Username`).
- **Cluster network isolation and PKI**: Kubernetes `NetworkPolicy`, service-mesh mTLS, certificate lifecycle management, and physical/VLAN isolation of RDMA/InfiniBand fabrics are managed by the cluster platform.
- **Kubernetes control-plane and node security**: API server RBAC hardening, secret encryption at rest, container runtime isolation, and host/GPU driver patching fall under cluster administration.
- **Model-level safety and prompt-injection defense**: Model alignment, content moderation, and prompt-injection filtering belong to the model weights, external guardrails, or application layer rather than `llm-d` routing components.
- **Upstream engine vulnerabilities**: Bugs inside `vLLM`, `SGLang`, TensorRT-LLM, NIXL, Envoy, or Kubernetes are fixed upstream per [PROJECT.md](PROJECT.md) and reported per [SECURITY.md](SECURITY.md).
