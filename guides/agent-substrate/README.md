# Always-On Sandboxed Agents on `llm-d` + Agent Substrate

> [!NOTE]
> **Tier:** 1 (Experimental) · **Gaps to Tier 2:** Agent Substrate manifests are templates applied with `envsubst` and `kubectl ate`, with no kustomize overlay covered by the dry-run CI job · **Reference Stack:** [Agent Substrate](https://github.com/agent-substrate/substrate) (`v1.0.0+`) gVisor sandboxes backed by `llm-d` Router + `vLLM` with Host-DRAM KV offloading.

## Overview

Long-horizon AI agents do not behave like stateless single-turn chat clients. Each agent alternates between bursts of multi-turn LLM reasoning and long idle periods waiting on tools, code execution, or human input, while carrying a growing conversation prefix (`4k` to `64k+` tokens) alongside local filesystem and SQLite session state.

This guide deploys one shared two-plane foundation combining **[Agent Substrate](https://github.com/agent-substrate/substrate)** (sub-second gVisor memory and rootfs snapshots) with **`llm-d`** (session-aware routing, prefix-cache and real-time token-load scoring, Host-DRAM KV tiering, and multi-tier priority Flow Control). Deploy this shared foundation once, then run workload deployments and sub-guides on top of it without duplicating inference manifests or actor recipes.

## Workload Profiles & Sub-Guides

Once you deploy and verify the shared stack below, pick a workload profile or sub-guide:

| Workload | Focus | Actor Target & Profile |
| --- | --- | --- |
| **[1,000-Agent Fleet Scale Benchmark](./fleet-benchmark/README.md)** | Deploy and benchmark 1,000 stateful Hermes Agent sandboxes across 3 priority tiers, verifying sub-second wake bursts, suspend and resume recall, Host-DRAM KV reuse, and Flow Control isolation (includes a 60-agent small-scale trial). | `actors/hermes` (`--target base`), `HERMES_TOOLSETS=[]`, `AGENT_TURN_TRACE=0` |
| **Interactive Developer Sandboxes** ([`actors/hermes/`](./actors/hermes/) + [`manifests/egress-policy-dev.yaml.tmpl`](./manifests/egress-policy-dev.yaml.tmpl)) | Interactive coding sandboxes with developer toolsets (`[terminal, file]`), Go `1.27.4` / `git` / `ripgrep` in `/workspace`, outbound HTTPS access for public repositories and Go modules, and per-turn `X-Agent-Turn-Trace` / `agent.turn.trace` telemetry. | `actors/hermes` (`--target dev`), `HERMES_TOOLSETS=[terminal, file]`, `AGENT_TURN_TRACE=1` |

---

## Architecture

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)">
    <img src="../../docs/assets/agent-substrate.svg" alt="Stateful agent sandboxes on Agent Substrate with llm-d">
  </picture>
</p>

Two planes work together across both interactive sessions and large-scale fleets:

1. **Sandbox plane (Agent Substrate)**:
   - **Pre-warmed golden snapshots and `SNAPSHOT_FIDELITY_MEMORY`**: Each `ActorTemplate` boots one seed sandbox, runs warm-up before `:8081/ready` returns `200`, and saves a golden snapshot so new actors restore warm (`~110 ms` first-turn setup). When an actor suspends, `SNAPSHOT_FIDELITY_MEMORY` checkpoints both process memory and root filesystem writes (including SQLite session state under `/data`) and releases its worker pod to zero CPU.
   - **SPIFFE mTLS ingress (`atenet-router`)**: Callers reach actors over TLS through `atenet-router`, which enforces an explicit SPIFFE ID allowlist and automatically wakes suspended actors on incoming requests.
   - **Default-deny egress (`atenet-egress`)**: Agent Substrate blocks all actor outbound traffic and DNS by
     default. [`manifests/hermes-egress-policy.yaml.tmpl`](./manifests/hermes-egress-policy.yaml.tmpl) is strictly
     router-only (cleartext HTTP `:80` to `${LLMD_HOST}` and nothing else) and is used by `fleet-benchmark/`.
     [`manifests/egress-policy-dev.yaml.tmpl`](./manifests/egress-policy-dev.yaml.tmpl) adds unauthenticated HTTPS
     TLS passthrough (`:443`) to GitHub, Go module mirrors, and `storage.googleapis.com` for developer sandboxes;
     TLS passthrough operates at L4 so it cannot restrict HTTP verbs, and `storage.googleapis.com` covers all
     public GCS buckets (operators wanting air-gapped sandboxes can swap in `hermes-egress-policy.yaml.tmpl`).
   - **Dev sandbox execution posture (`--target dev`)**: Interactive `--target dev` sandboxes run model-issued
     `terminal` commands as `root` with `approvals: off` inside gVisor. Because
     [`manifests/hermes-template.yaml.tmpl`](./manifests/hermes-template.yaml.tmpl) injects `API_SERVER_KEY` into the
     container environment and `egress-policy-dev.yaml.tmpl` allows TLS passthrough to `api.github.com` and
     `storage.googleapis.com`, a prompt-injected session can read and exfiltrate `API_SERVER_KEY`; use a dedicated
     `hermes-api-key` Secret for dev templates instead of reusing the fleet key.
2. **Inference plane (`llm-d`)**:
   - **End-to-end session identity (`X-Session-Id` / `X-Hermes-Session-Id`)**: Callers send `X-Session-Id` (or `X-Hermes-Session-Id` for Hermes-native clients) and `x-llm-d-inference-objective` to each sandbox. Inside the Hermes sandbox, [`actors/hermes/sitecustomize.py`](./actors/hermes/sitecustomize.py) propagates both session headers and the tier header onto outbound `/v1/chat/completions` calls to the `llm-d` Router (and short-circuits `agent-warmup` turns in-process during golden-snapshot creation so zero TCP sockets freeze into the gVisor checkpoint).
   - **Session affinity and Host-DRAM KV tiering (`agent-identity` + `session-affinity-scorer`)**:
     `agent-identity` (`additionalSessionHeaders: ["x-session-id", "x-hermes-session-id"]`) runs before Flow Control admission
     and sets the request's `FairnessID`. `session-affinity-scorer` (`strategy: session_id`,
     `evictionTtlSeconds: 900`) keeps a 15-minute `session_id -> replica` binding. When a paused sandbox wakes
     minutes later after its GPU HBM KV blocks have been evicted into that replica's **Host CPU DRAM** (via
     native `vLLM` CPU KV offloading on NVIDIA GPUs, or `TPURaidenOffloadingConnector` on Cloud TPU v7x
     Ironwood), `session-affinity-scorer` routes the turn back to the replica holding those offloaded blocks
     instead of recomputing prefill elsewhere.
   - **Prefix-cache and real-time token-load scoring (`prefix-cache-scorer` + `token-load-scorer`)**: On Turn
     1 (unbound session), `session-affinity-scorer` is neutral (`0` on all pods). `prefix-cache-scorer`
     (`weight: 3`) favors pods with the shared system prompt cached, while `token-load-scorer` (`weight: 2`,
     fed by `inflight-load-producer`) tracks real-time in-flight uncached prompt tokens so concurrent wake
     bursts spread across replicas without waiting on Prometheus scrape intervals. Because
     `session-affinity-scorer` is a soft weighted scorer (`weight: 2`), overloaded pods naturally shed excess
     bursts onto idle replicas.
   - **Multi-tier Flow Control (`InferenceObjective` priority bands `100` / `0` / `-10`)**: [`objectives.yaml`](./objectives.yaml) defines three priority tiers mapped to EPP `priorityBands`:
     - `premium-traffic` (`priority: 100`): interactive, user-facing agents (`maxRequests: "1k"`).
     - `standard-traffic` (`priority: 0`): standard multi-turn agents (`maxRequests: "500"`).
     - `best-effort-traffic` (`priority: -10`): background batch swarms (`maxRequests: "200"`, queued behind `100` and `0` and shed first under saturation).
     - Within every band, `round-robin-fairness-policy` interleaves per-session queues keyed by `X-Session-Id` / `X-Hermes-Session-Id` so one chatty tool loop cannot starve other sessions in the same tier.

### Shared Assets

Workloads consume these shared directories and manifests under `guides/agent-substrate/`:

| Directory / File | Plane | Role |
| --- | --- | --- |
| [`modelserver/`](./modelserver/) | Inference (`llm-d`) | `vLLM` model-server overlays with 64k+ context and Host-DRAM KV offloading for NVIDIA GPUs ([`modelserver/gpu/vllm/`](./modelserver/gpu/vllm/)) and GKE Cloud TPU v7x Ironwood ([`modelserver/tpu/v7/vllm/gke/`](./modelserver/tpu/v7/vllm/gke/)). |
| [`router/`](./router/) | Inference (`llm-d`) | `llm-d` Router Helm values layering `agent-identity`, `session-affinity-scorer`, `prefix-cache-scorer`, `token-load-scorer`, and 3-band `flowControl` ([`agent-substrate.values.yaml`](./router/agent-substrate.values.yaml)), plus a random-routing baseline ([`agent-substrate.baseline-random.values.yaml`](./router/agent-substrate.baseline-random.values.yaml)). |
| [`objectives.yaml`](./objectives.yaml) | Inference (`llm-d`) | Three `InferenceObjective` priority tiers: `premium-traffic` (`100`), `standard-traffic` (`0`), and `best-effort-traffic` (`-10`). |
| [`actors/hermes/`](./actors/hermes/) | Sandbox (Substrate) | Two-stage Hermes Agent `Dockerfile` (`base` for lean fleet density; `dev` adding `git`, `curl`, `ripgrep`, and Go `1.27.4` in `/workspace`), parameterized `config.yaml.tmpl` and `entrypoint.sh`, golden-snapshot `warmup.py`, and `sitecustomize.py` header propagation with opt-in `X-Agent-Turn-Trace` / `agent.turn.trace` capture. |
| [`manifests/`](./manifests/) | Sandbox (Substrate) | Parameterized `WorkerPool` ([`hermes-workerpool.yaml.tmpl`](./manifests/hermes-workerpool.yaml.tmpl)), `ActorTemplate` ([`hermes-template.yaml.tmpl`](./manifests/hermes-template.yaml.tmpl)), strictly router-only `EgressPolicy` ([`hermes-egress-policy.yaml.tmpl`](./manifests/hermes-egress-policy.yaml.tmpl)), and dev-sandbox `EgressPolicy` ([`egress-policy-dev.yaml.tmpl`](./manifests/egress-policy-dev.yaml.tmpl)). |

---

## Prerequisites

- **CLI tools**: `kubectl`, `helm` (`v3.14+`), `kustomize`, `envsubst` (`gettext`), `openssl`, `python3` (`3.10+`), and `docker` (to build and push actor images to a registry your cluster can pull from).
- **Accelerator capacity for `llm-d` model servers**: `2+` replicas x `2x H100 / A100 80 GB` GPUs (`TP=2`) with `>= 320 GiB` host RAM per pod for native CPU KV offloading (or Cloud TPU v7x Ironwood on GKE; see [Cloud TPU v7x (Ironwood) Model Servers](#cloud-tpu-v7x-ironwood-model-servers)).
- **Agent Substrate `v1.0.0` or later**: Installed on the cluster (`ate-system` control plane, `atenet-router`, and the gVisor sandbox class) with the matching `kubectl-ate` CLI plugin. On GKE, install with [`substrate-gke`](https://github.com/ai-on-gke/substrate-gke).
- **Homogeneous sandbox CPU nodes**: Dedicated CPU nodes on a **single CPU platform** (all the same machine family) labeled `pool=hermes` and tainted `ate.dev/sandboxClass=hermes:NoSchedule`. Size node count to your chosen sub-guide (for example, `18` nodes of `16 vCPU` / `62 GB` for the 1,000-agent benchmark, `3` nodes of `8 vCPU` / `32 GB` for the 60-agent trial, or `1+` nodes with `8+ vCPU` / `16+ GB` for interactive sessions).
- **Agent Substrate access and registry permissions**:
  - **`atenet-router` SPIFFE ingress allowlist**: `atenet-router` serves TLS only and admits only listed
    client identities (`--ingress-allowed-spiffe-ids` / `ATE_INGRESS_ALLOWED_SPIFFE_IDS`). Include the SPIFFE
    ID of every caller you plan to run:
    `spiffe://cluster.local/ns/llm-d-agent-substrate/sa/hermes-fleet-driver` (for the fleet benchmark) and
    `spiffe://cluster.local/ns/llm-d-agent-substrate/sa/session-gateway` (for interactive agents). Each
    `ate-setup` deploy replaces the list, so preserve existing IDs when updating it; see [Reaching actors
    through the ingress
    router](https://github.com/ai-on-gke/substrate-gke#reaching-actors-through-the-ingress-router).
  - **`ate-api-server` namespace label (`ate.dev/api-access=true`)**: Workloads in `${NAMESPACE}` that call `api.ate-system.svc:443` directly require the namespace label `ate.dev/api-access=true` so the `ate-system` NetworkPolicy admits them (applied in [Create Namespace and Secrets](#create-namespace-and-secrets)).

  - **Private container registry pulls on GKE (`atelet` Artifact Registry reader)**: On GKE clusters with Workload Identity enabled, `atelet` pulls actor images as the `ate-system/atelet` Kubernetes ServiceAccount rather than the node's GCE ServiceAccount. If your container registry is private (for example, Google Artifact Registry), grant `roles/artifactregistry.reader` on the repository to `principal://iam.googleapis.com/projects/<PROJECT_NUMBER>/locations/global/workloadIdentityPools/<PROJECT_ID>.svc.id.goog/subject/ns/ate-system/sa/atelet`.

### Clone the Repository and Configure Environment

<!-- guide:prerequisites.clone start -->
<!-- llm-d-cicd:skip start -->
```bash
export BRANCH=main # branch, tag, or commit hash
git clone https://github.com/llm-d/llm-d.git && cd llm-d && git checkout ${BRANCH}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:prerequisites.clone end -->

Export the shared environment variables and source [`guides/env.sh`](../env.sh):

<!-- guide:env.static start -->
```bash
export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))
export GUIDE_NAME=agent-substrate
export NAMESPACE=llm-d-agent-substrate
export MODEL_NAME=Qwen/Qwen3-32B
export INFRA_PROVIDER=base # options: base, gke
export ROUTER_VALUES=${REPO_ROOT}/guides/${GUIDE_NAME}/router/${GUIDE_NAME}.values.yaml
export EXTRA_HELM_ARGS=
export SUBSTRATE_VERSION=v1.0.0
export SUBSTRATE_WORKER_IMAGE=ghcr.io/agent-substrate/substrate/ateworker-gvisor:${SUBSTRATE_VERSION}
export LLMD_HOST=${GUIDE_NAME}-epp.${NAMESPACE}.svc.cluster.local
export MONITORING=false # options: false, true
```
<!-- guide:env.static end -->

<!-- guide:env.source start -->
```bash
source ${REPO_ROOT}/guides/env.sh
```
<!-- guide:env.source end -->

`guides/env.sh` installs the latest development build of the `llm-d` Router chart by default. To install the release this guide was validated with, pin it before deploying the router:

```bash
export ROUTER_CHART_VERSION=v1.0.0
```

### Install Gateway API Inference Extension and `llm-d` Router CRDs

Install the GAIE `InferencePool` CRDs and the `llm-d-router` `InferenceObjective` CRD:

<!-- guide:prerequisites.crds start -->
```bash
# GAIE_URL is calculated from GAIE_VERSION in ${REPO_ROOT}/guides/env.sh
kubectl apply -f https://github.com/kubernetes-sigs/gateway-api-inference-extension/${GAIE_URL}/v1-manifests.yaml

# ROUTER_RELEASE_URL is calculated from ROUTER_RELEASE_VERSION in ${REPO_ROOT}/guides/env.sh
kubectl apply -f https://github.com/llm-d/llm-d-router/${ROUTER_RELEASE_URL}/manifests.yaml
```
<!-- guide:prerequisites.crds end -->

### Create Namespace and Secrets

Create the target namespace (labeled with `ate.dev/api-access=true` so workloads calling `api.ate-system.svc:443` pass the `ate-system` NetworkPolicy), your Hugging Face token secret, and a `hermes-api-key` secret (`>= 16` random hex bytes, never committed to Git). The key is created once and preserved on re-runs because each `ActorTemplate` bakes it in:

<!-- guide:prerequisites.namespace start -->
```bash
kubectl create namespace ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -

kubectl label namespace ${NAMESPACE} ate.dev/api-access=true --overwrite
```
<!-- guide:prerequisites.namespace end -->

<!-- guide:prerequisites.secrets start -->
<!-- llm-d-cicd:skip start -->
```bash
export HF_TOKEN=<your HuggingFace token>
kubectl create secret generic llm-d-hf-token \
  --from-literal="HF_TOKEN=${HF_TOKEN}" \
  --namespace "${NAMESPACE}" \
  --dry-run=client -o yaml | kubectl apply -f -
```
<!-- llm-d-cicd:skip end -->
```bash
# Bearer key shared between callers (fleet driver or session gateway) and agent sandboxes.
# Created once: each ActorTemplate bakes the key in, so a re-run must not rotate it.
kubectl get secret hermes-api-key --namespace "${NAMESPACE}" >/dev/null 2>&1 \
  || kubectl create secret generic hermes-api-key \
    --from-literal="HERMES_API_KEY=$(openssl rand -hex 24)" \
    --namespace "${NAMESPACE}"
```
<!-- guide:prerequisites.secrets end -->

---

## Deploy the Shared `llm-d` Stack

### 1. Deploy the `llm-d` Router

[`router/agent-substrate.values.yaml`](./router/agent-substrate.values.yaml) layers `agent-identity` (`x-session-id`, `x-hermes-session-id`), `session-affinity-scorer`, `approx-prefix-cache-producer`, `inflight-load-producer`, `prefix-cache-scorer`, `token-load-scorer`, and 3-band `flowControl` onto [`recipes/router/base.values.yaml`](../recipes/router/base.values.yaml).

Deploy the router in [Standalone Mode](../../docs/architecture/router/proxy.md), with an Envoy sidecar in
front of the router: agents in the same cluster reach it through a `ClusterIP` Service, and no Gateway API
infrastructure is needed. To put a Kubernetes Gateway in front instead (a managed L7 front door such as the
[GKE Inference Gateway](../../docs/infrastructure/gateway/gke.md), a Gateway shared with other routes, or
callers outside the cluster), see Gateway Mode in the [Optimized
Baseline](../optimized-baseline/README.md#1-deploy-the-llm-d-router).

<!-- guide:deploy.standalone start -->
```bash
helm upgrade --install ${GUIDE_NAME} \
    ${ROUTER_STANDALONE_CHART} \
    -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
    -f ${ROUTER_VALUES} \
    ${EXTRA_HELM_ARGS} \
    -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
```
<!-- guide:deploy.standalone end -->

### 2. Deploy the Model Server with Host-DRAM KV Offloading

Hermes Agent requires a model context window of at least `64k` tokens. Apply this guide's model-server overlay
([`modelserver/gpu/vllm/`](./modelserver/gpu/vllm/)): the [Tiered Prefix
Cache](../tiered-prefix-cache/README.md) native CPU KV-offloading model server (`2 x TP=2` `Qwen/Qwen3-32B`,
evicted KV blocks kept in Host DRAM), labeled for `agent-substrate` and patched to a `64k` context window
(`--max-model-len=65536`). On GKE, set `export INFRA_PROVIDER=gke` first (or see [Cloud TPU v7x (Ironwood)
Model Servers](#cloud-tpu-v7x-ironwood-model-servers)):

<!-- guide:deploy.modelserver start -->
```bash
# tiered-prefix-cache's native Host-DRAM KV offloading model server, labeled for
# this guide and patched to a 64k context window (required by Hermes Agent).
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/gpu/vllm/${INFRA_PROVIDER}/
```
<!-- guide:deploy.modelserver end -->

Wait for both the EPP deployment and the model server replicas to report `Available`:

<!-- guide:deploy.wait start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl wait --for=condition=Available deployment/${GUIDE_NAME}-epp -n ${NAMESPACE} --timeout=300s
kubectl wait --for=condition=Available deployment -l llm-d.ai/guide=${GUIDE_NAME},llm-d.ai/role=decode -n ${NAMESPACE} --timeout=1800s
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.wait end -->

*(Optional)* If Prometheus Operator is installed and `MONITORING=true`, apply the `PodMonitor`:

<!-- guide:deploy.monitoring start -->
```bash
# only when MONITORING=true:
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/recipes/modelserver/components/monitoring
```
<!-- guide:deploy.monitoring end -->

### 3. Apply the Multi-Tier `InferenceObjective`s

Apply [`objectives.yaml`](./objectives.yaml) to register the three priority tiers (`premium-traffic` -> `100`, `standard-traffic` -> `0`, `best-effort-traffic` -> `-10`):

<!-- guide:deploy.objectives start -->
```bash
kubectl apply -f ${REPO_ROOT}/guides/${GUIDE_NAME}/objectives.yaml -n ${NAMESPACE}
```
<!-- guide:deploy.objectives end -->

---

## Verify the Shared `llm-d` Stack

### Resolve the `llm-d` Endpoint

<!-- guide:verify.endpoint.standalone start -->
```bash
export IP=$(kubectl get service ${GUIDE_NAME}-epp -n ${NAMESPACE} -o jsonpath='{.spec.clusterIP}')
```
<!-- guide:verify.endpoint.standalone end -->

### Check Router Flow-Control Initialization

Verify that the EPP started with the `flowControl` feature gate active:

<!-- guide:verify.tests.router_ready start -->
```bash
# Confirm EPP Flow Control and experimental agent-identity plugin loaded cleanly.
kubectl logs deploy/${GUIDE_NAME}-epp -c epp -n ${NAMESPACE} | grep "Initializing Flow Control layer"
```
<!-- guide:verify.tests.router_ready end -->

### Smoke-Check `llm-d` Session and Priority Headers

Verify that the `llm-d` Router and `vLLM` model servers accept a request carrying `X-Hermes-Session-Id` and `x-llm-d-inference-objective`:

<!-- guide:verify.tests.request start -->
```bash
# Smoke-check llm-d serving with X-Hermes-Session-Id and priority tier headers.
kubectl run curl-smoke --rm -i --restart=Never \
  --image=${CURL_TEST_IMAGE} \
  --namespace="${NAMESPACE}" \
  --env="IP=${IP}" \
  --env="MODEL_NAME=${MODEL_NAME}" \
  -- /bin/sh -c 'curl -fsS -X POST "http://${IP}/v1/chat/completions" \
    -H "Content-Type: application/json" \
    -H "X-Hermes-Session-Id: smoke-0001" \
    -H "x-llm-d-inference-objective: premium-traffic" \
    -d "{\"model\": \"${MODEL_NAME}\", \"messages\": [{\"role\": \"user\", \"content\": \"Say ready.\"}], \"max_tokens\": 16, \"chat_template_kwargs\": {\"enable_thinking\": false}}"'
```
<!-- guide:verify.tests.request end -->

### Inspect `vLLM` Prefix-Cache and Host-DRAM KV Offload Metrics

Inspect the ground-truth `vLLM` prefix-cache hit rate and Host-DRAM KV offload counters directly from each model server replica. Streaming SSE chunks and outer agent wrappers omit `prompt_tokens_details.cached_tokens`, so `:8000/metrics` is the authoritative cache counter (`vllm:prefix_cache_hits_total` counts GPU-memory hits; `vllm:kv_offload_total_bytes_total{transfer_type="CPU_to_GPU"}` reports blocks reloaded from Host DRAM):

<!-- guide:verify.tests.prefix_cache_metrics start -->
```bash
# Inspect per-replica vLLM HBM prefix-cache hit rate and Host-DRAM KV offload counters.
for pod in $(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/guide=${GUIDE_NAME},llm-d.ai/role=decode -o jsonpath='{.items[*].metadata.name}'); do
  echo "== ${pod}"
  kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${pod}:8000/proxy/metrics" \
    | awk '
      /^vllm:prefix_cache_hits_total/ {h=$NF}
      /^vllm:prefix_cache_queries_total/ {q=$NF}
      /^vllm:kv_offload_.*_bytes_total/ {print "  " $0}
      END {printf "  HBM prefix-cache hit rate: %.1f%% (%.0f / %.0f tokens)\n", (q>0 ? 100*h/q : 0), h, q}
    '
done
```
<!-- guide:verify.tests.prefix_cache_metrics end -->

With the shared `llm-d` stack verified, continue to a workload:

- **[1,000-Agent Fleet Scale Benchmark](./fleet-benchmark/README.md)** to deploy 1,000 (or 60) Hermes Agent sandboxes, run wake bursts, verify suspend and resume recall, and compare routing against a random baseline.
- **Interactive Developer Sandboxes** (`actors/hermes` `--target dev` with [`manifests/egress-policy-dev.yaml.tmpl`](./manifests/egress-policy-dev.yaml.tmpl)) to build and deploy `--target dev` sandboxes with `[terminal, file]`, `HERMES_CWD=/workspace`, and `AGENT_TURN_TRACE=1`.

---

## Router, Host-DRAM KV, and GKE Tuning

### Choosing the Right Routing Profile for Agent Workloads

| Workload Pattern | Recommended Profile | Why It Helps |
| --- | --- | --- |
| **Stateful sandboxes with pause/resume + Host-DRAM KV offload (Default)** | [`router/agent-substrate.values.yaml`](./router/agent-substrate.values.yaml) (`prefix-cache-scorer` + `session-affinity-scorer` + `token-load-scorer`) | `session-affinity-scorer` (`X-Session-Id` / `X-Hermes-Session-Id`) remembers which pod holds a paused agent's Host-DRAM offloaded KV blocks even after approximate HBM LRU state ages out, while `token-load-scorer` prevents concurrent wake bursts from overloading one replica. |
| **High KV-eviction churn with vLLM ZMQ KV events** | Layer [`precise-prefix-cache-producer`](../precise-prefix-cache-routing/README.md) with `session-affinity-scorer` + `token-load-scorer` | Subscribes to vLLM ZMQ KV events (`:5556` / `:5559`) and tokenizes on the model servers (`token-producer`), giving `prefix-cache-scorer` and `inflight-load-producer` exact resident-block visibility when using a KV-events-enabled vLLM overlay. |
| **Stateless clients without a session ID header** | [Optimized Baseline](../optimized-baseline/README.md) (`prefix-cache-affinity-filter` + `token-load-scorer`) | Uses calibrated `peakPrefillThroughput` gating ("sticky until saturated"). Do **not** combine `prefix-cache-affinity-filter` with weighted `prefix-cache-scorer` or `session-affinity-scorer`, as weighted affinity scorers override the filter's load-break fallback. |
| **Deep variable-length agent loops competing in one batch tier** | Layer [`program-aware-fairness` (`turn-priority`)](../turn-priority-fairness/README.md) on `priority: -10` | Replaces `round-robin-fairness-policy` in the batch band so deeper multi-turn conversations finish and release KV blocks before newly started sessions enter the pool. |

### Sizing the Host-DRAM Tier for Session Length

A replica can only reuse a session's prefix from what it still holds: GPU memory first, then its Host-DRAM tier (`cpu_bytes_to_use`, `300 GiB` per replica by default). Once the fleet's combined session history outgrows both, evicted prefixes are recomputed. Measured with 1,000 agents and one follow-up turn per session:

| Private context per session | Replicas | KV reloaded from Host DRAM | Mean TTFT |
| --- | --- | --- | --- |
| ~2,400 tokens | 2 | `477 GB` | `1.8 s` |
| ~2,400 tokens | 4 | `549 GB` | `0.6 s` |
| ~6,000 tokens | 2 | `0 GB` | `20.4 s` |
| ~6,000 tokens | 4 | `605 GB` | `10.1 s` |

Size replicas and `cpu_bytes_to_use` for `agents × expected session tokens`, or add the shared-filesystem tier from [Tiered Prefix Cache](../tiered-prefix-cache/README.md). Note that `vllm:prefix_cache_hits_total` counts only GPU-memory hits; read `vllm:kv_offload_total_bytes_total{transfer_type="CPU_to_GPU"}` to see what the Host-DRAM tier served.

### Sizing `maxConcurrency`

[`router/agent-substrate.values.yaml`](./router/agent-substrate.values.yaml) sets `maxConcurrency: 128` (`concurrencyMode: requests`) as a starting point for `2-4` vLLM replicas serving short-completion agent turns (`max_tokens: 48-64`). Re-derive `maxConcurrency` for your replica count, model size, and average prompt length using [Tune Flow Control Concurrency](../../docs/operations/traffic/flow-control-tuning.md).

Priority bands only separate traffic once requests queue in the EPP. To observe band separation on a small cluster, temporarily lower `maxConcurrency` below your burst concurrency and compare per-tier queue times via `llm_d_epp_flow_control_request_queue_duration_seconds` per `priority`.

### Running on GKE

#### Agent Substrate and the GKE Model Server Overlay

Install Agent Substrate with [`substrate-gke`](https://github.com/ai-on-gke/substrate-gke) and select the GKE model-server overlay before [Step 2](#2-deploy-the-model-server-with-host-dram-kv-offloading):

```bash
export INFRA_PROVIDER=gke
```

#### Actor Images in Artifact Registry

Configure Docker for Artifact Registry before pushing actor images, and make sure `ate-system/atelet` has `roles/artifactregistry.reader` on private repositories (see [Prerequisites](#prerequisites)):

```bash
gcloud auth configure-docker <region>-docker.pkg.dev
```

#### Cloud TPU v7x (Ironwood) Model Servers

In place of the NVIDIA GPU model servers in [Step 2](#2-deploy-the-model-server-with-host-dram-kv-offloading), GKE can serve agent workloads from Cloud TPU v7x. Apply the [`modelserver/tpu/v7/vllm/gke/`](./modelserver/tpu/v7/vllm/gke/) overlay (`TPURaidenOffloadingConnector` moves evicted KV blocks between HBM and Host DRAM).

It runs `3` replicas, each on one `tpu7x` `2x2x1` slice, and serves `Qwen/Qwen3.5-397B-A17B-FP8` with a `262,144`-token context window, so it needs no context override. Set `MODEL_NAME` to match before deploying any sub-guide driver, gateway, or `ActorTemplate`:

```bash
export MODEL_NAME=Qwen/Qwen3.5-397B-A17B-FP8
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/tpu/v7/vllm/gke/
```

These engines cache in `4,352`-token blocks (`--block-size=4352`), while [`router/agent-substrate.values.yaml`](./router/agent-substrate.values.yaml) leaves `approx-prefix-cache-producer` at its defaults. To match them, set `blockSizeTokens: 4352` and `maxPrefixTokensToMatch: 262144` on that plugin, as [`tiered-prefix-cache/router/single-host/tpu-v7.values.yaml`](../tiered-prefix-cache/router/single-host/tpu-v7.values.yaml) does.

Remove these TPU model servers during [Cleanup](#cleanup) with:

```bash
kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/tpu/v7/vllm/gke/ --ignore-not-found=true
```

---

## Troubleshooting

- **EPP pod fails to start with `has Alpha stability level, but command line flag --allow-experimental-plugins is not set`**: Ensure `router.epp.flags.allow-experimental-plugins: true` is present in your Helm values (included in [`router/agent-substrate.values.yaml`](./router/agent-substrate.values.yaml)).
- **Hermes Agent refuses to start or errors with context length `< 64k`**: Hermes enforces `context_length >= 65536`. Confirm both `CONTEXT_LENGTH: "65536"` on the `ActorTemplate` and `--max-model-len=65536` on the `vLLM` Deployment.
- **Agent turns fail and logs show a name-resolution or connection error for the `llm-d` host**: The actor has no `EgressPolicy`, or its hostname does not match `MODEL_BASE_URL`. Check with `kubectl ate get egress-policy <actor-name> -a <atespace> -o yaml`.
- **In-cluster caller fails every request through `atenet-router` with a TLS or connection error**: Its SPIFFE ID is missing from `atenet-router`'s `--ingress-allowed-spiffe-ids` allowlist, or `ATENET_ADDR` is not `atenet-router.ate-system.svc:443` (the name the router's certificate is issued for).
- **Agents end up `ACTOR_STATE_CRASHED` with `wakeup probe for "hermes" never returned 200 within 30s`**: The actors were resumed on nodes whose CPU platform differs from the node where the golden snapshot was taken (for example, a mixed Intel and AMD pool), forcing a cold boot instead of memory restore. Keep the worker pool on one machine family, recreate the `ActorTemplate` so the golden snapshot rebuilds there, and revert or recreate crashed actors.
- **All tiers share the same latency under overload**: Verify `kubectl get inferenceobjectives -n ${NAMESPACE}` shows `premium-traffic`, `standard-traffic`, and `best-effort-traffic`, and confirm `maxConcurrency` is lower than your burst concurrency so requests queue inside EPP Flow Control rather than inside `vLLM`'s internal scheduler.

---

## Cleanup

Run the cleanup steps for any deployed sub-guide first (so all Agent Substrate actors, `ActorTemplate`s, `atespace`s, drivers, and gateways are removed cleanly), then remove the shared `llm-d` stack, `InferenceObjective`s, `hermes-api-key` secret, and namespace:

<!-- guide:cleanup start -->
```bash
kubectl delete secret hermes-api-key -n ${NAMESPACE} --ignore-not-found=true

helm uninstall ${GUIDE_NAME} -n ${NAMESPACE}

kubectl delete -f ${REPO_ROOT}/guides/${GUIDE_NAME}/objectives.yaml -n ${NAMESPACE} --ignore-not-found=true

kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/gpu/vllm/${INFRA_PROVIDER}/ --ignore-not-found=true

# only when MONITORING=true:
kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/recipes/modelserver/components/monitoring --ignore-not-found=true
```
<!-- llm-d-cicd:skip start -->
```bash
kubectl delete namespace ${NAMESPACE} --ignore-not-found=true
```
<!-- llm-d-cicd:skip end -->
<!-- guide:cleanup end -->
