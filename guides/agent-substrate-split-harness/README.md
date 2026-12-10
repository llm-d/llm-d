# Split Harness and Hands: Codex Agents on Agent Substrate and llm-d

> [!NOTE]
> **Tier:** 1 (Experimental) · **Gaps to Tier 2:** the Agent Substrate manifests are templates applied with `envsubst` and `kubectl ate`, with no kustomize overlay covered by the dry-run CI job; the router allowlist step is manual · **Companion guide:** [Serve 1,000+ Stateful Agent Sandboxes with Agent Substrate and llm-d](../agent-substrate/README.md)
> **Validated Reference Stack:** 100 concurrent [OpenAI Codex](https://github.com/openai/codex) bug-fix tasks, each with its own gVisor sandbox on Agent Substrate `v1.0.0`, backed by the `llm-d` Router `v1.0.0` + `vLLM` serving `openai/gpt-oss-120b` with Host-DRAM KV offloading.

## Overview

The [Agent Substrate guide](../agent-substrate/README.md) runs the **whole agent** inside each sandbox: the agent loop, its conversation state, its model client and credentials, and the tools it runs. This guide splits the agent into three independent layers:

| Layer | What it is | Where it runs |
| --- | --- | --- |
| **Brain** | `openai/gpt-oss-120b` on `vLLM` behind the `llm-d` Router | GPU model servers |
| **Harness** | [Codex](https://github.com/openai/codex) in non-interactive mode (`codex exec`): the agent loop, conversation state, context compaction, and every model call | An ordinary pod per task, **outside** the sandbox |
| **Hands** | Codex's standalone [`codex-exec-server`](https://github.com/openai/codex/tree/main/codex-rs/exec-server): spawns processes and reads and writes files on the harness's behalf | One Agent Substrate gVisor actor per task |

Codex already separates tool execution from the agent loop: its shell, `apply_patch`, and file tools run against an *execution environment*, which can be a remote `exec-server` reached over a WebSocket JSON-RPC protocol (`process/start`, `process/read`, `fs/readFile`, `fs/writeFile`, …). This guide points that environment at an Agent Substrate actor, so reading code, editing files, and running tests happen in the sandbox while everything else stays in the harness.

Compared with running the whole agent in the sandbox:

| | Whole agent in the sandbox (Hermes guide) | Split harness and hands (this guide) |
| --- | --- | --- |
| Runs in the sandbox | Agent loop, state, model client, tools | `codex-exec-server` only |
| Who calls the model | The sandbox | The harness pod |
| Sandbox egress | Must reach the `llm-d` Router | **None.** No EgressPolicy is created, so Agent Substrate denies all outbound traffic |
| Credentials in the sandbox | API key baked into the ActorTemplate | **None** |
| Sandbox crash or suspend | Takes the agent's loop with it | The harness keeps the conversation and reconnects |
| What a snapshot holds | Agent memory and session database | The repository working tree and the exec-server process |

A compromised sandbox can damage only the repository in it: there is no model credential to steal and no network path out.

## Architecture

```mermaid
flowchart LR
  subgraph H["Harness pod (one per task)"]
    C["codex exec"]
    P["actor-proxy<br/>(native sidecar)"]
    C -- "ws://127.0.0.1:8765<br/>exec-server protocol" --> P
  end
  C -- "POST /v1/responses<br/>session-id header" --> R["llm-d Router (EPP)<br/>session affinity + prefix-cache<br/>+ token-load scoring"]
  R --> V["vLLM x2: gpt-oss-120b<br/>Host-DRAM KV offload"]
  P -- "WebSocket over mTLS<br/>ate-target-actor" --> AR["atenet-router"]
  AR -- "resume on request" --> A["Agent Substrate actor (gVisor)<br/>codex-exec-server :80<br/>/workspace repositories<br/>no egress, no credentials"]
```

### How the Pieces Fit Together

1. **Brain: `llm-d` Router + `vLLM` (`gpt-oss-120b`)**
   - Codex speaks only the OpenAI **Responses API** (`/v1/responses`); support for `chat/completions` was removed. vLLM serves `/v1/responses` natively, and the router forwards it unchanged.
   - `gpt-oss-120b` (MXFP4) fits on one 80 GB H100 at `TP=1`. Its harmony parsers (`--tool-call-parser=openai`, `--reasoning-parser=openai_gptoss`) map tool calls and reasoning straight onto Responses API output items.
   - Codex runs over plain HTTP and resends the whole conversation every turn (`supports_websockets = false`, so no `previous_response_id` and no state store such as [`agentic-api`](../agentic-api/README.md) are needed). Reuse comes from the KV cache instead: every request carries Codex's `session-id` header, which `agent-identity` and `session-affinity-scorer` use to route each turn of a session back to the replica holding its KV blocks, in HBM or offloaded to Host DRAM. Unlike the Hermes guide, token-load outweighs prefix-cache scoring: every Codex session shares a ~10k-token prefix, which would otherwise pin all new sessions to one replica (see [Validation](#validation)).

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

## Prerequisites

- **`kubectl`**, **`helm`** (`v3.14+`), **`kustomize`**, **`envsubst`** (`gettext`), and **`python3`** (`3.10+`).
- **`docker`** to build the Hands and harness images and push them to a registry your cluster can pull from ([Step 4](#4-build-the-hands-and-harness-images)).
- **Accelerator capacity for `llm-d` model servers**: `2` replicas × `1× H100 80 GB` (`TP=1`) with `>= 320 GiB` host RAM per pod for native CPU KV offloading. One `a3-highgpu-4g` node holds both replicas.
- A Kubernetes cluster with **[Agent Substrate](https://github.com/agent-substrate/substrate) `v1.0.0` or later** installed (`ate-system` control plane, `atenet-router`, and the gVisor sandbox class), and the `kubectl-ate` plugin built from the same release.
- Dedicated CPU nodes for the Hands sandboxes, all on the same CPU platform, labeled `pool=split-harness-hands` and tainted `ate.dev/sandboxClass=split-harness-hands:NoSchedule`. The reference run used `2 × c3-standard-22` for 104 workers.
- Permission to add the harness's SPIFFE ID to the Agent Substrate router's ingress allowlist ([Step 5](#5-allow-the-harness-on-the-agent-substrate-router)).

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
export TASKS=100
export HANDS_WORKER_REPLICAS=104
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

[`router/agent-substrate-split-harness.values.yaml`](./router/agent-substrate-split-harness.values.yaml) layers `agent-identity` and `session-affinity-scorer` (both keyed on `session-id`), `approx-prefix-cache-producer`, `inflight-load-producer`, `prefix-cache-scorer`, `token-load-scorer`, and Flow Control onto [`recipes/router/base.values.yaml`](../recipes/router/base.values.yaml).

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

The overlay in [`modelserver/gpu/vllm/`](./modelserver/gpu/vllm/) reuses the [Tiered Prefix Cache](../tiered-prefix-cache/README.md) native CPU KV-offloading model server and serves `openai/gpt-oss-120b` with a 128k context window on two `TP=1` replicas.

<!-- guide:deploy.modelserver start -->
```bash
# tiered-prefix-cache's native Host-DRAM KV offloading model server with
# gpt-oss-120b (2 x TP=1) and the harmony tool-call and reasoning parsers.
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

### 4. Build the Hands and Harness Images

<!-- guide:deploy.images start -->
<!-- llm-d-cicd:skip start -->
```bash
export IMAGE_REPO="<registry>/<repository>"
# The sandbox and harness nodes are x86-64; --platform keeps a build on an Arm machine usable.
docker build --platform linux/amd64 --build-arg CODEX_VERSION=${CODEX_VERSION} \
  -t "${IMAGE_REPO}/split-harness-hands:${CODEX_VERSION}" ${REPO_ROOT}/guides/${GUIDE_NAME}/hands
docker build --platform linux/amd64 --build-arg CODEX_VERSION=${CODEX_VERSION} \
  -t "${IMAGE_REPO}/split-harness-harness:${CODEX_VERSION}" ${REPO_ROOT}/guides/${GUIDE_NAME}/harness
docker push "${IMAGE_REPO}/split-harness-hands:${CODEX_VERSION}"
docker push "${IMAGE_REPO}/split-harness-harness:${CODEX_VERSION}"
# Digest references: <repository>@sha256:<digest>
export HANDS_IMAGE="$(docker inspect --format='{{index .RepoDigests 0}}' "${IMAGE_REPO}/split-harness-hands:${CODEX_VERSION}")"
export HARNESS_IMAGE="$(docker inspect --format='{{index .RepoDigests 0}}' "${IMAGE_REPO}/split-harness-harness:${CODEX_VERSION}")"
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
# (2 x c3-standard-22 for 100 tasks), then taint them all.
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

### Run 100 Bug-Fix Tasks

Each task is one of five small Python repositories in [`hands/tasks/`](./hands/tasks/) with a planted bug and a failing `pytest` suite. [`scripts/fleet_driver.py`](./scripts/fleet_driver.py) creates one actor and one harness Job per task. Its prompt tells the model to edit files by running `apply_patch` through the shell, because the `apply_patch` tool itself is not available against vLLM (see [Validation](#validation)). A task passes when an **independent verification pass**, a fresh Codex session in the same sandbox, runs `pytest -q` and the command's own exit code, taken from Codex's `command_execution` event rather than from model text, is `0`.

<!-- guide:verify.tests.fleet_run start -->
<!-- llm-d-cicd:skip start -->
```bash
# Create one actor and one Codex harness Job per task, wait for all of
# them, and score each task by the exit code of `pytest -q` run in its
# sandbox by an independent verification pass. Each actor is
# suspended as soon as its Job finishes, releasing its worker.
python3 ${REPO_ROOT}/guides/${GUIDE_NAME}/scripts/fleet_driver.py run \
  --tasks ${TASKS} --harness-image ${HARNESS_IMAGE}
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
python3 ${REPO_ROOT}/guides/${GUIDE_NAME}/scripts/fleet_driver.py verify \
  --tasks ${TASKS} --harness-image ${HARNESS_IMAGE}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:verify.tests.resume_verify end -->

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

Measured on GKE `1.37.2` (us-east4) with Agent Substrate `v1.0.0`, the `llm-d` Router `v1.0.0`, vLLM `v0.34.0` serving `openai/gpt-oss-120b` (`2 × TP=1` on one `a3-highgpu-4g`, native Host-DRAM offloading, `max_model_len=131072`), Codex `0.175.0`, and 104 gVisor workers on `2 × c3-standard-22`. All 100 tasks start at once. Token counts are the `usage` Codex receives from the model server; per-replica figures are deltas of vLLM `:8000/metrics` over the run.

| What | Result | How |
| --- | --- | --- |
| 100 concurrent bug-fix tasks | **98 / 100** passed, `3 m 00 s` wall clock for the fleet | `fleet_driver.py run`: each task's verification pass ran `pytest -q` in its sandbox and got exit code `0` |
| Work survives suspend and resume | **98 / 98** previously passing tasks still pass | Every actor suspended after its task (memory + rootfs snapshot, worker released), then `fleet_driver.py verify` resumed each from its own snapshot |
| Prefix reuse across turns | **94.1 %** of 5.72 M input tokens served from cache | Codex resends the whole conversation every turn; `session-id` affinity keeps it on the replica that holds it |
| Load across replicas | `507` / `443` requests; HBM prefix-cache hit rate `94.7 %` / `93.4 %` | Router weights in this guide (token-load `3`, session affinity `4`, prefix-cache `2`) |
| Sandbox isolation | `dmesg`: `Starting gVisor...`; `uname -r`: `4.19.0-gvisor`; `curl https://example.com` and `curl` to the `llm-d` Router: `Could not resolve host`; `0` credential variables in the environment | A one-off harness Job ran these commands in a fresh actor; output taken from Codex's `command_execution` event |

Two settings mattered:

- **Router weights.** With the Hermes guide's weights (prefix-cache `3`, session affinity `2`, token-load `2`), a run passed 99 / 100 tasks, but the second replica served **0** of its requests. Every Codex session begins with the same ~10k-token prefix (instructions and tool schemas), so prefix-cache scoring pinned every new session to the first replica that had cached it. Weighting token-load above prefix-cache spreads first turns by in-flight load; weighting session affinity highest keeps each session's later turns on its own replica, and the per-replica hit rate stays above 93 %.
- **Editing files without the `apply_patch` tool.** Codex registers `apply_patch` only as a grammar-constrained custom tool for models it knows, and vLLM accepts only free-form custom tools, so `gpt-oss-120b` gets shell tools only. Without guidance it kept calling the missing `apply_patch` tool and passed **73 / 100** tasks. The fleet driver's prompt tells it to run `apply_patch` through the shell with a heredoc, which Codex intercepts and applies as a structured file change in the sandbox; that raised the pass rate to 98 – 99 / 100.

The verification pass is scored on the **first** `pytest -q` it runs, so a verification session that edits files after seeing a failure gets no credit, and it is retried (up to three times) only when the model answers with text instead of running the command.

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
  python3 ${REPO_ROOT}/guides/${GUIDE_NAME}/scripts/fleet_driver.py cleanup --tasks ${TASKS} || true
  kubectl ate delete actor-template -a ${ATESPACE} hands || true
  kubectl ate delete atespace ${ATESPACE} || true
fi
kubectl delete namespace ${ATESPACE} --ignore-not-found=true
```
<!-- llm-d-cicd:skip end -->
```bash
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
