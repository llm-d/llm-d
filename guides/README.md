# Well-Lit Path Guides

Our well-lit path guides are documented, tested, and benchmarked recipes to serve LLMs with best-practices for high performance.

> [!IMPORTANT]
> These guides are intended to be a starting point for your own configuration and deployment of model servers. Our manifests provide basic reusable building blocks for vLLM deployments and llm-d router configuration within these guides but will not support the full range of all possible configurations.

We currently offer the following:

## Intelligent Routing

* [Optimized Baseline](./optimized-baseline/README.md) - Deploy vLLM with prefix-cache and load-aware routing enabled by the llm-d EPP.
* [Predicted Latency-Based Routing](./predicted-latency-routing/README.md) - Enhance optimized baseline with real-time predictions of request latency (via a live-trained XGBoost model) rather than heuristic-based combinations of utilization metrics like queue depth or KV-cache utilization.

## Advanced KV-Cache Management

* [Precise Prefix Cache Routing](./precise-prefix-cache-routing/README.md) - Enhance optimized baseline with precise global indexing of the vLLM KV cache state.
* [Tiered Prefix Cache](./tiered-prefix-cache/README.md) - Offload KV caches beyond accelerator memory (e.g. to CPU or disk), increasing the "KV-working set size" for multi-turn inference request patterns.
* [P2P KV Cache Sharing](./p2p-kv-cache-sharing/README.md) (Experimental) - Pull cached prefix KV blocks from a peer's CPU offload tier instead of recomputing them on the scheduled model server.
* [Hyperconverged CephFS KV-Cache Offloading](./hyperconverged-cephfs/README.md) - Share offloaded KV cache across GPU nodes through a CephFS filesystem that Rook runs on the nodes' own NVMe drives, so a prefix computed on one node is not recomputed on another.

## Serving Large Models

* [Prefill/Decode Disaggregation](./pd-disaggregation/README.md) - Split inference into specialized prefill and decode instances, improving throughput and quality of service stability for medium and large models like `openai/gpt-oss-120b`.
* [Wide Expert-Parallelism](./wide-ep/README.md) - Deploy large Mixture-of-Experts (MoE) models like `deepseek-ai/DeepSeek-R1` over multiple nodes via DP/EP configuration, increasing available KV cache space and throughput.

## Multimodal and Omni Models

* [Serve Multimodal Models](./multimodal-serving/README.md) - Serve image, video, and audio input (e.g. `Qwen/Qwen3-VL-32B-Instruct`) with prefix-cache aware routing that matches media as well as text, in an aggregated topology or with dedicated Encode workers (E/PD, E/P/D).
* [Serve Omni Models](./omni-serving/README.md) - Serve a model that answers in text and audio (e.g. `Qwen/Qwen3-Omni-30B-A3B-Instruct`) from one vLLM-Omni pool behind the llm-d Router, or a single-endpoint text-to-image, image-to-image, or text-to-speech model on vLLM-Omni or SGLang.

## Stateful APIs

* [Serve the Stateful OpenAI Responses API](./agentic-api/README.md) (Experimental) - Serve `/v1/responses` with stateful multi-turn conversations, webhook tool loops and WebSocket streaming via `vllm/agentic-api` and a PostgreSQL state store in front of the llm-d Router, standalone or on top of another guide's vLLM or SGLang deployment.

## Models

Benchmarked, fully tuned recipes for serving a specific state-of-the-art model on a specific accelerator, each composing several of the guides above.

* [DeepSeek-V4](./models/deepseek-v4/README.md) - `deepseek-ai/DeepSeek-V4-Pro` on GB200 NVL72: wide expert-parallel P/D disaggregation over cross-node NVLink, with operating points from low latency to maximum throughput.
* [GLM-5.2](./models/glm-5-2/README.md) - `zai-org/GLM-5.2-FP8` on H200, optimized for agentic workloads: wide expert-parallel P/D disaggregation with MTP, dual-tier prefix-cache routing, and CPU+NVMe KV offloading.
* [Kimi-K3.1-Pro](./models/kimi-k3-1/README.md) - `Kimi-K3.1-Pro` on NVIDIA GB300 GPUs via vLLM using 3P1D P/D disaggregation (`3× TP=8 × EP=8` Prefill + `1× DP=16 × EP=16` Decode), DSpark speculative decoding, NIXL + Mooncake RDMA KV cache sharing, and ZMQ precise prefix-cache routing, alongside TPU 7x via SGLang using 480K long-context multi-host parallelism (`TP=32 × EP=8`) with prefix-aware routing and HiCache host-DRAM KV offloading.
* [NVIDIA Nemotron 3 Ultra](./models/nemotron-3-ultra/README.md) - `NVIDIA-Nemotron-3-Ultra-550B` on H200, optimized for agentic code generation: P/D disaggregation with CPU KV offloading and coding-agent client configs.
* [Qwen3.5-397B](./models/qwen3-5-397b/README.md) - `Qwen/Qwen3.5-397B-A17B-FP8` on TPU 7x with Torch TPU, optimized for agentic code generation: prefix-aware routing, tiered prefix cache (host KV offloading), and TPU Sync P/D disaggregation.

## Operations

Fleet operations that layer onto any deployment above. See [Operations](../docs/operations/README.md) for the full section, including the hand-written operations pages.

### Autoscale Inference Pools

* [Workload Autoscaling](./workload-autoscaling/README.md) - autoscale the LLM service via proactive, SLO-aware signals that reflect the true state of the inference system — queue depth, in-flight request counts, and KV cache pressure — so that capacity can be added before end-user latency is impacted.

### Speed Up Model Startup

* [Fast Model Actuation](./fast-model-actuation/README.md) - rapidly load, switch, and wake models on shared GPUs using vLLM sleep/wake and a "dual pod" technique that decouples GPU reservation from the vLLM process, avoiding cold starts.
* [Fast Model Actuation + KEDA Autoscaling](./fast-model-actuation/fast-model-actuation-keda/README.md) - saturation-based KEDA autoscaling on top of Fast Model Actuation: scale the GPU-reserving requester Deployment on EPP flow-control metrics, bringing vLLM instances online via hot start (wake a sleeping instance) or warm start (new instance on an existing launcher).
* [Pod Snapshots](./pod-snapshot/README.md) - checkpoint and restore single-GPU vLLM and SGLang model servers to eliminate cold-start model download and initialization latencies, currently implemented on GKE with GKE Sandbox (gVisor) and GCS snapshots.
* [ModelExpress P2P Weight Transfer](./modelexpress-p2p/README.md) - load one model replica from storage and transfer weights to peer replicas over GPU-to-GPU RDMA for faster cold scale-outs.

### Roll Out Updates Safely

* [Rollouts](./rollouts/README.md) - Blue-Green updates with HTTPRoute traffic splitting and LoRA adapter rollouts with `InferenceModelRewrite`.

### Manage Traffic and Tenants

* [Flow Control](./flow-control/README.md) - Intelligent request queuing for multi-tenant deployments and managing traffic spikes.
* [Multiple Inference Pools](./workload-autoscaling/multi-inference-pool/README.md) - Deploy multiple `InferencePool`s behind one Gateway and route between them by path or header.
* [Multi-Model Routing](./multi-model-routing/README.md) - serve multiple base models and LoRA adapters behind a single endpoint using the Inference Payload Processor (IPP).

### Process Batch and Async Requests

* [Batch Serving](./batch-serving/README.md) - Deploy batch and asynchronous inference processing using an OpenAI-compatible Batch API or lightweight queue-based dispatchers with dynamic metric gating.

### Integrations

* [Agent Substrate (Stateful Agent Sandboxes)](./agent-substrate/README.md) - Serve 1,000+ stateful Hermes Agent gVisor sandboxes on Agent Substrate with session-aware routing (`X-Hermes-Session-Id`), prefix-cache and token-load balancing, Host-DRAM KV offloading, and multi-tier priority flow control.
* [Agent Substrate Split Harness (1,000 Codex Agents)](./agent-substrate-split-harness/README.md) - Run 1,000 Codex coding agents with their tool execution in credential-free, egress-denied Agent Substrate gVisor sandboxes and the agent loops outside, on 210 sandbox workers, with `session-id` affinity, load-aware routing, and Host-DRAM KV offloading for `gpt-oss-120b`.
* [Reinforcement Learning](./rl/README.md) - Accelerate RL rollout by delegating rollout routing to llm-d's EPP and scheduler, bringing prefix-cache-aware routing and P/D disaggregation to RLHF/GRPO/PPO training on Ray or Slurm.
* [Runtime AI Inventory](./runtime-inventory/README.md) - Generate an auditable CycloneDX ML-BOM of the models and runtimes actually serving in any well-lit path deployment, via the unprivileged k8s-aibom controller.

## Experimental Guides

* [Encode Disaggregation](./multimodal-serving/e-disaggregation/README.md) - Offload multimodal encoding (images, video, audio) to dedicated workers via E/PD or E/P/D topologies, freeing prefill/decode resources for text computation.
* [Coordinator Disaggregation](./coord-disaggregation/README.md) - Drive an Encode/Prefill/Decode pipeline through a standalone Coordinator service instead of a per-pod routing sidecar, so the pipeline (which phases run, and in what order) is a configurable list of steps rather than fixed logic, and each phase's pod is picked only when that phase is about to run.
* [Multi-Cluster Routing](./multi-cluster-routing/README.md) - Route requests across several llm-d deployments serving the same model: a hub router scores whole clusters and forwards each request to the best one.
* [Turn-Priority Fairness](./turn-priority-fairness/README.md) - Order flow-control queues by conversation depth so the deepest multi-turn sessions dispatch first and keep their prefixes resident in the KV cache, holding latency and throughput flat as concurrency rises.
* [ThunderAgent Session Admission](./thunder-agent/README.md) - Apply admission control to multi-turn agent sessions by per-pod KV footprint so admitted sessions keep their prefixes resident in GPU memory instead of thrashing the KV cache under contention.

## Centralized Configuration

### Shared Environment Variables (`env.sh`)

[`guides/env.sh`](./env.sh) defines shared environment variables used across all guides. Source it before running guide commands:

```bash
export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))
```

See [`env.sh`](./env.sh) for the full list of variables it provides (Helm chart versions, chart OCI URLs, etc.).

### Default Container Images

Default model server, sidecar, and coordinator images are defined as [Kustomize Components](./recipes/modelserver/components/images/README.md) under `recipes/modelserver/components/images/`. Guides include the relevant component instead of hardcoding image versions:

```yaml
components:
  - ../../../../../recipes/modelserver/components/images/gpu-vllm/release
  - ../../../../../recipes/modelserver/components/images/routing-sidecar/nightly
```

To change a default image for testing or a version bump, edit the component file — all guides using it pick up the change automatically.

**Nightlies:** Nightly builds are a special case — several components already ship a `nightly` variant that tracks the engine's moving `nightly` tag. Where one exists, include the `nightly` component instead of an inline override:

```yaml
components:
  - ../../../../../recipes/modelserver/components/images/gpu-sglang/nightly
```

The following components provide a `nightly` variant (run from `recipes/modelserver/components/images/`):

```console
$ tree -d -L 2 --noreport | awk 'NR==1{print} /^[├└]── /{p=$0} /nightly$/{print p; print $0}'
.
├── amd-vllm
│   ├── nightly
├── coordinator
│   ├── nightly
├── cpu-vllm
│   ├── nightly
├── gpu-sglang
│   ├── nightly
├── gpu-vllm
│   ├── nightly
├── routing-sidecar
│   ├── nightly
├── tpu-vllm
│   ├── nightly
├── xpu-sglang
│   ├── nightly
└── xpu-vllm
    ├── nightly
```

**Overriding:** For any other non-default image — a vendor fork, platform variant, or a *specific* nightly tag that the component's moving `nightly` tag does not yet include — add an inline `images:` section in the overlay. The override's `name:` must match the image **as baked by the component** (registry-qualified, e.g. `docker.io/vllm/vllm-openai`), not the `REPLACE_*` placeholder — an override that names the placeholder is silently ignored. Every override **must** include a `TODO` comment with a tracking issue for cleanup:

```yaml
# TODO(#123): Remove override once this fix lands in an upstream vLLM release.
images:
  - name: docker.io/vllm/vllm-openai
    newName: ghcr.io/example/custom-vllm
    newTag: nightly-20260601
```

## Authoring a Guide

Guides are two files — a machine-readable `guide.yaml` and a human-readable `README.md` whose bash code blocks are filled from the YAML by `scripts/guide.py`.

See **[`guides/templates/README.md`](./templates/README.md)** for the templates, the
quickstart, and the full authoring reference. It is the single source for those
instructions — deliberately not repeated here, so the two cannot drift apart.

See **[`GUIDES-POLICY.md`](./GUIDES-POLICY.md)** for what counts as a guide, the
production-readiness tiers, and how a guide is placed, promoted or retired.

CI dry-runs every deployable overlay in this directory. See
**[`CI-DRY-RUN.md`](./CI-DRY-RUN.md)** for what it checks and how to exclude a guide.

## Supporting Guides

Our supporting guides address common operational challenges with model serving at scale:

* [Benchmark](../docs/operations/validation/benchmark.md) demonstrates how to use automation for running benchmarks against the llm-d stack.
