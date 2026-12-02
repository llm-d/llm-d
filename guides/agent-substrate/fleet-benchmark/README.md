# 1,000-Agent Fleet Scale Benchmark

> [!NOTE]
> **Parent Guide:** [Always-On Sandboxed Agents on `llm-d` + Agent Substrate](../README.md) · **Reference Demo:** [PyTorch Conference demo, `llm-d-incubation/llm-d-demos`](https://github.com/llm-d-incubation/llm-d-demos/tree/main/demos/agentic-serving-fleet) · **Validated Reference Stack:** 1,000 [Hermes Agent](https://github.com/NousResearch/hermes-agent) gVisor sandboxes (`18` CPU nodes, `16 vCPU` each) on Agent Substrate `v1.0.0` backed by `llm-d` Router + `vLLM` with Host-DRAM KV offloading.

## Overview

This sub-guide runs the 1,000-agent wake-storm and Host-DRAM KV offload scale benchmark on top of the shared `llm-d` + Agent Substrate stack. Running 1,000 stateful agents against a naive Kubernetes deployment hits four compounding bottlenecks:

1. **Idle sandbox waste and cold-wake spikes**: Keeping 1,000 agent containers resident wastes ~90% of CPU and RAM during think and tool pauses, while cold-starting Python agent frameworks on demand adds ~3.4 s of setup CPU per agent and overwhelms node CPUs during simultaneous bursts.
2. **Broken KV locality after sandbox pause and resume**: When a paused agent wakes 30-300 seconds later, round-robin or queue-only routing lands its next turn on a different model server replica, forcing full prompt prefill recomputation and stranding KV blocks offloaded to the previous replica's Host DRAM.
3. **1,000-agent wake-storm hotspots**: Scraped Prometheus queue gauges lag behind millisecond-scale bursts. Without real-time in-flight prompt token accounting, a sudden 1,000-agent wake storm piles onto a single replica with a warm system prompt and blows up Time to First Token (TTFT).
4. **Cross-tier head-of-line blocking**: Background batch swarms and runaway tool loops flood model server queues, starving latency-sensitive interactive sessions.

This benchmark deploys a dense pool of 1,080 gVisor workers, builds the lean `--target base` image from
[`../actors/hermes/`](../actors/hermes/), creates 1,000 egress-restricted Hermes Agent sandboxes, drives
multi-turn teach and recall bursts across all three `InferenceObjective` priority tiers using
[`hermes_fleet_driver.py`](./hermes_fleet_driver.py), suspends and wakes the entire fleet from
`SNAPSHOT_FIDELITY_MEMORY` checkpoints, and measures the routing effect against a random-routing baseline.

### Reference Benchmark Highlights

Measured across 1,000 stateful Hermes Agent sandboxes (`NousResearch/hermes-agent`, SQLite session state under `/data/.hermes`) on `18` CPU nodes (`16 vCPU`, `62 GB` each) driving `vLLM` behind `llm-d`:

| Metric | Naive Baseline | Agent Substrate + `llm-d` | Mechanism |
| --- | --- | --- | --- |
| First-turn sandbox setup | `3,400 ms` | **`110 ms`** (`31x` faster) | Pre-warmed golden gVisor snapshot (`warmup.py` before `:8081/ready`) |
| Wake all 1,000 paused agents | Minutes (CPU thrash) | **`2.44 - 2.85 s`** (`0` failed) | Node-local gVisor checkpoint restore (`~56` agents/node) |
| Active sandbox footprint at 100 req/s | `100%` (`1,000` pods) | **`~9.2%` active (`90.8%` idle)** | Auto-wake on `atenet-router` ingress; zero-CPU pause between turns |
| Stateful session recall across pauses | Lost without external DB | **`99.99%`** (`14,679 / 14,681`, up to 28 pauses) | `SNAPSHOT_FIDELITY_MEMORY` preserves memory + SQLite `/data/.hermes` |
| Multi-turn KV cache hit rate & TTFT | `<15%` hit rate | **`80%+` hit rate (`2-4x` lower TTFT)** | `session-affinity-scorer` + `prefix-cache-scorer` + `token-load-scorer` + Host-DRAM KV offload |
| Interactive tier p95 TTFT under burst | Collapses with batch queue | **Flat interactive p95 TTFT** | `flowControl` bands (`100` / `0` / `-10`) + `agent-identity` per-session fairness |

### Validation on Agent Substrate v1.0.0

Measured by running this benchmark with Agent Substrate `v1.0.0`, the `llm-d` Router `v1.0.0` (`ROUTER_CHART_VERSION=v1.0.0`), and the default model server (`2 x TP=2` `Qwen/Qwen3-32B`, `vLLM v0.31.0`, native Host-DRAM offloading) on one 8 x H100 node. Model-server figures are deltas of `vLLM` `:8000/metrics` over the stated requests. The test cluster ran on GKE `1.37` with `c4d-standard-16` sandbox nodes on `hyperdisk-balanced` boot disks.

**1,000 Hermes agents** on 1,080 gVisor workers across `18` nodes of `16 vCPU` and `62 GB` each (the default sizing below):

| What | Result | How |
| --- | --- | --- |
| Burst, teach + recall (2,000 calls, concurrency 200) | `0` failed calls, recall `1,000 / 1,000`; prefix-cache hit rate `91.3%`, mean TTFT `166 ms` | [Drive 1,000 Hermes Agent Sandboxes End-to-End](#1-drive-1000-hermes-agent-sandboxes-end-to-end) |
| Recall after suspending the whole fleet | `1,000 / 1,000`, `0` failed calls | [Suspend the Fleet and Verify Recall](#2-suspend-the-fleet-and-verify-recall-from-snapshots) |
| Wake 1,000 suspended agents at once | all answering in `1.6 s` (p50 `424 ms`, p95 `738 ms`) | one trivial request per agent through `atenet-router` |
| Routing, ~2,400-token private prefix per session (1,000 follow-up requests) | mean TTFT `1.8 s`, model latency `3.8 s`, `477 GB` of KV reloaded from Host DRAM with this guide's routing vs. `2.2 s`, `7.8 s`, `272 GB` with random routing | [Measure the Routing Effect](#3-measure-the-routing-effect-baseline-comparison) with `--context-words 2000` |
| Priority tiers, burst at concurrency 400 | mean router queue time `0.0 s` (`100`), `7.9 s` (`0`), `9.2 s` (`-10`) | default `maxConcurrency: 128` |

**60 Hermes agents** on `3` nodes of `8 vCPU` and `32 GB` each (the [Small-Scale Trial](#small-scale-trial)):

| What | Result | How |
| --- | --- | --- |
| Recall after suspending the whole fleet | `60 / 60` | [Suspend the Fleet and Verify Recall](#2-suspend-the-fleet-and-verify-recall-from-snapshots) |
| Routing, sessions with a long private prefix (~6,000 prompt tokens, 180 follow-up requests) | prefix-cache hit rate `98.7%`, mean TTFT `97 ms` with this guide's routing vs. `73.1%`, `1,439 ms` with random routing | [Measure the Routing Effect](#3-measure-the-routing-effect-baseline-comparison) |
| Routing, short prompts (~785 prompt tokens, 240 requests) | `91.2%`, `62 ms` vs. `87.0%`, `54 ms`: little difference, the shared system prompt dominates | same, without `--context-words` |
| Priority tiers under saturation (`maxConcurrency: 4`, 60-agent burst) | mean router queue time `0.12 s` (`100`), `1.32 s` (`0`), `5.77 s` (`-10`); `premium-traffic` p50 turn `2.3 s` vs. `7.7 s` when every agent shares one tier | [Sizing `maxConcurrency`](../README.md#sizing-maxconcurrency) |

> [!IMPORTANT]
> Agent Substrate resumes an actor when a request arrives for it, but suspends one only when asked. The idle-footprint figure above depends on the caller suspending each agent after its turn; in this benchmark, suspending the fleet is an explicit step in [Suspend the Fleet and Verify Recall](#2-suspend-the-fleet-and-verify-recall-from-snapshots).

---

## Prerequisites

Complete the shared `llm-d` + Agent Substrate setup in the [parent guide](../README.md) first so these resources and environment variables exist in your cluster and shell:

- Verified `llm-d` Router (`agent-substrate-epp`), `vLLM` model servers with Host-DRAM KV offloading (`64k+` context), `InferenceObjective` priority tiers (`premium-traffic`, `standard-traffic`, `best-effort-traffic`), and the `hermes-api-key` Secret in `${NAMESPACE}`.
- Agent Substrate `v1.0.0` or later (`ate-system`, `atenet-router`, `kubectl-ate`), with `spiffe://cluster.local/ns/${NAMESPACE}/sa/hermes-fleet-driver` added to `atenet-router`'s `--ingress-allowed-spiffe-ids` allowlist.
- Shared environment variables exported from the parent guide (`REPO_ROOT`, `GUIDE_NAME`, `NAMESPACE`, `MODEL_NAME`, `LLMD_HOST`, `ROUTER_VALUES`, `ROUTER_STANDALONE_CHART`, `ROUTER_CHART_VERSION`, `EXTRA_HELM_ARGS`, `SUBSTRATE_WORKER_IMAGE`).
- Dedicated CPU nodes for the 1,000 Hermes sandboxes: `18` nodes with `16 vCPU`, `62 GB` RAM, and a fast `100 GB` boot disk each, all on the same CPU platform.

Export the benchmark sizing variables:

```bash
export ATESPACE=agent-hermes
export WORKLOAD_LABEL=hermes
export ACTOR_TEMPLATE=hermes-dense
export HERMES_AGENTS=1000
export HERMES_WORKER_REPLICAS=1080
export WORKER_CPU_REQUEST=10m
export WORKER_MEM_REQUEST=880Mi
export WORKER_CPU_LIMIT=1
export WORKER_MEM_LIMIT=1536Mi
export MAX_TOKENS=64
export CONTEXT_LENGTH=65536
export HERMES_TOOLSETS='[]'
export HERMES_CWD=/data
export HERMES_TURN_TRACE=0
export ACTOR_CPU_MILLICORES=1000
export ACTOR_MEM_BYTES=1073741824
```

### Small-Scale Trial

To run the benchmark on a smaller cluster first, keep every step below the same and override only the agent and worker counts after exporting the variables above (using `3` general-purpose nodes of `8 vCPU` and `32 GB` labeled `pool=hermes`; the taint is optional):

```bash
export HERMES_AGENTS=60
export HERMES_WORKER_REPLICAS=60
```

Lower `--concurrency` on the driver commands (for example, `--concurrency 60`) to match. This is the configuration behind the 60-agent validation table above.

---

## Deploy Benchmark Workers and Fleet Driver

### 1. Deploy the In-Cluster Hermes Fleet Driver

Deploy [`hermes-driver.yaml`](./hermes-driver.yaml) and [`hermes_fleet_driver.py`](./hermes_fleet_driver.py), an in-cluster client pod that wakes and drives the 1,000 Hermes sandboxes through `atenet-router` across the three `InferenceObjective` priority tiers:

```bash
kubectl create configmap hermes-fleet-driver-script \
  --from-file=hermes_fleet_driver.py=${REPO_ROOT}/guides/${GUIDE_NAME}/fleet-benchmark/hermes_fleet_driver.py \
  -n ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -
kubectl create configmap hermes-fleet-driver-config \
  --from-literal=LLMD_BASE_URL="http://${LLMD_HOST}:80/v1" \
  --from-literal=MODEL_NAME="${MODEL_NAME}" \
  --from-literal=ATENET_ADDR="atenet-router.ate-system.svc:443" \
  --from-literal=ATESPACE="${ATESPACE}" \
  -n ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f ${REPO_ROOT}/guides/${GUIDE_NAME}/fleet-benchmark/hermes-driver.yaml -n ${NAMESPACE}
kubectl wait --for=condition=Available deployment/hermes-fleet-driver -n ${NAMESPACE} --timeout=180s
```

### 2. Build the Pre-Warmed Hermes Agent Sandbox Image (`--target base`)

Build and push the lean `base` stage of [`../actors/hermes/`](../actors/hermes/) (`NousResearch/hermes-agent` pinned at commit `5ffbea8`, [`warmup.py`](../actors/hermes/warmup.py), and [`sitecustomize.py`](../actors/hermes/sitecustomize.py)), pinning `HERMES_IMAGE` by digest so every restored gVisor sandbox matches the golden snapshot. Log Docker in to your registry first (on GKE Artifact Registry, set `HERMES_IMAGE_REPO="<region>-docker.pkg.dev/<project>/<repo>/agent-hermes"`):

```bash
export HERMES_IMAGE_REPO="<registry>/<repository>/agent-hermes"
# The sandbox nodes are x86-64; --platform keeps a build on an Arm machine usable.
docker build --platform linux/amd64 --target base -t "${HERMES_IMAGE_REPO}:5ffbea8" ${REPO_ROOT}/guides/${GUIDE_NAME}/actors/hermes
docker push "${HERMES_IMAGE_REPO}:5ffbea8"
# The pushed image's digest reference: <repository>@sha256:<digest>
export HERMES_IMAGE="$(docker inspect --format='{{index .RepoDigests 0}}' "${HERMES_IMAGE_REPO}:5ffbea8")"
```

### 3. Label Nodes and Deploy the `WorkerPool` and `ActorTemplate`

Dedicate the 18 sandbox nodes to the Hermes workers by labeling them `pool=hermes` and tainting them so unrelated pods are not scheduled there:

```bash
# Repeat the label for every node that will host Hermes sandboxes
# (18 nodes for 1,000 agents), then taint them all.
kubectl label nodes "<node-name>" pool=hermes
kubectl taint nodes -l pool=hermes ate.dev/sandboxClass=hermes:NoSchedule
```

On GKE, you can create the labeled and tainted node pool directly instead of running `kubectl label` and `kubectl taint`:

```bash
gcloud container node-pools create hermes-c4d-pool \
  --cluster="<your-gke-cluster>" --zone="<zone>" --project="<project>" \
  --machine-type=c4d-standard-16 --num-nodes=18 \
  --disk-type=hyperdisk-balanced --disk-size=100 \
  --node-labels=pool=hermes \
  --node-taints=ate.dev/sandboxClass=hermes:NoSchedule
```

Apply [`../manifests/hermes-workerpool.yaml.tmpl`](../manifests/hermes-workerpool.yaml.tmpl) (`1,080` gVisor workers with `1536Mi` memory limit so the ~150 MiB checkpoint page cache never OOM-kills the gVisor sentry). `SUBSTRATE_WORKER_IMAGE` must match the Agent Substrate release installed on the cluster.

> [!IMPORTANT]
> **Every node that runs these workers must have the same CPU platform.** The golden snapshot is taken on whichever worker the seed sandbox lands on, and Agent Substrate restores a memory snapshot only onto workers whose CPU features cover the snapshot's. On other nodes it cold-boots the agent instead, which is far slower and, under a wake burst, can exceed the 30-second wakeup probe. Label and taint only one machine family for the pool (`pool=hermes`), and create the `ActorTemplate` after the pool is in place.

```bash
envsubst '${ATESPACE} ${WORKLOAD_LABEL} ${HERMES_WORKER_REPLICAS} ${SUBSTRATE_WORKER_IMAGE} ${WORKER_CPU_REQUEST} ${WORKER_MEM_REQUEST} ${WORKER_CPU_LIMIT} ${WORKER_MEM_LIMIT}' \
  < ${REPO_ROOT}/guides/${GUIDE_NAME}/manifests/hermes-workerpool.yaml.tmpl \
  | kubectl apply -f -
```

Create the `agent-hermes` `atespace` and register the `hermes-dense` `ActorTemplate` (`SNAPSHOT_FIDELITY_MEMORY`, `1Gi` sandbox limit), pointing `MODEL_BASE_URL` directly at the `llm-d` Router (`LLMD_BASE_URL`) and piping the secret key into `kubectl ate` without writing it to disk:

```bash
export LLMD_BASE_URL="http://${LLMD_HOST}:80/v1"
HERMES_API_KEY=$(kubectl get secret hermes-api-key -n ${NAMESPACE} -o jsonpath='{.data.HERMES_API_KEY}' | base64 -d)
kubectl ate create atespace ${ATESPACE} || true
TEMPLATE_VARS='${ATESPACE} ${ACTOR_TEMPLATE} ${WORKLOAD_LABEL} ${HERMES_IMAGE} ${HERMES_API_KEY} ${LLMD_BASE_URL}'
TEMPLATE_VARS="${TEMPLATE_VARS} "'${MODEL_NAME} ${MAX_TOKENS} ${CONTEXT_LENGTH} ${HERMES_TOOLSETS} ${HERMES_CWD} ${HERMES_TURN_TRACE} ${ACTOR_CPU_MILLICORES} ${ACTOR_MEM_BYTES}'
HERMES_API_KEY="${HERMES_API_KEY}" \
  envsubst "${TEMPLATE_VARS}" \
  < ${REPO_ROOT}/guides/${GUIDE_NAME}/manifests/hermes-template.yaml.tmpl \
  | kubectl ate create actor-template -f -
unset HERMES_API_KEY
```

### 4. Wait for the Golden Snapshot, Create 1,000 Actors, and Apply Egress Policies

**Always wait for the golden snapshot before creating or waking the 1,000 actors.** Substrate boots one seed sandbox, runs [`warmup.py`](../actors/hermes/warmup.py) (3 synthetic warmup turns answered in-process by [`sitecustomize.py`](../actors/hermes/sitecustomize.py)), and snapshots the warm Python + SQLite state once `:8081/ready` returns `200`. If the warm-up fails, the container exits instead of reporting ready and the loop below prints the build error:

```bash
while :; do
  GOLDEN=$(kubectl ate get actor-template -a ${ATESPACE} ${ACTOR_TEMPLATE} -o json \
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

Instantiate all 1,000 Hermes Agent actors (`agent-0001` through `agent-1000`):

```bash
seq -f "agent-%04g" 1 ${HERMES_AGENTS} \
  | xargs -P 32 -I {} kubectl ate create actor -a ${ATESPACE} --template ${ACTOR_TEMPLATE} {}
# Every agent must exist before continuing. New agents are listed as
# ACTOR_STATE_SUSPENDED until their first request.
echo "actors: $(kubectl ate get actors -a ${ATESPACE} 2>/dev/null | grep -c 'agent-') / ${HERMES_AGENTS}"
```

Apply the shared default-deny `EgressPolicy`
([`../manifests/hermes-egress-policy.yaml.tmpl`](../manifests/hermes-egress-policy.yaml.tmpl)) to every agent
so each sandbox can reach the `llm-d` Router host (`LLMD_HOST`, the host in `MODEL_BASE_URL`) and the
allowlisted read-only public HTTPS hosts (drop the `tlsPassthrough` block if you want a strictly air-gapped
router-only policy):

```bash
HERMES_EGRESS_POLICY=$(mktemp)
envsubst '${LLMD_HOST}' \
  < ${REPO_ROOT}/guides/${GUIDE_NAME}/manifests/hermes-egress-policy.yaml.tmpl > "${HERMES_EGRESS_POLICY}"
seq -f "agent-%04g" 1 ${HERMES_AGENTS} \
  | xargs -P 32 -I {} kubectl ate create egress-policy {} -a ${ATESPACE} -f "${HERMES_EGRESS_POLICY}"
# A create can be lost to a transient connection error among the 1,000
# calls. Find agents left without a policy and create it for them.
HERMES_EGRESS_MISSING=$(seq -f "agent-%04g" 1 ${HERMES_AGENTS} \
  | xargs -P 32 -I {} sh -c "kubectl ate get egress-policy {} -a ${ATESPACE} 2>&1 | grep -q 'has no egress policy' && echo {} || true")
echo "agents without an egress policy: ${HERMES_EGRESS_MISSING:-none}"
for actor in ${HERMES_EGRESS_MISSING}; do
  kubectl ate create egress-policy ${actor} -a ${ATESPACE} -f "${HERMES_EGRESS_POLICY}"
done
rm -f "${HERMES_EGRESS_POLICY}"
```

---

## Run the 1,000-Agent Fleet Benchmark

### 1. Drive 1,000 Hermes Agent Sandboxes End-to-End

Wake all 1,000 Hermes sandboxes simultaneously through `atenet-router` (`10%` `premium-traffic`, `30%` `standard-traffic`, `60%` `best-effort-traffic`), teach each agent its deterministic codename on Turn 1 (`X-Hermes-Session-Id: agent-NNNN-g1` + per-tier `x-llm-d-inference-objective`), and verify Turn-2 stateful recall. The driver exits non-zero if calls fail or agents do not recall their codename:

```bash
kubectl exec deploy/hermes-fleet-driver -n ${NAMESPACE} -- \
  python3 /opt/driver/hermes_fleet_driver.py \
    --agents ${HERMES_AGENTS} \
    --turns 2 \
    --concurrency 200
```

Expected progression across turns:

- **Turn 1**: All 1,000 sandboxes auto-wake from the pre-warmed golden gVisor snapshot (`~110 ms` first-turn setup), while `prefix-cache-scorer` reuses the shared `AGENTS.md` system prompt, `token-load-scorer` spreads the wake burst across `vLLM` replicas in real time, and Flow Control prioritizes `premium-traffic` (`100`) ahead of `standard-traffic` (`0`) and `best-effort-traffic` (`-10`).
- **Turn 2**: `session-affinity-scorer` routes each `X-Hermes-Session-Id` back to the replica holding its Turn-1 KV blocks, yielding lower E2E latency and near-100% codename `Recall`.

### 2. Suspend the Fleet and Verify Recall from Snapshots

Suspend every agent. `SNAPSHOT_FIDELITY_MEMORY` checkpoints process memory and the root filesystem (including `/data/.hermes` SQLite state), and each suspended agent releases its worker:

```bash
seq -f "agent-%04g" 1 ${HERMES_AGENTS} \
  | xargs -P 32 -I {} kubectl ate suspend actor -a ${ATESPACE} {} >/dev/null
echo "suspended actors: $(kubectl ate get actors -a ${ATESPACE} | grep -c ACTOR_STATE_SUSPENDED) / ${HERMES_AGENTS}"
```

Ask every agent for its codename **without teaching it again** (`--recall-only`). Each request through `atenet-router` wakes its sandbox from that agent's own snapshot and routes the LLM call back to its bound `llm-d` replica via `X-Hermes-Session-Id`, so recall succeeds only if the session state survived the suspend. The driver exits non-zero if more than `1%` of calls fail or fewer than `99%` of agents recall their codename (`--max-error-pct`, `--min-recall-pct`):

```bash
kubectl exec deploy/hermes-fleet-driver -n ${NAMESPACE} -- \
  python3 /opt/driver/hermes_fleet_driver.py \
    --agents ${HERMES_AGENTS} \
    --turns 1 \
    --recall-only \
    --concurrency 200
```

### 3. Measure the Routing Effect (Baseline Comparison)

The driver's default prompts are short, so most of each prompt is the shared system prompt cached on every replica. Routing matters once sessions carry their own long history. `--context-words` appends per-session filler to the teach turn (about 1.2 tokens per word) to model long private prefixes:

```bash
# Teach turn: every session's private prefix is new everywhere.
kubectl exec deploy/hermes-fleet-driver -n ${NAMESPACE} -- \
  python3 /opt/driver/hermes_fleet_driver.py \
    --agents ${HERMES_AGENTS} --turns 1 --generation 2 --context-words 2000 --concurrency 200

# Follow-up turn: each session resends its long prefix.
kubectl exec deploy/hermes-fleet-driver -n ${NAMESPACE} -- \
  python3 /opt/driver/hermes_fleet_driver.py \
    --agents ${HERMES_AGENTS} --turns 1 --recall-only --generation 2 --context-words 2000 --concurrency 200
```

Note the `wall=` time the driver prints for the follow-up turn, and inspect the `vLLM` prefix-cache and
Host-DRAM KV offload counters from the [parent
guide](../README.md#inspect-vllm-prefix-cache-and-host-dram-kv-offload-metrics) before and after it. Then
measure the same two turns against a baseline that picks a model server at random: install the router with
[`../router/agent-substrate.baseline-random.values.yaml`](../router/agent-substrate.baseline-random.values.yaml)
(same Flow Control and session identity, no scorers) and repeat with a new `--generation`:

```bash
helm upgrade --install ${GUIDE_NAME} \
    ${ROUTER_STANDALONE_CHART} \
    -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
    -f ${REPO_ROOT}/guides/${GUIDE_NAME}/router/${GUIDE_NAME}.baseline-random.values.yaml \
    ${EXTRA_HELM_ARGS} \
    -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
kubectl rollout status deployment/${GUIDE_NAME}-epp -n ${NAMESPACE} --timeout=300s

kubectl exec deploy/hermes-fleet-driver -n ${NAMESPACE} -- \
  python3 /opt/driver/hermes_fleet_driver.py \
    --agents ${HERMES_AGENTS} --turns 1 --generation 3 --context-words 2000 --concurrency 200
kubectl exec deploy/hermes-fleet-driver -n ${NAMESPACE} -- \
  python3 /opt/driver/hermes_fleet_driver.py \
    --agents ${HERMES_AGENTS} --turns 1 --recall-only --generation 3 --context-words 2000 --concurrency 200
```

In the validation above, the follow-up turn across 1,000 agents took about `20 s` with this guide's routing and about `40 s` with random routing. Reinstall the router with `ROUTER_VALUES` afterwards ([parent guide Step 1](../README.md#1-deploy-the-llm-d-router)); a reinstall restarts the EPP and resets its metrics.

Size `--context-words` to the fleet: `2000` (about 2,400 tokens per session) suits 1,000 agents on the default two replicas, and each pass takes a few minutes. With `5000` at that scale, sessions outgrow GPU memory and the Host-DRAM tier, so both routers recompute every prefix and show no difference. In the [Small-Scale Trial](#small-scale-trial) with 60 agents, use `5000`.

#### Sizing the Host-DRAM Tier for Session Length

A replica can reuse a session's prefix only from what it still holds: GPU memory first, then its Host-DRAM tier (`cpu_bytes_to_use`, `300 GiB` per replica by default). Once the fleet's combined session history outgrows both, evicted prefixes are recomputed. Measured with 1,000 agents and one follow-up turn per session:

| Private context per session | Replicas | KV reloaded from Host DRAM | Mean TTFT |
| --- | --- | --- | --- |
| ~2,400 tokens | 2 | `477 GB` | `1.8 s` |
| ~2,400 tokens | 4 | `549 GB` | `0.6 s` |
| ~6,000 tokens | 2 | `0 GB` | `20.4 s` |
| ~6,000 tokens | 4 | `605 GB` | `10.1 s` |

Size replicas and `cpu_bytes_to_use` for `agents x expected session tokens`, or add the shared-filesystem tier from [Tiered Prefix Cache](../../tiered-prefix-cache/README.md).

### 4. Inspect EPP Flow-Control and Session Metrics

Grant `/metrics` scrape RBAC to `hermes-fleet-driver` and inspect per-band queue depth, dispatch counts, and `agent-identity` per-session fairness resolution on `:9090/metrics`:

```bash
kubectl create clusterrole ${GUIDE_NAME}-metrics-reader \
    --verb=get --non-resource-url=/metrics \
    --dry-run=client -o yaml | kubectl apply -f -
kubectl create clusterrolebinding ${GUIDE_NAME}-metrics-reader \
    --clusterrole=${GUIDE_NAME}-metrics-reader \
    --serviceaccount=${NAMESPACE}:hermes-fleet-driver \
    --dry-run=client -o yaml | kubectl apply -f -
kubectl create clusterrolebinding ${GUIDE_NAME}-epp-auth-delegator \
    --clusterrole=system:auth-delegator \
    --serviceaccount=${NAMESPACE}:${GUIDE_NAME}-epp \
    --dry-run=client -o yaml | kubectl apply -f -
```

```bash
kubectl exec deploy/hermes-fleet-driver -n ${NAMESPACE} -- python3 -c '
import os, urllib.request
token = open("/var/run/secrets/kubernetes.io/serviceaccount/token").read().strip()
epp = os.environ["LLMD_BASE_URL"].split("/v1")[0].replace(":80", ":9090")
req = urllib.request.Request(epp + "/metrics", headers={"Authorization": "Bearer " + token})
for line in urllib.request.urlopen(req, timeout=10).read().decode().splitlines():
    if line.startswith(("llm_d_epp_flow_control_", "llm_d_epp_fairness_id_resolved_total")):
        print(line)
'
```

Look for `llm_d_epp_flow_control_queue_size` and `llm_d_epp_flow_control_request_queue_duration_seconds_count`
labeled by `priority="100"`, `priority="0"`, and `priority="-10"`, along with
`llm_d_epp_fairness_id_resolved_total{source="agent_identity"}` per `X-Hermes-Session-Id`. Under saturation,
queue depth accumulates in `priority="-10"` (`best-effort-traffic`) while `priority="100"` (`premium-traffic`)
drains immediately. To read `vLLM` HBM prefix-cache hit rates and Host-DRAM offload bytes across replicas, run
the scrape loop in the [parent
guide](../README.md#inspect-vllm-prefix-cache-and-host-dram-kv-offload-metrics).

---

## Benchmark Troubleshooting

For shared `llm-d` Router, `vLLM` context-length, `EgressPolicy`, SPIFFE allowlist, mixed CPU platform, and Flow Control troubleshooting, see [Troubleshooting in the parent guide](../README.md#troubleshooting). Benchmark-specific issues:

- **gVisor workers OOM-killed during `SuspendActor`**: Check `dmesg` or pod `Last State: OOMKilled` on `hermes-workerpool`. Suspending a warm Hermes sandbox writes a `~150 MiB` checkpoint whose page cache is charged to the worker and sandbox cgroups; keep `ActorTemplate` memory at `1Gi` (`ACTOR_MEM_BYTES=1073741824`) and `WorkerPool` memory limit at `1536Mi` (`WORKER_MEM_LIMIT=1536Mi`).
- **Slow 1,000-agent wake (`> 5 s`) or `atenet-router` `HTTP 504`**: Verify that the golden snapshot (`GOLDEN TAG` in `kubectl ate get actor-templates -a ${ATESPACE}`) finished building *before* creating the 1,000 actors, and confirm `18+` sandbox nodes (`<= 60` agents/node) with fast boot disks so node I/O does not stall on concurrent snapshot reads. Do not retry `HTTP 504` responses from `atenet-router`, as a Hermes turn appends to SQLite and is non-idempotent.

---

## Benchmark Cleanup

Remove the 1,000 Agent Substrate actors and their egress policies, `hermes-dense` `ActorTemplate`, `agent-hermes` `atespace`, fleet driver Deployment and ConfigMaps, and benchmark metrics RBAC without disturbing the shared `llm-d` stack:

```bash
if kubectl ate get atespace ${ATESPACE} >/dev/null 2>&1; then
  seq -f "agent-%04g" 1 ${HERMES_AGENTS} \
    | xargs -P 32 -I {} kubectl ate delete egress-policy {} -a ${ATESPACE} || true
  seq -f "agent-%04g" 1 ${HERMES_AGENTS} \
    | xargs -P 32 -I {} kubectl ate delete actor -a ${ATESPACE} {} || true
  kubectl ate delete actor-template -a ${ATESPACE} ${ACTOR_TEMPLATE} || true
  kubectl ate delete atespace ${ATESPACE} || true
fi
kubectl delete namespace ${ATESPACE} --ignore-not-found=true

kubectl delete -f ${REPO_ROOT}/guides/${GUIDE_NAME}/fleet-benchmark/hermes-driver.yaml -n ${NAMESPACE} --ignore-not-found=true
kubectl delete configmap hermes-fleet-driver-script hermes-fleet-driver-config -n ${NAMESPACE} --ignore-not-found=true
kubectl delete clusterrolebinding ${GUIDE_NAME}-metrics-reader ${GUIDE_NAME}-epp-auth-delegator --ignore-not-found=true
kubectl delete clusterrole ${GUIDE_NAME}-metrics-reader --ignore-not-found=true
```

If you dedicated sandbox nodes solely for this benchmark, remove the label and taint (or delete the GKE node pool with `gcloud container node-pools delete hermes-c4d-pool`):

```bash
kubectl taint nodes -l pool=hermes ate.dev/sandboxClass=hermes:NoSchedule-
kubectl label nodes -l pool=hermes pool-
```

To tear down the shared `llm-d` Router, model servers, `InferenceObjective`s, `hermes-api-key`, and `${NAMESPACE}`, follow [Cleanup in the parent guide](../README.md#cleanup).
