# Always-On Sandboxed Agents (`llm-d` + Agent Substrate)

> [!NOTE]
> **Tier:** 1 (Experimental) · **Reference Stack:** [Agent Substrate](https://github.com/agent-substrate/substrate) (`v1.0.0+`) gVisor sandboxes backed by `llm-d` Router + `vLLM` with Host-DRAM KV offloading.

Long-horizon AI agents alternate between multi-turn LLM reasoning and long idle periods waiting on tools, code execution, or human input. Each agent accumulates a growing conversation prefix (`4k` to `64k+` tokens) alongside local filesystem and SQLite session state.

This directory pairs two planes into one shared foundation so you can run interactive coding agents and 1,000-agent fleet benchmarks on the same serving stack without duplicating manifests or actor images:

1. **Sandbox plane (Agent Substrate)**: Pre-warmed gVisor sandboxes suspend to zero CPU between turns with `SNAPSHOT_FIDELITY_MEMORY`, keeping both process memory and root filesystem writes intact across pauses.
2. **Inference plane (`llm-d`)**: Session-aware routing (`X-Hermes-Session-Id`), prefix-cache and real-time in-flight token-load scoring, Host-DRAM KV offloading, and 3-tier priority Flow Control keep multi-turn KV blocks warm across sandbox pause and resume cycles.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)">
    <img src="../../docs/assets/agent-substrate.svg" alt="Stateful agent sandboxes on Agent Substrate with llm-d">
  </picture>
</p>

## Sub-Guides

| Sub-Guide | Focus | Actor Target & Profile |
| --- | --- | --- |
| **[1,000+ Agent Fleet Benchmark](./fleet-benchmark/README.md)** | Deploy and benchmark 1,000 stateful Hermes Agent sandboxes across 3 priority tiers, verifying sub-second wake bursts, suspend/resume recall, Host-DRAM KV reuse, and Flow Control isolation. | `actors/hermes` (`--target base`), `HERMES_TOOLSETS=[]`, `HERMES_TURN_TRACE=0` |
| **[Always-On Sandboxed Agents](./always-on-agents/README.md)** | Interactive coding sessions with a zero-wake session gateway, pluggable Hermes Agent and OpenCode harnesses, developer toolsets, per-turn latency tracing, and a live dual-plane observability dashboard. | `actors/hermes` (`--target dev`) or `actors/opencode` (`ACTOR_TEMPLATE=opencode-interactive`) |

## Shared Two-Plane Foundation

Both sub-guides consume the shared assets at the root of `guides/agent-substrate/`:

| Directory / File | Plane | Role |
| --- | --- | --- |
| [`modelserver/`](./modelserver/) | Inference (`llm-d`) | `vLLM` model-server overlays with 64k+ context and Host-DRAM KV offloading for NVIDIA GPUs (`modelserver/gpu/vllm/`) and GKE Cloud TPU v7x (`modelserver/tpu/v7/vllm/gke/`). |
| [`router/`](./router/) | Inference (`llm-d`) | `llm-d` Router Helm values layering `agent-identity`, `session-affinity-scorer`, `prefix-cache-scorer`, `token-load-scorer`, and 3-band `flowControl` ([`agent-substrate.values.yaml`](./router/agent-substrate.values.yaml)), plus a random-routing baseline ([`agent-substrate.baseline-random.values.yaml`](./router/agent-substrate.baseline-random.values.yaml)). |
| [`objectives.yaml`](./objectives.yaml) | Inference (`llm-d`) | Three `InferenceObjective` priority tiers: `premium-traffic` (`100`), `standard-traffic` (`0`), and `best-effort-traffic` (`-10`). |
| [`actors/hermes/`](./actors/hermes/) | Sandbox (Substrate) | Two-stage Hermes Agent `Dockerfile` (`base` for lean fleet density; `dev` adding `git`, `curl`, `ripgrep`, and Go `1.27.4` in `/workspace`), parameterized `config.yaml.tmpl` and `entrypoint.sh`, golden-snapshot `warmup.py`, and `sitecustomize.py` header propagation with opt-in `X-Hermes-Turn-Trace` capture. |
| [`actors/opencode/`](./actors/opencode/) | Sandbox (Substrate) | Pluggable OpenCode `v1.19.6` sandbox image implementing the same 2-port actor contract (`:80` `/v1/chat/completions`, `:8081` `/ready`) via `opencode serve`, an in-container adapter, and a loopback tracing proxy (`127.0.0.1:8082`) emitting `X-Hermes-Session-Id` and `X-Hermes-Turn-Trace`. |
| [`manifests/`](./manifests/) | Sandbox (Substrate) | Parameterized `WorkerPool` ([`hermes-workerpool.yaml.tmpl`](./manifests/hermes-workerpool.yaml.tmpl)), `ActorTemplate` ([`hermes-template.yaml.tmpl`](./manifests/hermes-template.yaml.tmpl)), router-only `EgressPolicy` ([`hermes-egress-policy.yaml.tmpl`](./manifests/hermes-egress-policy.yaml.tmpl)), and developer read-only `EgressPolicy` ([`egress-policy-dev.yaml.tmpl`](./manifests/egress-policy-dev.yaml.tmpl)). |

## Where to Start

Start with the **[1,000+ Agent Fleet Benchmark](./fleet-benchmark/README.md)** to deploy the shared `llm-d` Router, Host-DRAM KV-offloading model server, `InferenceObjective` tiers, and Hermes Agent Substrate pool end to end. For smaller clusters, the benchmark guide includes a 60-agent trial sizing that exercises the same deployment and verification steps.
