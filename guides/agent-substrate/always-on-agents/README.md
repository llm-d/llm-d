# Always-On Sandboxed Agents

> [!NOTE]
> **Parent Guide:** [Always-On Sandboxed Agents on `llm-d` + Agent Substrate](../README.md) · **Requires:** The shared `llm-d` + Agent Substrate stack deployed in `${NAMESPACE}` from the [parent guide](../README.md).

## Why Always-On Sandboxed Agents?

Engineering teams running coding agents on developer laptops hit four recurring problems: unmanaged host
access, lost workspace state across idle periods, fragmented per-tool interfaces, and cold KV caches on shared
inference clusters. This sub-guide moves desktop coding harnesses into cloud-managed, always-on sandboxes
backed by a single Session Gateway (`session-gateway`) on top of the shared `agent-substrate` stack (`vLLM`,
`agent-substrate-epp`, `InferenceObjective` priority tiers, [`../actors/hermes/`](../actors/hermes/), and
[`../manifests/`](../manifests/)). Read the
[Agent Substrate and llm-d Co-Design](https://docs.google.com/document/d/1LoRJpnDmBof1hgrDYo0T_aYr9jYO7ubMhiL1Ybmd2Mg/edit?usp=drivesdk&resourcekey=0-As34s4cNFZxGDH7UjYQAPg)
for the full design rationale.

1. **Near-zero idle cost with instant workspace continuity**: Idle sandboxes auto-suspend to `SNAPSHOT_FIDELITY_MEMORY` (`0 vCPU` and `0 RAM`), resume in roughly 1 second on the next prompt with `/workspace` and build caches intact, and serve chat and tool history from `session-gateway` SQLite in `0 ms` without waking the actor.
2. **Org-level security and egress boundaries**: Each sandbox runs inside gVisor with default-deny egress (`atenet-egress`), zero embedded credentials, and explicit per-host allowlists instead of unmanaged developer laptops.
3. **Pluggable harnesses behind one streaming UI**: Pick the runtime (`ActorTemplate`) per session from the **Harness Runtime** selector, watch live SSE token streaming and real-time tool-call progress, and compare runtimes side by side.
4. **Shared `llm-d` inference efficiency**: End-to-end `X-Session-Id` propagation pins resumed sessions to warm `vLLM` HBM and Host-DRAM KV prefix caches.

### Works with Any In-Actor Agent Harness

This Topology 1 pattern works with any in-actor agent harness. The guide builds the `dev` stage of the shared
[Hermes Agent](../actors/hermes/Dockerfile) image (paired with local `terminal` and `file` tools, `git`,
`curl`, `ripgrep`, and Go) as the reference runtime inside each gVisor sandbox (`2 vCPU`, `4 GiB`). The same
architecture, combining an always-on Session Gateway, an external SQLite transcript store, `IdleSuspender`,
`atenet-router` implicit resume, an allowlist `EgressPolicy`, `llm-d` prefix-cache and session-affine routing,
and dual-plane observability, works for OpenClaw, Claude Code, OpenCode, ADK, LangGraph, or a custom agent
loop with minimal changes:

- **Swap the actor image**: Set `HERMES_IMAGE` (which populates `containers[0].image` in [`../manifests/hermes-template.yaml.tmpl`](../manifests/hermes-template.yaml.tmpl)) to any runtime exposing `POST /v1/chat/completions` on port `80` and a readiness probe (`wakeupProbe`).
- **Propagate the session header**: Forward `X-Session-Id` (the default `SESSION_ID_HEADER` sent by `session-gateway`; set `SESSION_ID_HEADER: "X-Hermes-Session-Id"` for Hermes-specific deployments) on outbound `llm-d` requests so `llm-d-router`'s `agent-identity` plugin (`x-session-id` and `x-hermes-session-id`), `session-affinity-scorer`, and Flow Control keep each session bound to its warm model server replica.
- **Optionally emit turn traces and tool progress**: Return the `X-Agent-Turn-Trace` JSON response header (or an `event: agent.turn.trace` SSE frame before `data: [DONE]` on streaming turns) to populate the 3-way latency breakdown and per-LLM-call routing trace table, and emit `event: agent.tool.progress` SSE frames (Hermes Agent's native `hermes.tool.progress` is also accepted) for live tool pills. If your harness omits trace data, the Dashboard still works and displays `N/A` for trace breakdown fields.

## Architecture

```mermaid
flowchart LR
  Browser["Browser UI<br/>Chat + Dashboard<br/>Harness Runtime selector"]
  GW["session-gateway<br/>SQLite WAL history &amp; traces<br/>GET /api/templates · IdleSuspender"]
  ATEAPI["ate-api-server<br/>(ate-system)"]
  Router["atenet-router<br/>(SPIFFE mTLS)"]
  Actor["Pluggable Substrate Actor<br/>gVisor 2 vCPU, 4 GiB<br/>SNAPSHOT_FIDELITY_MEMORY"]
  Egress["atenet-egress<br/>Allowlist EgressPolicy"]
  LLMD["llm-d-router (EPP)<br/>x-session-id · session-affinity<br/>prefix-cache"]
  VLLM["vLLM Replicas<br/>HBM + Host-DRAM KV Offload"]
  Public["Public GitHub &amp; Go Proxy<br/>(Unauthenticated HTTPS :443)"]

  Browser <-->|"SSE token &amp; tool stream<br/>+ zero-wake GET"| GW
  GW -->|"create, suspend, delete,<br/>list actor-templates"| ATEAPI
  GW <-->|"POST /v1/chat/completions<br/>X-Session-Id, stream: true"| Router
  Router <-->|"implicit ResumeActor"| Actor
  Actor -->|"outbound egress"| Egress
  Egress -->|"HTTP :80 + X-Session-Id"| LLMD
  Egress -->|"TLS :443 (no credentials)"| Public
  LLMD -->|"session-affine + prefix cache"| VLLM
  GW -.->|"pods/proxy :8000/metrics"| VLLM
```

Four architectural properties work together across every session:

1. **Split presence from cognition**: `session-gateway` owns the user connection and stores transcripts and
   turn traces in its own SQLite PVC. Reloading the UI or browsing old threads reads directly from SQLite in
   `0 ms` and never wakes a suspended actor. After 60 seconds without a message (or when you click **Suspend
   Actor Now**), `IdleSuspender` checkpoints the actor with `SNAPSHOT_FIDELITY_MEMORY` and releases its worker
   pod. Sending a new prompt triggers an implicit `ResumeActor` through `atenet-router`, restoring process
   memory, `/workspace`, and the Go build cache.
2. **Generic zero-credential sandbox**: The actor image includes no pre-cloned repositories and no embedded
   secrets. Agent Substrate blocks all actor egress by default, and
   [`../manifests/egress-policy-dev.yaml.tmpl`](../manifests/egress-policy-dev.yaml.tmpl) opens only
   cleartext HTTP on port `80` to the in-cluster `llm-d` Router (`${LLMD_HOST}`) plus unauthenticated HTTPS TLS
   passthrough on port `443` to public GitHub, Go module mirrors, and `storage.googleapis.com` (TLS passthrough
   cannot restrict HTTP verbs and `storage.googleapis.com` covers all public GCS buckets; swap in
   [`../manifests/hermes-egress-policy.yaml.tmpl`](../manifests/hermes-egress-policy.yaml.tmpl) for strictly
   air-gapped router-only sandboxes). Dev sandboxes run model-issued `terminal` commands as `root` with
   `approvals: off` inside gVisor, relying on gVisor kernel isolation, `EgressPolicy`, and zero embedded
   credentials.
3. **Dual-plane latency breakdown**: Each completed turn decomposes end-to-end latency into three parts:
   `total_ms = actor_resume_ms + inference_ms + actor_exec_ms`. With `AGENT_TURN_TRACE=1`,
   [`../actors/hermes/sitecustomize.py`](../actors/hermes/sitecustomize.py) reports `inference_ms`,
   `actor_exec_ms`, and per-call outbound `llm-d` metadata in `X-Agent-Turn-Trace` (or `event: agent.turn.trace`
   on SSE streams), while `session-gateway`
   computes `actor_resume_ms` by subtracting in-actor execution time from total gateway round-trip time.
   Pairing actor control-plane state with scraped `vLLM` `:8000/metrics` exposes both sandbox and inference
   behavior in one dashboard.
4. **Prefix-cache affinity across suspend and resume**: Every turn propagates `X-Session-Id` (configurable via `SESSION_ID_HEADER`) with `x-llm-d-inference-objective: premium-traffic` from `session-gateway` through the actor to `llm-d-router`. When a sandbox wakes after suspension, `session-affinity-scorer` steers the request back to the `vLLM` replica holding that session's resident HBM or offloaded Host-DRAM KV blocks.

## Interactive UX Showcase

### Chat View

![Interactive Chat View](./docs/images/chat-view.png)

Select a runtime from the **Harness Runtime** selector to launch side-by-side sandbox sessions, stream live
SSE tokens and expandable **Tools used** cards, inspect zero-wake SQLite history (`0ms`), and read the inline
3-way latency breakdown (`Total | Resume | llm-d | Tools`) alongside `Woke from MEMORY snapshot` badges.

### Observability Dashboard

![Dual-Plane Observability Dashboard](./docs/images/dashboard-view.png)

Switch to the **Dashboard** tab to inspect live actor fleet state and harness runtimes alongside per-turn
latency breakdowns, `vLLM` HBM prefix-cache hit rates, Host-DRAM KV offload traffic, and outbound LLM routing
traces.

## Prerequisites

Complete the shared `llm-d` + Agent Substrate setup in the [parent guide](../README.md) first so the `llm-d` Router (`agent-substrate-epp`), `vLLM` model servers, `InferenceObjective` priority tiers, `hermes-api-key` Secret, Agent Substrate control plane, sandbox nodes (`pool=hermes`), and base environment variables (`REPO_ROOT`, `GUIDE_NAME`, `NAMESPACE`, `MODEL_NAME`, `LLMD_HOST`, `SUBSTRATE_WORKER_IMAGE`) are ready.

Verify the two `session-gateway` access prerequisites covered in [Prerequisites](../README.md#prerequisites):

1. `spiffe://cluster.local/ns/${NAMESPACE}/sa/session-gateway` is included in `atenet-router`'s `--ingress-allowed-spiffe-ids` allowlist.
2. `${NAMESPACE}` carries the `ate.dev/api-access=true` label so `session-gateway` can dial `api.ate-system.svc:443`.

## Build and Deploy

Run the commands below from the repository root (`cd "${REPO_ROOT}"`), starting from the shared environment exported when deploying the base stack (`REPO_ROOT`, `GUIDE_NAME`, `NAMESPACE`, `MODEL_NAME`, `LLMD_HOST`, `SUBSTRATE_WORKER_IMAGE`), then export the sub-guide variables:

```bash
export INTERACTIVE_ATESPACE=agent-hermes-interactive
export ACTOR_TEMPLATE=hermes-interactive
export INTERACTIVE_ACTOR_IMAGE="<registry>/<repository>/hermes-dev:5ffbea8"
export SESSION_GATEWAY_IMAGE_REPO="<registry>/<repository>/session-gateway"
export LLMD_BASE_URL="http://${LLMD_HOST}:80/v1"
```

### 1. Build and Push the Developer Actor Image

Build the `dev` target of the shared [`../actors/hermes/Dockerfile`](../actors/hermes/Dockerfile), which layers `git`, `curl`, `ripgrep`, Go, and `/workspace` onto the base Hermes runtime and enables opt-in `X-Agent-Turn-Trace` / `agent.turn.trace` capture via [`../actors/hermes/sitecustomize.py`](../actors/hermes/sitecustomize.py). Pin `INTERACTIVE_ACTOR_IMAGE` by digest after pushing so restored sandboxes always match the golden snapshot:

```bash
docker build --platform linux/amd64 --target dev \
  -t "${INTERACTIVE_ACTOR_IMAGE}" \
  guides/agent-substrate/actors/hermes
docker push "${INTERACTIVE_ACTOR_IMAGE}"
export INTERACTIVE_ACTOR_IMAGE="$(docker inspect --format='{{index .RepoDigests 0}}' "${INTERACTIVE_ACTOR_IMAGE}")"
```

If pushing to a private GKE Artifact Registry repository, verify `ate-system/atelet` has `roles/artifactregistry.reader` per [Prerequisites](../README.md#prerequisites).

### 2. Build and Push the Session Gateway Image

Build [`gateway/Dockerfile`](./gateway/Dockerfile) and push it to your container registry:

```bash
docker build --platform linux/amd64 \
  -t "${SESSION_GATEWAY_IMAGE_REPO}:latest" \
  guides/agent-substrate/always-on-agents/gateway
docker push "${SESSION_GATEWAY_IMAGE_REPO}:latest"
export SESSION_GATEWAY_IMAGE="$(docker inspect --format='{{index .RepoDigests 0}}' "${SESSION_GATEWAY_IMAGE_REPO}:latest")"
```

### 3. Deploy the Shared `WorkerPool`, Access Policy, and `ActorTemplate`

Render the shared [`../manifests/hermes-workerpool.yaml.tmpl`](../manifests/hermes-workerpool.yaml.tmpl) with `2 vCPU`, `4 GiB` interactive sizing (`WORKLOAD_LABEL=hermes-interactive`, `HERMES_WORKER_REPLICAS=4`), create the `${INTERACTIVE_ATESPACE}` `atespace`, and grant the `session-gateway` ServiceAccount the `editor` role on that `atespace` so it can create, configure egress for, suspend, and delete actors:

```bash
ATESPACE="${INTERACTIVE_ATESPACE}" \
WORKLOAD_LABEL=hermes-interactive \
HERMES_WORKER_REPLICAS=4 \
WORKER_CPU_REQUEST=2 \
WORKER_MEM_REQUEST=4Gi \
WORKER_CPU_LIMIT=2 \
WORKER_MEM_LIMIT=4608Mi \
  envsubst '${ATESPACE} ${WORKLOAD_LABEL} ${HERMES_WORKER_REPLICAS} ${SUBSTRATE_WORKER_IMAGE} ${WORKER_CPU_REQUEST} ${WORKER_MEM_REQUEST} ${WORKER_CPU_LIMIT} ${WORKER_MEM_LIMIT}' \
  < guides/agent-substrate/manifests/hermes-workerpool.yaml.tmpl \
  | kubectl apply -f -

kubectl ate create atespace ${INTERACTIVE_ATESPACE} || true

cat <<EOF | kubectl ate create access-policy -a ${INTERACTIVE_ATESPACE} -f -
metadata:
  name: default
bindings:
  - role: editor
    members:
      - user:system:serviceaccount:${NAMESPACE}:session-gateway
EOF
```

Register `${ACTOR_TEMPLATE}` (`hermes-interactive`) from the shared [`../manifests/hermes-template.yaml.tmpl`](../manifests/hermes-template.yaml.tmpl) with developer toolsets (`[terminal, file]`), `/workspace` working directory, turn tracing enabled (`AGENT_TURN_TRACE=1`), `SNAPSHOT_FIDELITY_MEMORY`, and `2 vCPU` / `4 GiB` limits, then wait for Agent Substrate to capture its pre-warmed golden snapshot:

```bash
HERMES_API_KEY=$(kubectl get secret hermes-api-key -n ${NAMESPACE} -o jsonpath='{.data.HERMES_API_KEY}' | base64 -d)
ATESPACE="${INTERACTIVE_ATESPACE}" \
ACTOR_TEMPLATE="${ACTOR_TEMPLATE}" \
WORKLOAD_LABEL=hermes-interactive \
HERMES_IMAGE="${INTERACTIVE_ACTOR_IMAGE}" \
HERMES_API_KEY="${HERMES_API_KEY}" \
MAX_TOKENS=4096 \
CONTEXT_LENGTH=65536 \
HERMES_TOOLSETS='[terminal, file]' \
HERMES_CWD=/workspace \
AGENT_TURN_TRACE=1 \
ACTOR_CPU_MILLICORES=2000 \
ACTOR_MEM_BYTES=4294967296 \
  envsubst '${ATESPACE} ${ACTOR_TEMPLATE} ${WORKLOAD_LABEL} ${HERMES_IMAGE} ${HERMES_API_KEY} ${LLMD_BASE_URL} ${MODEL_NAME} ${MAX_TOKENS} ${CONTEXT_LENGTH} ${HERMES_TOOLSETS} ${HERMES_CWD} ${AGENT_TURN_TRACE} ${ACTOR_CPU_MILLICORES} ${ACTOR_MEM_BYTES}' \
  < guides/agent-substrate/manifests/hermes-template.yaml.tmpl \
  | kubectl ate create actor-template -f -
unset HERMES_API_KEY

while :; do
  GOLDEN=$(kubectl ate get actor-template -a ${INTERACTIVE_ATESPACE} ${ACTOR_TEMPLATE} -o json \
    | python3 -c '
import json, sys
d = json.load(sys.stdin)
t = d.get("actorTemplates", [d])[0] if isinstance(d, dict) else d[0]
gs = (t.get("status") or {}).get("goldenSnapshotStatus") or {}
print("error: " + gs["errorMessage"] if gs.get("errorMessage") else "ready" if gs.get("goldenTag") else "pending")
')
  [ "${GOLDEN}" = "pending" ] || break
  echo "Waiting for ${ACTOR_TEMPLATE} golden snapshot..."
  sleep 5
done
echo "Golden snapshot: ${GOLDEN}"
```

### 4. Deploy the Egress Policy ConfigMap and Session Gateway

Render the developer sandbox policy
[`../manifests/egress-policy-dev.yaml.tmpl`](../manifests/egress-policy-dev.yaml.tmpl) into ConfigMap
`interactive-egress-policy` (mounted at `/etc/session-gateway/egress-policy.yaml`; substitute
`../manifests/hermes-egress-policy.yaml.tmpl` if you want strictly air-gapped router-only sandboxes), then
deploy [`manifests/session-gateway.yaml`](./manifests/session-gateway.yaml):

```bash
INTERACTIVE_EGRESS_FILE=$(mktemp)
envsubst '${LLMD_HOST}' \
  < guides/agent-substrate/manifests/egress-policy-dev.yaml.tmpl \
  > "${INTERACTIVE_EGRESS_FILE}"
kubectl create configmap interactive-egress-policy \
  --from-file=egress-policy.yaml="${INTERACTIVE_EGRESS_FILE}" \
  -n ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -
rm -f "${INTERACTIVE_EGRESS_FILE}"

envsubst '${SESSION_GATEWAY_IMAGE} ${INTERACTIVE_ATESPACE} ${ACTOR_TEMPLATE} ${MODEL_NAME} ${GUIDE_NAME}' \
  < guides/agent-substrate/always-on-agents/manifests/session-gateway.yaml \
  | kubectl apply -n ${NAMESPACE} -f -

kubectl wait --for=condition=Available deployment/session-gateway -n ${NAMESPACE} --timeout=180s
```

## Walkthrough

Forward the Session Gateway Service to your workstation and open `http://localhost:8080` in a browser:

```bash
kubectl port-forward svc/session-gateway 8080:8080 -n ${NAMESPACE}
```

### Interactive Chat View

See [Interactive UX Showcase](#interactive-ux-showcase) for a live capture of the **Chat** view. Each
multi-turn session runs inside its own sandboxed actor. The sidebar's **Harness Runtime** selector
auto-discovers ready `ActorTemplate`s in `${INTERACTIVE_ATESPACE}` so operators can launch multiple runtimes
side by side in one gateway (set optional `ACTOR_TEMPLATES` to restrict the list to an explicit allowlist).
Turn 1 clones `llm-d-router` at runtime and outputs a `go test -bench` table, and Turn 2 resumes the sandbox
to inspect the existing files without re-cloning. Underneath each assistant response, an expandable **Tools
used** card records each tool call and duration, and an inline 3-way latency pill shows `Total | Resume |
llm-d | Tools` beside a `Woke from MEMORY snapshot` badge whenever the turn restored a suspended actor. The
left sidebar displays live actor statuses (`RUNNING` or `SUSPENDED`) with each session's runtime tag, and the
top telemetry bar shows `Zero-Wake History: 0ms` when you open or reload a suspended session from SQLite.

### Dual-Plane Observability Dashboard

See [Interactive UX Showcase](#interactive-ux-showcase) for a live capture of the **Dashboard** view. Select the **Dashboard** tab in the top-right header to monitor both the Agent Substrate sandbox plane and the `llm-d` inference plane in four live panels (refreshed every 3 seconds):

1. **Live Actor Fleet Status**: Shows each session's actor name, harness runtime (`ActorTemplate`), live state (`RUNNING` or `SUSPENDED`), worker pod and node placement, in-flight request count, idle countdown, and a quick **Suspend** button.
2. **User Request Latency Breakdown**: Displays average resume, `llm-d` inference, actor execution, and total turn latencies alongside per-turn stacked bars comparing Actor Resume, `llm-d` Inference, and Actor Tool Execution.
3. **`llm-d` Inference and Prefix-Cache Metrics**: Scrapes decode pods to report the HBM prefix-cache hit rate, Host-DRAM KV offload bytes (`CPU->GPU` and `GPU->CPU`), active and waiting `vLLM` scheduler queues, average TTFT and E2E latency, and traced prompt and completion tokens.
4. **LLM Request Routing Trace**: Records every outbound call from an actor to `llm-d`, showing the timestamp, session and actor IDs, model, routed endpoint, `finish_reason`, duration, and token usage.

### End-to-End Lifecycle Steps

Run through the full create, suspend, zero-wake reload, warm resume, and delete lifecycle in the UI:

1. **Create a session and run a benchmark**: Click **+ New Session**, then click **1. Clone & Benchmark
   llm-d-router** (or send a prompt asking the agent to clone `https://github.com/llm-d/llm-d-router.git` into
   `/workspace` and run `go test -bench`). `session-gateway` creates a new actor from `${ACTOR_TEMPLATE}`,
   attaches `interactive-egress-policy`, and routes the turn through `atenet-router`. The sandbox clones the
   repository over unauthenticated TLS passthrough, runs the Go benchmarks inside gVisor, and reports the results
   with the inline 3-way latency breakdown pill.
2. **Auto-suspend or suspend manually**: Leave the session idle for 60 seconds, or click **Suspend Actor Now** (or **Suspend** in the Dashboard fleet table). `session-gateway` suspends the actor with `SNAPSHOT_FIDELITY_MEMORY`, checkpointing memory, `/workspace/llm-d-router`, the Go build cache, and `/data/.hermes`. Verify that the actor switches to `ACTOR_STATE_SUSPENDED` and holds no worker pod:

   ```bash
   kubectl ate get actors -a ${INTERACTIVE_ATESPACE}
   ```

3. **Reload history with zero wake**: Refresh the browser tab or re-open the suspended session from the sidebar. The UI loads the transcript and benchmark table from `session-gateway`'s SQLite PVC (`Zero-Wake History: 0ms`), and `kubectl ate get actors -a ${INTERACTIVE_ATESPACE}` continues to show `ACTOR_STATE_SUSPENDED`.
4. **Warm resume with a follow-up turn**: Click **2. Follow-up (Warm Resume)** (or ask the agent to inspect a benchmark file already in `/workspace/llm-d-router`). `atenet-router` restores the actor from its `MEMORY` snapshot without re-cloning the repository, and `llm-d`'s `session-affinity-scorer` routes `X-Session-Id` (or `X-Hermes-Session-Id`) back to the `vLLM` replica holding the session's cached KV blocks. Switch to the **Dashboard** tab to inspect the stacked latency bar, HBM prefix-cache hit rate, Host-DRAM KV offload counters, and outbound routing trace.
5. **Delete a session**: Click **Delete** on a session card in the left sidebar, then click **Confirm?**. `session-gateway` deletes the actor's `EgressPolicy`, deletes the Agent Substrate actor, and removes the session transcript and trace records from SQLite. Deletion is blocked while a turn or lifecycle operation is in flight.

## Cleanup

Remove the always-on agents sub-guide resources without disturbing the shared `agent-substrate` inference stack:

```bash
kubectl delete -f guides/agent-substrate/always-on-agents/manifests/session-gateway.yaml -n ${NAMESPACE} --ignore-not-found=true
kubectl delete configmap interactive-egress-policy -n ${NAMESPACE} --ignore-not-found=true

if kubectl ate get atespace ${INTERACTIVE_ATESPACE} >/dev/null 2>&1; then
  for actor in $(kubectl ate get actors -a ${INTERACTIVE_ATESPACE} -o json \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); print(" ".join(a["metadata"]["name"] for a in d.get("actors", [])))'); do
    kubectl ate delete egress-policy "${actor}" -a ${INTERACTIVE_ATESPACE} || true
    kubectl ate delete actor -a ${INTERACTIVE_ATESPACE} "${actor}" || true
  done
  kubectl ate delete access-policy -a ${INTERACTIVE_ATESPACE} || true
  kubectl ate delete actor-template -a ${INTERACTIVE_ATESPACE} ${ACTOR_TEMPLATE} || true
  kubectl ate delete atespace ${INTERACTIVE_ATESPACE} || true
fi

kubectl delete namespace ${INTERACTIVE_ATESPACE} --ignore-not-found=true
kubectl label namespace ${NAMESPACE} ate.dev/api-access-
```

If no other workloads in `${NAMESPACE}` use `session-gateway` ingress, also remove `spiffe://cluster.local/ns/${NAMESPACE}/sa/session-gateway` from `atenet-router`'s `--ingress-allowed-spiffe-ids` allowlist. To tear down the shared `llm-d` stack afterwards, follow [Cleanup in the parent guide](../README.md#cleanup).
