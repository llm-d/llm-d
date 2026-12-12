# Serve 1,000 Codex Agents with Split Harness and Hands on Agent Substrate and llm-d

> [!NOTE]
> **Tier:** 1 (Experimental) · **Gaps to Tier 2:** the Agent Substrate manifests are templates applied with `envsubst` and `kubectl ate`, with no kustomize overlay covered by the dry-run CI job; the router allowlist step is manual · **Companion guide:** [Serve 1,000+ Stateful Agent Sandboxes with Agent Substrate and llm-d](../agent-substrate/README.md)
> **Validated Reference Stack:** 1,000 [OpenAI Codex](https://github.com/openai/codex) bug-fix agents, each running its tools in its own gVisor sandbox on Agent Substrate `v1.0.0` (210 workers on `3 × c3-standard-22`), with the agent loops outside the sandboxes, backed by the `llm-d` Router `v1.0.0` + `vLLM` serving `openai/gpt-oss-120b` on `4 × H100` with Host-DRAM KV offloading.

## Overview

Coding agents run model-generated commands. Those commands belong in a sandbox; the agent loop, its conversation, and its model credentials do not. The [Agent Substrate guide](../agent-substrate/README.md) runs the **whole agent** inside each sandbox. This guide keeps the agent loop (the *harness*) outside and puts only the agent's **tool execution** (the *hands*) in the sandbox, for a fleet of 1,000 agents, and uses `llm-d` routing and KV-cache tiering to keep the cost of serving them down.

| Layer | What it is | Where it runs |
| --- | --- | --- |
| **Brain** | `openai/gpt-oss-120b` on `vLLM` behind the `llm-d` Router | 4 GPU model servers |
| **Harness** | [Codex](https://github.com/openai/codex) in non-interactive mode (`codex exec`): the agent loop, conversation state, context compaction, and every model call | An ordinary pod per task, **outside** the sandbox |
| **Hands** | Codex's standalone [`codex-exec-server`](https://github.com/openai/codex/tree/main/codex-rs/exec-server): spawns processes and reads and writes files on the harness's behalf | One Agent Substrate gVisor actor per task |

Codex already separates tool execution from the agent loop: its shell, `apply_patch`, and file tools run against an *execution environment*, which can be a remote `exec-server` reached over a WebSocket JSON-RPC protocol (`process/start`, `process/read`, `fs/readFile`, `fs/writeFile`, …). This guide points that environment at an Agent Substrate actor, so reading code, editing files, and running tests happen in the sandbox while everything else stays in the harness.

A coding-agent fleet strains the serving stack differently from a chat fleet. Each task is a ReAct loop of about ten model calls that resend a conversation that grows every turn (about 5.8k prompt tokens per request on average in the reference run), around a ~5k-token prefix (instructions and tool schemas) that every session shares. Three things keep its cost down:

1. **Sandbox workers sized to the tasks in flight, not to the fleet.** A task's actor is a record until its harness connects, and is suspended (memory and files snapshotted, worker released) as soon as the task finishes. 1,000 agents run on 210 workers at a concurrency of 200.
2. **KV reuse across turns.** Every Codex request carries a `session-id` header. `session-affinity-scorer` keeps a session's turns on the replica that holds its KV blocks, in HBM or offloaded to Host DRAM; in-flight token-load scoring spreads new sessions so the shared prefix does not pin them all to one replica.
3. **No state store for the conversation.** The harness keeps the conversation and resends it over stateless HTTP; KV reuse replaces `previous_response_id`, so no [`agentic-api`](../agentic-api/README.md) or PostgreSQL is needed.

### Reference Benchmark Highlights

Measured on GKE `1.37.2` with Agent Substrate `v1.0.0`, the `llm-d` Router `v1.0.0`, vLLM `v0.34.0` serving `openai/gpt-oss-120b` (`4 × TP=1` on one `a3-highgpu-4g`, native Host-DRAM offloading), Codex `0.175.0`, 210 gVisor workers on `3 × c3-standard-22`, 1,000 tasks at a concurrency of 200. Details in [Validation](#validation).

| Metric | Random routing | This guide | Mechanism |
| --- | --- | --- | --- |
| Mean time to first token | `683 ms` | **`110 ms`** (`6.2×` lower) | `session-affinity-scorer` keeps each session on the replica holding its KV blocks |
| Mean model request latency | `4.4 s` | **`2.0 s`** (`2.2×` lower) | Same, plus `active-request-scorer` spreading new sessions |
| HBM prefix-cache hit rate | `89.4 %` | **`94.3 %`** | Session affinity + prefix-cache scoring |
| KV written to Host DRAM | `222 GB` | **`135 GB`** | Fewer evictions when sessions stay put |
| Task duration p50 / p95 | `50 s` / `102 s` | **`43 s` / `78 s`** | |
| 1,000 tasks, wall clock | `7 m 49 s` | **`7 m 27 s`** | Concurrency-bound: four replicas are not saturated at 200 |
| Tasks passed | `967 / 1,000` | **`980 / 1,000`** | Verified by `pytest -q` exit code in each sandbox |
| Sandbox workers for 1,000 agents | — | **`210`** | Actors suspended when their task ends; pool sized to concurrency |
| Work kept across suspend + resume | — | **`980 / 980`** | `SNAPSHOT_FIDELITY_MEMORY` keeps the repository and exec-server |
| Credentials / egress in the sandbox | — | **none / none** | Model calls come from the harness pod |

### Compared with Running the Whole Agent in the Sandbox

| | Whole agent in the sandbox (Hermes guide) | Split harness and hands (this guide) |
| --- | --- | --- |
| Runs in the sandbox | Agent loop, state, model client, tools | `codex-exec-server` only |
| Who calls the model | The sandbox | The harness pod |
| Sandbox egress | Must reach the `llm-d` Router | **None.** No EgressPolicy is created, so Agent Substrate denies all outbound traffic |
| Credentials in the sandbox | API key baked into the ActorTemplate | **None** |
| Sandbox crash or suspend | Takes the agent's loop with it | The harness keeps the conversation and reconnects |
| What a snapshot holds | Agent memory and session database | The repository working tree and the exec-server process |
| Workload per agent | Two short chat turns, no tools | About ten long turns with real tool calls |

A compromised sandbox can damage only the repository in it: there is no model credential to steal and no network path out.

## Architecture

```mermaid
flowchart LR
  subgraph H["Harness pod (one per task)"]
    C["codex exec"]
    P["actor-proxy<br/>(native sidecar)"]
    C -- "ws://127.0.0.1:8765<br/>exec-server protocol" --> P
  end
  D["fleet driver<br/>(in-cluster pod)"] -. "kubectl ate: create / suspend actors<br/>kubectl: one Job per task" .-> H
  C -- "POST /v1/responses<br/>session-id header" --> R["llm-d Router (EPP)<br/>session affinity + prefix-cache<br/>+ token-load scoring"]
  R --> V["vLLM x4: gpt-oss-120b<br/>Host-DRAM KV offload"]
  P -- "WebSocket over mTLS<br/>ate-target-actor" --> AR["atenet-router"]
  AR -- "resume on request" --> A["Agent Substrate actor (gVisor)<br/>codex-exec-server :80<br/>/workspace repositories<br/>no egress, no credentials"]
```

### How the Pieces Fit Together

1. **Brain: `llm-d` Router + `vLLM` (`gpt-oss-120b`)**
   - Codex speaks only the OpenAI **Responses API** (`/v1/responses`); support for `chat/completions` was removed. vLLM serves `/v1/responses` natively, and the router forwards it unchanged.
   - `gpt-oss-120b` (MXFP4) fits on one 80 GB H100 at `TP=1`. Its harmony parsers (`--tool-call-parser=openai`, `--reasoning-parser=openai_gptoss`) map tool calls and reasoning straight onto Responses API output items.
   - Codex runs over plain HTTP and resends the whole conversation every turn (`supports_websockets = false`, so no `previous_response_id` and no state store such as [`agentic-api`](../agentic-api/README.md) are needed). Reuse comes from the KV cache instead: every request carries Codex's `session-id` header, which `agent-identity` and `session-affinity-scorer` use to route each turn of a session back to the replica holding its KV blocks, in HBM or offloaded to Host DRAM. Unlike the Hermes guide, load (`active-request-scorer`) outweighs prefix-cache scoring: every Codex session shares a ~5k-token prefix, which would otherwise pin all new sessions to the replicas that cached it first (see [Routing for a Shared-Prefix Agent Fleet](#routing-for-a-shared-prefix-agent-fleet)).

2. **Harness: Codex in a pod**
   - [`harness/config.toml.tmpl`](./harness/config.toml.tmpl) points Codex at the router and matches `model_context_window` to vLLM's `--max-model-len` (Codex assumes 272k tokens for models it does not know). It turns off the Codex tools that vLLM's Responses API does not accept (the `namespace`-typed multi-agent tools and the hosted `web_search` tool), and sets `approval_policy = "never"` and `sandbox_mode = "danger-full-access"`: the Agent Substrate actor is the sandbox.
   - [`harness/environments.toml`](./harness/environments.toml) defines a single remote environment, `hands`, at `ws://127.0.0.1:8765`, with `include_local = false` so no tool runs in the harness pod.
   - Codex uses its working directory as the `cwd` of every remote tool call and requires that directory to exist locally; [`harness/run-task.sh`](./harness/run-task.sh) creates an empty local copy of the task directory and runs `codex exec --cd <task dir>`.

3. **actor-proxy: the harness's way into the sandbox**
   - `atenet-router` admits only mTLS clients whose pod certificate carries an allowlisted SPIFFE ID, and selects the actor from the `ate-target-actor` header. Codex's remote environment is a bare WebSocket URL and can do neither.
   - [`actor-proxy`](./harness/actor-proxy/main.go) is a ~130-line Go reverse proxy (standard library only) that runs as a native sidecar in the harness pod. It listens on loopback, presents the pod certificate of the `codex-harness` ServiceAccount (`spiffe://cluster.local/ns/llm-d-split-harness/sa/codex-harness`), sets `ate-target-actor: <atespace>/<actor>`, and passes the WebSocket upgrade through. It does not parse the exec-server protocol.

4. **Hands: `codex-exec-server` in an Agent Substrate actor**
   - The [Hands image](./hands/Dockerfile) holds the task repositories, the toolchain (`python`, `pytest`, `git`, `ripgrep`), and the statically linked `codex-exec-server` from the Codex release, listening on `ws://0.0.0.0:80`. Its `/readyz` endpoint is the actor's wakeup probe, so the golden snapshot is taken with the server already running.
   - Because the sandbox makes no outbound calls, every dependency the tasks need is installed at build time and no EgressPolicy is created.
   - One task is one Codex session is one actor. The fleet driver suspends each actor as soon as its task finishes: the snapshot keeps the repository and the exec-server process, and the worker returns to the pool.

5. **Fleet driver: an in-cluster scheduler**
   - [`scripts/fleet_driver.py`](./scripts/fleet_driver.py) runs in a pod ([`manifests/fleet-driver.yaml.tmpl`](./manifests/fleet-driver.yaml.tmpl), image from [`driver/Dockerfile`](./driver/Dockerfile)). It never talks to an actor: it creates and suspends actors through `ate-api` with its ServiceAccount token (audience `api.ate-system.svc`, `editor` in the atespace's access policy), creates one harness Job per task, and reads Job logs and vLLM metrics through the Kubernetes API.
   - It keeps at most `CONCURRENCY` tasks running. When a Job finishes, it suspends that task's actor and starts the next task, so the worker pool needs `CONCURRENCY` workers (plus a little headroom), whatever the fleet size.
   - In production, your task queue or orchestration service plays this role.

## Prerequisites

- **`kubectl`** with the **`kubectl-ate`** plugin built from your Agent Substrate release, **`helm`** (`v3.14+`), **`kustomize`**, **`envsubst`** (`gettext`), and **`python3`** (`3.10+`).
- **`docker`** to build the Hands, harness, and driver images and push them to a registry your cluster can pull from ([Step 4](#4-build-the-hands-harness-and-driver-images)).
- **Accelerator capacity for `llm-d` model servers**: `4` replicas × `1× H100 80 GB` (`TP=1`) with `>= 200 GiB` host RAM per pod for native CPU KV offloading. One `a3-highgpu-4g` node (4 × H100, 936 GiB) holds all four.
- A Kubernetes cluster with **[Agent Substrate](https://github.com/agent-substrate/substrate) `v1.0.0` or later** installed (`ate-system` control plane, `atenet-router`, and the gVisor sandbox class).
- Dedicated CPU nodes for the Hands sandboxes, all on the same CPU platform, labeled `pool=split-harness-hands` and tainted `ate.dev/sandboxClass=split-harness-hands:NoSchedule`. Each worker requests `880 Mi`; the reference run used `3 × c3-standard-22` for 210 workers.
- Room for `CONCURRENCY` harness pods (`100m` CPU and `256 Mi` each, plus the actor-proxy sidecar); the reference run added `2 × n2-standard-16`.
- Permission to add the harness's SPIFFE ID to the Agent Substrate router's ingress allowlist ([Step 5](#5-allow-the-harness-on-the-agent-substrate-router)).

### Small-Scale Trial

The defaults size the guide for 1,000 tasks at a concurrency of 200. To try it on a small cluster, keep every step the same and change only the sizing, after exporting the environment below:

```bash
export TASKS=20
export CONCURRENCY=10
export HANDS_WORKER_REPLICAS=12
```

One `c3-standard-8` node holds the 12 workers, and a single model-server replica is enough.

### Clone the Repository and Configure Environment

<!-- guide:prerequisites.clone start -->
<!-- llm-d-cicd:skip start -->
```bash
export BRANCH=main # branch, tag, or commit hash
git clone https://github.com/llm-d/llm-d.git && cd llm-d && git checkout ${BRANCH}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:prerequisites.clone end -->

<!-- guide:env.static start -->
```bash
export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))
export GUIDE_NAME=agent-substrate-split-harness
export NAMESPACE=llm-d-split-harness
export MODEL_NAME=openai/gpt-oss-120b
export MODEL_CONTEXT_WINDOW=131072
export MODEL_AUTO_COMPACT_TOKEN_LIMIT=104857
export INFRA_PROVIDER=gke # options: base, gke
export ROUTER_VALUES=${REPO_ROOT}/guides/${GUIDE_NAME}/router/${GUIDE_NAME}.values.yaml
export EXTRA_HELM_ARGS=
export ATESPACE=split-harness
export TASKS=1000
export CONCURRENCY=200
export HANDS_WORKER_REPLICAS=210
export SUBSTRATE_VERSION=v1.0.0
export SUBSTRATE_WORKER_IMAGE=ghcr.io/agent-substrate/substrate/ateworker-gvisor:${SUBSTRATE_VERSION}
export CODEX_VERSION=0.175.0
export LLMD_HOST=${GUIDE_NAME}-epp.${NAMESPACE}.svc.cluster.local
```
<!-- guide:env.static end -->

<!-- guide:env.source start -->
```bash
source ${REPO_ROOT}/guides/env.sh
```
<!-- guide:env.source end -->

### Install Gateway API Inference Extension and `llm-d` Router CRDs

<!-- guide:prerequisites.crds start -->
```bash
# GAIE_URL is calculated from GAIE_VERSION in ${REPO_ROOT}/guides/env.sh
kubectl apply -f https://github.com/kubernetes-sigs/gateway-api-inference-extension/${GAIE_URL}/v1-manifests.yaml

# ROUTER_RELEASE_URL is calculated from ROUTER_RELEASE_VERSION in ${REPO_ROOT}/guides/env.sh
kubectl apply -f https://github.com/llm-d/llm-d-router/${ROUTER_RELEASE_URL}/manifests.yaml
```
<!-- guide:prerequisites.crds end -->

### Create Namespace and Secrets

<!-- guide:prerequisites.namespace start -->
```bash
kubectl create namespace ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -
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
<!-- guide:prerequisites.secrets end -->

## Deployment

### 1. Deploy the `llm-d` Router

[`router/agent-substrate-split-harness.values.yaml`](./router/agent-substrate-split-harness.values.yaml) layers `agent-identity` and `session-affinity-scorer` (both keyed on `session-id`), `active-request-scorer`, `approx-prefix-cache-producer`, `inflight-load-producer`, `prefix-cache-scorer`, `token-load-scorer`, and Flow Control onto [`recipes/router/base.values.yaml`](../recipes/router/base.values.yaml).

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

### 2. Deploy the Model Server

The overlay in [`modelserver/gpu/vllm/`](./modelserver/gpu/vllm/) reuses the [Tiered Prefix Cache](../tiered-prefix-cache/README.md) native CPU KV-offloading model server and serves `openai/gpt-oss-120b` with a 128k context window on four `TP=1` replicas, one per H100 of an `a3-highgpu-4g`.

<!-- guide:deploy.modelserver start -->
```bash
# tiered-prefix-cache's native Host-DRAM KV offloading model server with
# gpt-oss-120b (4 x TP=1) and the harmony tool-call and reasoning parsers.
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/gpu/vllm/${INFRA_PROVIDER}/
```
<!-- guide:deploy.modelserver end -->

<!-- guide:deploy.wait start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl wait --for=condition=Available deployment/${GUIDE_NAME}-epp -n ${NAMESPACE} --timeout=300s
kubectl wait --for=condition=Available deployment -l llm-d.ai/guide=${GUIDE_NAME},llm-d.ai/role=decode -n ${NAMESPACE} --timeout=1800s
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.wait end -->

### 3. Configure the Codex Harness

Create the `codex-harness` ServiceAccount and render the Codex configuration into a ConfigMap that every harness Job mounts.

<!-- guide:deploy.harness start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl apply -n ${NAMESPACE} -f ${REPO_ROOT}/guides/${GUIDE_NAME}/manifests/harness-serviceaccount.yaml
export LLMD_BASE_URL="http://${LLMD_HOST}:80/v1"
envsubst '${MODEL_NAME} ${MODEL_CONTEXT_WINDOW} ${MODEL_AUTO_COMPACT_TOKEN_LIMIT} ${LLMD_BASE_URL}' \
  < ${REPO_ROOT}/guides/${GUIDE_NAME}/harness/config.toml.tmpl > /tmp/${GUIDE_NAME}-config.toml
kubectl create configmap codex-harness-config -n ${NAMESPACE} \
  --from-file=config.toml=/tmp/${GUIDE_NAME}-config.toml \
  --from-file=environments.toml=${REPO_ROOT}/guides/${GUIDE_NAME}/harness/environments.toml \
  --dry-run=client -o yaml | kubectl apply -f -
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.harness end -->

### 4. Build the Hands, Harness, and Driver Images

<!-- guide:deploy.images start -->
<!-- llm-d-cicd:skip start -->
```bash
export IMAGE_REPO="<registry>/<repository>"
# The sandbox and harness nodes are x86-64; --platform keeps a build on an Arm machine usable.
docker build --platform linux/amd64 --build-arg CODEX_VERSION=${CODEX_VERSION} \
  -t "${IMAGE_REPO}/split-harness-hands:${CODEX_VERSION}" ${REPO_ROOT}/guides/${GUIDE_NAME}/hands
docker build --platform linux/amd64 --build-arg CODEX_VERSION=${CODEX_VERSION} \
  -t "${IMAGE_REPO}/split-harness-harness:${CODEX_VERSION}" ${REPO_ROOT}/guides/${GUIDE_NAME}/harness
docker build --platform linux/amd64 --build-arg SUBSTRATE_VERSION=${SUBSTRATE_VERSION} \
  -t "${IMAGE_REPO}/split-harness-driver:${SUBSTRATE_VERSION}" \
  -f ${REPO_ROOT}/guides/${GUIDE_NAME}/driver/Dockerfile ${REPO_ROOT}/guides/${GUIDE_NAME}
docker push "${IMAGE_REPO}/split-harness-hands:${CODEX_VERSION}"
docker push "${IMAGE_REPO}/split-harness-harness:${CODEX_VERSION}"
docker push "${IMAGE_REPO}/split-harness-driver:${SUBSTRATE_VERSION}"
# Digest references: <repository>@sha256:<digest>
export HANDS_IMAGE="$(docker inspect --format='{{index .RepoDigests 0}}' "${IMAGE_REPO}/split-harness-hands:${CODEX_VERSION}")"
export HARNESS_IMAGE="$(docker inspect --format='{{index .RepoDigests 0}}' "${IMAGE_REPO}/split-harness-harness:${CODEX_VERSION}")"
export DRIVER_IMAGE="$(docker inspect --format='{{index .RepoDigests 0}}' "${IMAGE_REPO}/split-harness-driver:${SUBSTRATE_VERSION}")"
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.images end -->

### 5. Allow the Harness on the Agent Substrate Router

<!-- guide:deploy.router_allowlist start -->
<!-- llm-d-cicd:skip start -->
```bash
# atenet-router admits only clients whose pod certificate carries an
# allowlisted SPIFFE ID. Add the harness ServiceAccount's ID to the list
# the router already has: each deploy replaces the list. Run from your
# Agent Substrate (or substrate-gke) checkout with the cluster's
# ate-setup record as configuration.
echo "spiffe://cluster.local/ns/${NAMESPACE}/sa/codex-harness"
# go run ./cmd/ate-setup deploy atenet --config <record> \
#   --ingress-allowed-spiffe-ids=<existing IDs>,spiffe://cluster.local/ns/${NAMESPACE}/sa/codex-harness
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.router_allowlist end -->

### 6. Deploy the Agent Substrate `WorkerPool` and `ActorTemplate`

<!-- guide:deploy.substrate_nodes start -->
<!-- llm-d-cicd:skip start -->
```bash
# Repeat the label for every node that will host Hands sandboxes
# (3 x c3-standard-22 for 210 workers), then taint them all.
kubectl label nodes "<node-name>" pool=split-harness-hands
kubectl taint nodes -l pool=split-harness-hands ate.dev/sandboxClass=split-harness-hands:NoSchedule
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.substrate_nodes end -->

<!-- guide:deploy.substrate_pool start -->
<!-- llm-d-cicd:skip start -->
```bash
envsubst '${ATESPACE} ${HANDS_WORKER_REPLICAS} ${SUBSTRATE_WORKER_IMAGE}' \
  < ${REPO_ROOT}/guides/${GUIDE_NAME}/manifests/hands-workerpool.yaml.tmpl \
  | kubectl apply -f -
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.substrate_pool end -->

<!-- guide:deploy.substrate_template start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl ate create atespace ${ATESPACE} || true
envsubst '${ATESPACE} ${HANDS_IMAGE}' \
  < ${REPO_ROOT}/guides/${GUIDE_NAME}/manifests/hands-template.yaml.tmpl \
  | kubectl ate create actor-template -f -
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.substrate_template end -->

<!-- guide:deploy.substrate_golden_wait start -->
<!-- llm-d-cicd:skip start -->
```bash
# The golden snapshot is taken once codex-exec-server answers its
# /readyz wakeup probe; every task actor restores from it.
while :; do
  GOLDEN=$(kubectl ate get actor-template -a ${ATESPACE} hands -o json \
    | python3 -c '
import json, sys
d = json.load(sys.stdin)
t = d.get("actorTemplates", [d])[0] if isinstance(d, dict) else d[0]
gs = (t.get("status") or {}).get("goldenSnapshotStatus") or {}
print("error: " + gs["errorMessage"] if gs.get("errorMessage") else "ready" if gs.get("goldenTag") else "pending")
')
  [ "${GOLDEN}" = "pending" ] || break
  echo "Waiting for hands golden snapshot..."
  sleep 5
done
echo "Golden snapshot: ${GOLDEN}"
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.substrate_golden_wait end -->

### 7. Deploy the Fleet Driver and Create the Actors

The driver pod calls `ate-api` with its own ServiceAccount token, so the namespace must be admitted by `ate-api`'s NetworkPolicy and the driver must be an `editor` of the atespace.

<!-- guide:deploy.driver start -->
<!-- llm-d-cicd:skip start -->
```bash
# The in-cluster driver calls ate-api with its ServiceAccount token:
# admit the namespace through ate-api's NetworkPolicy and make the
# driver an editor of the atespace.
kubectl label namespace ${NAMESPACE} ate.dev/api-access=true --overwrite
envsubst '${NAMESPACE}' \
  < ${REPO_ROOT}/guides/${GUIDE_NAME}/manifests/fleet-driver-access-policy.yaml.tmpl \
  | kubectl ate create access-policy -a ${ATESPACE} -f -
envsubst '${ATESPACE} ${DRIVER_IMAGE} ${HARNESS_IMAGE}' \
  < ${REPO_ROOT}/guides/${GUIDE_NAME}/manifests/fleet-driver.yaml.tmpl \
  | kubectl apply -n ${NAMESPACE} -f -
kubectl wait --for=condition=Available deployment/split-harness-fleet-driver -n ${NAMESPACE} --timeout=180s
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.driver end -->

Create one actor per task. A new actor is a record in `ate-api` (`ACTOR_STATE_SUSPENDED`) and uses no worker until its harness connects.

<!-- guide:deploy.substrate_actors start -->
<!-- llm-d-cicd:skip start -->
```bash
# One actor per task. New actors are records only (ACTOR_STATE_SUSPENDED)
# and use no worker until their harness connects.
kubectl exec deploy/split-harness-fleet-driver -n ${NAMESPACE} -- \
  python3 fleet_driver.py create-actors --tasks ${TASKS}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:deploy.substrate_actors end -->

## Verification

### Resolve the `llm-d` Endpoint

<!-- guide:verify.endpoint.standalone start -->
```bash
export IP=$(kubectl get service ${GUIDE_NAME}-epp -n ${NAMESPACE} -o jsonpath='{.spec.clusterIP}')
```
<!-- guide:verify.endpoint.standalone end -->

### Check the Router and the Responses API

<!-- guide:verify.tests.router_ready start -->
```bash
# Confirm EPP Flow Control and the experimental agent-identity plugin loaded cleanly.
kubectl logs deploy/${GUIDE_NAME}-epp -c epp -n ${NAMESPACE} | grep "Initializing Flow Control layer"
```
<!-- guide:verify.tests.router_ready end -->

<!-- guide:verify.tests.request start -->
```bash
# Smoke-check the Responses API (the only wire API Codex speaks)
# through the router, with the session-id header Codex sends.
kubectl run curl-smoke --rm -i --restart=Never \
  --image=${CURL_TEST_IMAGE} \
  --namespace="${NAMESPACE}" \
  --env="IP=${IP}" \
  --env="MODEL_NAME=${MODEL_NAME}" \
  -- /bin/sh -c 'curl -fsS -X POST "http://${IP}/v1/responses" \
    -H "Content-Type: application/json" \
    -H "session-id: smoke-0001" \
    -d "{\"model\": \"${MODEL_NAME}\", \"input\": \"Say ready.\", \"max_output_tokens\": 64}"'
```
<!-- guide:verify.tests.request end -->

### Run 1,000 Bug-Fix Tasks

Each task is one of five small Python repositories in [`hands/tasks/`](./hands/tasks/) with a planted bug and a failing `pytest` suite. The driver runs one harness Job per task, at most `CONCURRENCY` at a time. Its prompt tells the model to edit files by running `apply_patch` through the shell, because the `apply_patch` tool itself is not available against vLLM (see [Validation](#validation)). A task passes when an **independent verification pass**, a fresh Codex session in the same sandbox, runs `pytest -q` and the command's own exit code, taken from Codex's `command_execution` event rather than from model text, is `0`.

<!-- guide:verify.tests.fleet_run start -->
<!-- llm-d-cicd:skip start -->
```bash
# Run one Codex harness Job per task, at most CONCURRENCY at a time,
# and score each task by the exit code of `pytest -q` run in its
# sandbox by an independent verification pass. Each actor is
# suspended as soon as its Job finishes, releasing its worker for
# the next task. Prints vLLM metric deltas for the run.
kubectl exec deploy/split-harness-fleet-driver -n ${NAMESPACE} -- \
  python3 fleet_driver.py run --tasks ${TASKS} --concurrency ${CONCURRENCY}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:verify.tests.fleet_run end -->

### Verify the Work Survived Suspend

<!-- guide:verify.tests.resume_verify start -->
<!-- llm-d-cicd:skip start -->
```bash
# Every actor is now suspended. Run only the verification pass: each
# harness Job resumes its actor from the actor's own snapshot, so the
# tests pass only if the fixed repository survived the suspend.
kubectl exec deploy/split-harness-fleet-driver -n ${NAMESPACE} -- \
  python3 fleet_driver.py verify --tasks ${TASKS} --concurrency ${CONCURRENCY}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:verify.tests.resume_verify end -->

### Measure the Routing Effect

`fleet_driver.py run` prints vLLM metric deltas for the run: requests and HBM prefix-cache hit rate per replica, mean TTFT and request latency, and Host-DRAM KV traffic. To see what the guide's routing buys, repeat the run against a router that picks a model server at random ([`router/agent-substrate-split-harness.baseline-random.values.yaml`](./router/agent-substrate-split-harness.baseline-random.values.yaml): same Flow Control and session identity, no scorers) on a fresh set of actors, then reinstall the guide's router.

<!-- guide:verify.tests.routing_baseline start -->
<!-- llm-d-cicd:skip start -->
```bash
# Repeat the run against a router that picks a model server at
# random (same Flow Control and session identity, no scorers), on a
# fresh set of actors so no task starts from an earlier run's work.
helm upgrade --install ${GUIDE_NAME} \
    ${ROUTER_STANDALONE_CHART} \
    -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
    -f ${REPO_ROOT}/guides/${GUIDE_NAME}/router/${GUIDE_NAME}.baseline-random.values.yaml \
    ${EXTRA_HELM_ARGS} \
    -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
kubectl rollout status deployment/${GUIDE_NAME}-epp -n ${NAMESPACE} --timeout=300s
kubectl exec deploy/split-harness-fleet-driver -n ${NAMESPACE} -- \
  python3 fleet_driver.py run --first $((TASKS + 1)) --tasks ${TASKS} --concurrency ${CONCURRENCY}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:verify.tests.routing_baseline end -->

<!-- guide:verify.tests.routing_restore start -->
<!-- llm-d-cicd:skip start -->
```bash
# Reinstall the guide's router (this restarts the EPP and resets its state).
helm upgrade --install ${GUIDE_NAME} \
    ${ROUTER_STANDALONE_CHART} \
    -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
    -f ${ROUTER_VALUES} \
    ${EXTRA_HELM_ARGS} \
    -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
kubectl rollout status deployment/${GUIDE_NAME}-epp -n ${NAMESPACE} --timeout=300s
```
<!-- llm-d-cicd:skip end -->
<!-- guide:verify.tests.routing_restore end -->

### Inspect vLLM Prefix-Cache Metrics

<!-- guide:verify.tests.metrics_rbac start -->
```bash
kubectl create clusterrolebinding ${GUIDE_NAME}-epp-auth-delegator \
    --clusterrole=system:auth-delegator \
    --serviceaccount=${NAMESPACE}:${GUIDE_NAME}-epp \
    --dry-run=client -o yaml | kubectl apply -f -
```
<!-- guide:verify.tests.metrics_rbac end -->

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

## Validation

Reference stack: GKE `1.37.2` (us-east4), Agent Substrate `v1.0.0`, the `llm-d` Router `v1.0.0`, vLLM `v0.34.0` serving `openai/gpt-oss-120b` (`4 × TP=1` on one `a3-highgpu-4g`, native Host-DRAM offloading, `max_model_len=131072`), Codex `0.175.0`, 210 gVisor workers on `3 × c3-standard-22`, harness pods on `2 × n2-standard-16`, the in-cluster fleet driver. Token counts are the `usage` Codex receives from the model server; model-server figures are deltas of vLLM `:8000/metrics` over each run, printed by `fleet_driver.py`.

**1,000 tasks at a concurrency of 200:**

| What | Result | How |
| --- | --- | --- |
| Bug-fix tasks | **980 / 1,000** passed in `7 m 27 s` (`134` tasks/min); task p50 `43 s`, p95 `78 s` | [Run 1,000 Bug-Fix Tasks](#run-1000-bug-fix-tasks) |
| Work survives suspend and resume | all **980** tasks that passed still pass (984 / 1,000 overall) after every actor was suspended and resumed from its own snapshot | [Verify the Work Survived Suspend](#verify-the-work-survived-suspend) |
| Model serving | `9,211` requests (`2,151`–`2,434` per replica), HBM prefix-cache hit `94.3 %`, mean TTFT `110 ms`, mean request latency `2.0 s`, `135 GB` of KV stored to Host DRAM | `fleet_driver.py` vLLM deltas |
| Prompt tokens | `53.5 M` input, `94.4 %` served from cache; `1.2 M` output | Codex `usage` |
| Same 1,000 tasks, random routing | `967 / 1,000` passed in `7 m 49 s`; task p50 `50 s`, p95 `102 s`; prefix-cache hit `89.4 %`, mean TTFT `683 ms`, mean request latency `4.4 s`, `222 GB` stored to Host DRAM | [Measure the Routing Effect](#measure-the-routing-effect) on a fresh set of actors |
| Sandbox isolation | `dmesg`: `Starting gVisor...`; `uname -r`: `4.19.0-gvisor`; `curl` to an external host and to the `llm-d` Router: `Could not resolve host`; `0` credential variables | a one-off harness Job in a fresh actor; output from Codex's `command_execution` event |

Two settings mattered:

- **Router scoring for a shared-prefix fleet.** See [Routing for a Shared-Prefix Agent Fleet](#routing-for-a-shared-prefix-agent-fleet): with the Hermes guide's weights, two of four replicas served no requests.
- **Editing files without the `apply_patch` tool.** Codex registers `apply_patch` only as a grammar-constrained custom tool for models it knows, and vLLM accepts only free-form custom tools, so `gpt-oss-120b` gets shell tools only. Without guidance it kept calling the missing `apply_patch` tool and passed **73 / 100** tasks in an earlier run. The fleet driver's prompt tells it to run `apply_patch` through the shell with a heredoc, which Codex intercepts and applies as a structured file change in the sandbox; that raised the pass rate to 96–99 %.

The verification pass is scored on the **first** `pytest -q` it runs, so a verification session that edits files after seeing a failure gets no credit, and it is retried (up to three times) only when the model answers with text instead of running the command. The failures that remain are tasks the model did not fix.

## Sizing and Tuning

### Sizing the Worker Pool to Concurrency

An actor holds a worker from the moment its harness connects until it is suspended (see [Limitations](#limitations)), so the pool must cover the tasks that run at once, not the fleet. Set `HANDS_WORKER_REPLICAS` to `CONCURRENCY` plus a few percent for actors still being suspended when the next task starts. If the pool runs out, `atenet-router` parks the new task's first connection for up to 60 s; keep `connect_timeout_sec` in [`harness/environments.toml`](./harness/environments.toml) above that, or the task fails with `Selected environment 'hands' is unavailable`.

Each worker requests `880 Mi` and at most 110 pods fit on a node, so `3 × c3-standard-22` hold 210 workers. Each actor gets `1 CPU` and `1 Gi` (`resources.limits` in the ActorTemplate), enough for `pytest` on small repositories; raise both for real builds.

### Choosing `CONCURRENCY`

Model-server load, not the sandbox, sets the useful concurrency. Measured on the reference stack (200 tasks per point, four replicas):

| Concurrency | Router | Passed | Throughput | Task p50 / p95 | Mean TTFT | Mean request latency | Requests per replica |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 100 | prefix-cache 3 / affinity 2 / token-load 2 (Hermes weights) | 193 / 200 | 77 tasks/min | 41 s / 70 s | 196 ms | 2.7 s | 967 / 854 / **0** / **0** |
| 100 | this guide | 192 / 200 | 103 tasks/min | 31 s / 69 s | 193 ms | 2.1 s | 556 / 540 / 374 / 351 |
| 200 | this guide | 192 / 200 | 102 tasks/min | 58 s / 76 s | 113 ms | 1.9 s | 487 / 481 / 441 / 422 |

At 200, TTFT and request latency do not rise, so four `gpt-oss-120b` replicas are not saturated. A 200-task batch at concurrency 200 is a single wave, so its task time includes starting 200 pods and waking 200 actors at once. The 1,000-task run in [Validation](#validation) shows the steady state. To go higher, add workers first.

### Routing for a Shared-Prefix Agent Fleet

Every Codex request starts with the same ~5k-token prefix, and ~94 % of each request is cached. Two consequences shape [the router values](./router/agent-substrate-split-harness.values.yaml):

- **Prefix-cache scoring pins new sessions to replicas that already hold the prefix.** In-flight-token load (`token-load-scorer`) counts *uncached* tokens, which barely separate replicas when nearly everything is cached, so with the Hermes guide's weights two replicas that joined after the first sessions received no traffic at all (first row above). `active-request-scorer` counts in-flight requests and spreads first turns by load.
- **Later turns should stay put.** `session-affinity-scorer` (keyed on `session-id`) has the highest weight, so each session's turns return to the replica that holds its own KV blocks; the per-replica hit rate stays at 93–95 %.

## Running on GKE

- **Model servers.** `INFRA_PROVIDER=gke` adds the GKE NCCL-tuner patch. One `a3-highgpu-4g` holds all four replicas. Spot H100 capacity can be unavailable (`GCE out of resources`); allow more than one GPU node pool or use a reservation.
- **Hands node pool.** A dedicated pool (for example `c3-standard-22`) labeled `pool=split-harness-hands` and tainted `ate.dev/sandboxClass=split-harness-hands:NoSchedule`. Do not use E2 (mixed CPU platforms) or a GKE Sandbox node pool.
- **Harness capacity.** `CONCURRENCY` harness pods need roughly `CONCURRENCY × 0.1` CPU and `CONCURRENCY × 0.3 Gi`; an autoscaling general-purpose pool works.
- **Images in Artifact Registry.** `atelet` pulls actor images with its own Workload Identity: grant `roles/artifactregistry.reader` on the repository to `principal://iam.googleapis.com/projects/<project-number>/locations/global/workloadIdentityPools/<project>.svc.id.goog/subject/ns/ate-system/sa/atelet`, or the golden snapshot fails with `artifactregistry.repositories.downloadArtifacts` denied.

## Limitations

- **An actor holds its worker for the whole task, including while the model is thinking.** Most of a task's wall-clock time is spent waiting on the model, and a sandbox is busy only for the milliseconds its commands run. Suspending the actor between tool calls would free its worker, but Codex's exec-server client reconnects immediately: when the WebSocket drops, it starts session recovery at once (`request_recovery` in `codex-rs/exec-server/src/client_recovery.rs`, resuming the session within 50 s), and every `url` environment gets this reconnect strategy, with no option to defer it. The new connection makes `atenet-router` resume the actor within seconds, so a mid-task suspend only adds a snapshot and restore. This guide therefore sizes the worker pool to the number of concurrently running tasks and suspends each actor when its task finishes. Freeing workers during model turns would need Codex to defer reconnecting until the next tool call (an upstream change), or a proxy that keeps Codex's connection open and resumes the exec-server session itself on the next request.
- **If the router cannot wake an actor within about 45 s** (for example, because the worker pool is exhausted), Codex abandons the exec-server session and opens a new one on the next tool call. Files in the sandbox survive, but processes started in the old session (such as interactive `write_stdin` sessions) are lost, and the tool call fails if no worker frees up within `connect_timeout_sec`.
- **No `apply_patch` tool against vLLM.** Codex registers `apply_patch` only as a grammar-constrained custom tool, which vLLM's Responses API rejects. The model edits files through the shell instead (see [Validation](#validation)).
- **Manual router allowlist.** Adding the harness's SPIFFE ID to `atenet-router` is a manual `ate-setup` step, and the allowlist admits every listed client to every actor: harness pods are not restricted to their own task's actor.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `tool type 'namespace' is not supported. (parameter=tools)` from vLLM | Codex sends its multi-agent tools as a `namespace` tool | Keep `[agents] enabled = false` in `config.toml` |
| `Failed to create unified exec process: ... No such file or directory` | Codex sent its local working directory as the remote `cwd` | Run `codex exec --cd <directory that exists in the sandbox>` (as `run-task.sh` does) |
| `Selected environment 'hands' is unavailable` | The actor could not get a worker or wake in time | Size `HANDS_WORKER_REPLICAS` to the number of concurrently running tasks; keep `connect_timeout_sec` above the router's parking budget |
| Golden snapshot `DENIED: Permission 'artifactregistry.repositories.downloadArtifacts'` | `atelet` pulls actor images with its own identity | Grant `roles/artifactregistry.reader` on the repository to the `ate-system/atelet` Workload Identity principal |
| `unsupported call: apply_patch` in harness logs, low pass rate | Codex does not register `apply_patch` for models it does not know, and vLLM rejects the grammar-constrained form; `gpt-oss` calls it anyway | Tell the model to run `apply_patch` through the shell with a heredoc (as `fleet_driver.py`'s prompt does); Codex applies it as a file change |
| One `vLLM` replica gets almost all traffic | The shared Codex prefix dominates prefix-cache scoring | Keep token-load and session-affinity weights above prefix-cache (this guide's router values) |
| `429 Too Many Requests` while vLLM downloads the model | Unauthenticated Hugging Face downloads are rate-limited | Set a real `HF_TOKEN` in `llm-d-hf-token` |

## Cleanup

<!-- guide:cleanup start -->
<!-- llm-d-cicd:skip start -->
```bash
# Remove harness Jobs, task actors, the ActorTemplate, atespace, and WorkerPool if deployed.
if kubectl ate get atespace ${ATESPACE} >/dev/null 2>&1; then
  kubectl exec deploy/split-harness-fleet-driver -n ${NAMESPACE} -- \
    python3 fleet_driver.py cleanup --tasks $((2 * TASKS)) || true
  kubectl ate delete actor-template -a ${ATESPACE} hands || true
  kubectl ate delete atespace ${ATESPACE} || true
fi
kubectl delete namespace ${ATESPACE} --ignore-not-found=true
```
<!-- llm-d-cicd:skip end -->
```bash
kubectl delete -f ${REPO_ROOT}/guides/${GUIDE_NAME}/manifests/fleet-driver.yaml.tmpl -n ${NAMESPACE} --ignore-not-found=true
kubectl delete configmap codex-harness-config -n ${NAMESPACE} --ignore-not-found=true
kubectl delete -f ${REPO_ROOT}/guides/${GUIDE_NAME}/manifests/harness-serviceaccount.yaml -n ${NAMESPACE} --ignore-not-found=true

helm uninstall ${GUIDE_NAME} -n ${NAMESPACE}

kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/gpu/vllm/${INFRA_PROVIDER}/ --ignore-not-found=true

kubectl delete clusterrolebinding ${GUIDE_NAME}-epp-auth-delegator --ignore-not-found=true
```
<!-- llm-d-cicd:skip start -->
```bash
kubectl delete namespace ${NAMESPACE} --ignore-not-found=true
```
<!-- llm-d-cicd:skip end -->
<!-- guide:cleanup end -->
