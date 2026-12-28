# Inference Resiliency with llm-d

> [!IMPORTANT]
> **Experimental.** The commands below stop a model worker on purpose. Use a test cluster.

```text
Tier: 1 (Experimental)
Reference environment: OpenShift with RoCE, eight NVIDIA H100 80 GB GPUs, vLLM,
Qwen/Qwen3-30B-A3B.
Gaps to Tier 2: the IRO and vLLM image tags are placeholders until their releases,
so the deploy steps can't run yet. The full walkthrough has not been run on a cluster.
```

See [Guides: Definition and Policy](../GUIDES-POLICY.md) for what the tiers mean.

## Overview

When one GPU worker fails, how soon can its group answer requests again? Do you have to wait for
a replacement to start and load the model?

With [wide expert parallelism (Wide-EP)](../wide-ep/README.md), workers share parts of the model
called experts. Even a request sent to a healthy worker can stall if it needs an expert on the
failed one. Sending traffic to another worker in the same group won't fix that.

The [llm-d Resiliency Operator (IRO)](https://github.com/llm-d-incubation/llm-d-resiliency)
repairs the group in place. The healthy workers keep the model in memory, take over the missing
experts and go back to serving while Kubernetes starts a new Pod. Adding that Pod takes a second
interruption, because the group closes again while the new worker loads the model. A second replica
carries the traffic through both.

## What you get

Two replicas of the same model behind the llm-d Router. Each replica is a group of four workers,
one GPU per Pod. You'll stop one worker and watch what happens to both.

```mermaid
flowchart LR
    C[Client] --> R[llm-d Router]
    R --> A["Replica 0<br/>4 workers"]
    R --> B["Replica 1<br/>4 workers"]
    I[IRO] -. "watches, repairs,<br/>opens and closes gates" .-> A
    I -.-> B
```

| Stage | Replica 0 | Replica 1 |
| --- | --- | --- |
| A worker's vLLM process dies | Stops taking requests | Serves |
| The other three take over its experts | Serves on three workers | Serves |
| The replacement loads the model and joins | Stops taking requests again | Serves |
| Repair is done | Serves on four workers | Serves |

Each worker Pod has a gate, a small proxy in front of vLLM. IRO opens it only after it has checked
that the worker can answer a request. The router sends requests only to workers with open gates.

IRO reports all this in one `EngineGroup` object, which it creates for the
[LeaderWorkerSet](https://lws.sigs.k8s.io/docs/overview/) that runs the workers.

### What this doesn't cover

- **Requests already running on the damaged replica can fail.** Nothing retries them for you.
- **Losing a whole Pod, a node, a replica's leader (its first Pod) or two workers at once.** IRO
  can't repair these in place, so that replica has to be rebuilt. The other one keeps serving.
- **A worker that hangs but doesn't exit.** IRO acts only once it can prove the process is gone.

Replica 1 carries all the traffic while replica 0 is closed, including the whole time the replacement
loads the model. Leave it enough headroom.

## Supported Accelerators and Model Servers

<!-- guide:support start -->
| Accelerator | `ACCELERATOR_TYPE` | Served model | vLLM | Notes |
| --- | --- | --- | --- | --- |
| NVIDIA GPU | `gpu` | `Qwen/Qwen3-30B-A3B` | 🟡 community | 8× H100 80 GB · `LeaderWorkerSet`: 2 replicas of 4 Pods, one GPU each · NIXL EP over RoCE · `INFRA_PROVIDER`: `ocp` |

✅ validated: covered by a nightly E2E workflow · 🟡 community: maintained by the hardware vendor or community, not covered by nightly E2E · ❌ not supported: tracked in the linked issue · — no configuration.
<!-- guide:support end -->

## Prerequisites

- The [client tools](../../helpers/client-setup/README.md), plus Python 3.10 or later, OpenSSL and `jq`.
- An OpenShift test cluster with the
  [LeaderWorkerSet controller](https://lws.sigs.k8s.io/docs/installation/) `v1.0.0` or later.
- Eight H100 80 GB GPUs with GPU-initiated RDMA between Pods. See
  [RDMA and Networking Configuration](../../docs/infrastructure/rdma/README.md). If your nodes limit
  locked memory, the workers also need the `IPC_LOCK` capability and an SCC that allows it.
- One SR-IOV network interface per Pod. If your network or RDMA resources have different names,
  change them in the [OpenShift overlay](modelserver/gpu/vllm/ocp/kustomization.yaml).
- A default StorageClass that supports `ReadWriteMany`, with 200 GiB free. All workers read the
  model from one shared volume, so a replacement doesn't download it again.
- Permission to install CRDs and cluster roles, create a namespace, and run `kubectl exec` and
  `kubectl port-forward`.

### Get the guide

<!-- guide:prerequisites.clone start -->
<!-- llm-d-cicd:skip start -->
```bash
export BRANCH=main
git clone https://github.com/llm-d/llm-d.git && cd llm-d && git checkout ${BRANCH}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:prerequisites.clone end -->

### Configure the environment

`CTX` pins every command to your current cluster, including the one that stops a worker.
Check that it's the test cluster.

<!-- guide:env.static start -->
```bash
export REPO_ROOT="$(git rev-parse --show-toplevel)"
export GUIDE_NAME=inference-resiliency
export GUIDE_DIR="${REPO_ROOT}/guides/${GUIDE_NAME}"
export NAMESPACE=llm-d-iro
export ACCELERATOR_TYPE=gpu # options: gpu
export MODEL_SERVER=vllm # options: vllm
export INFRA_PROVIDER=ocp # options: ocp
export CTX="$(kubectl config current-context)"
source "${REPO_ROOT}/guides/env.sh" # defines GAIE_URL and the router chart version
```
<!-- guide:env.static end -->

### Prepare the cluster

Install the InferencePool CRD.

<!-- guide:prerequisites.gaie start -->
```bash
kubectl --context "$CTX" apply -f \
  "https://github.com/kubernetes-sigs/gateway-api-inference-extension/${GAIE_URL}/v1-manifests.yaml"
```
<!-- guide:prerequisites.gaie end -->

Create the namespace. If it already exists, choose another name, because cleanup deletes it.
To start over after a failed step, run [Cleanup](#cleanup) first.

<!-- guide:prerequisites.namespace start -->
```bash
kubectl --context "$CTX" create namespace "$NAMESPACE"
```
<!-- guide:prerequisites.namespace end -->

Create three separate keys. IRO uses them to reach vLLM, start workers and send its own test
requests through the router.

<!-- guide:prerequisites.secrets start -->
```bash
for key in iro-engine-key iro-launcher-key iro-router-key; do
  openssl rand -hex 32 | tr -d '\n' |
    kubectl --context "$CTX" -n "$NAMESPACE" create secret generic "$key" --from-file=token=/dev/stdin
done
```
<!-- guide:prerequisites.secrets end -->

## Deploy

### 1. Download the model

Workers start only when the model files are already on the shared volume.

<!-- guide:deploy.model start -->
```bash
kubectl --context "$CTX" -n "$NAMESPACE" apply \
  -f "$REPO_ROOT/guides/recipes/modelserver/components/model-cache/model-cache-pvc.yaml"
kubectl --context "$CTX" -n "$NAMESPACE" apply -k "$GUIDE_DIR/model-cache"
kubectl --context "$CTX" -n "$NAMESPACE" wait --for=condition=Complete job/download-model --timeout=60m
```
<!-- guide:deploy.model end -->

### 2. Install the router

If no worker is open, the router returns an error.

<!-- guide:deploy.standalone start -->
```bash
helm install "$GUIDE_NAME" "$ROUTER_STANDALONE_CHART" \
  --kube-context "$CTX" -n "$NAMESPACE" --version "$ROUTER_CHART_VERSION" \
  -f "$REPO_ROOT/guides/recipes/router/base.values.yaml" \
  -f "$GUIDE_DIR/router/$GUIDE_NAME.values.yaml"
```
<!-- guide:deploy.standalone end -->

### 3. Install IRO

<!-- guide:deploy.iro start -->
```bash
kubectl --context "$CTX" -n "$NAMESPACE" apply -k "$GUIDE_DIR/iro"
kubectl --context "$CTX" -n "$NAMESPACE" rollout status deployment/iro --timeout=5m
```
<!-- guide:deploy.iro end -->

### 4. Start the workers

IRO starts vLLM on each worker, checks that every one can answer a request and then opens it to
traffic. The last command waits for `FullCapacity`, when both replicas serve on all four workers.

<!-- guide:deploy.modelserver start -->
```bash
kubectl --context "$CTX" -n "$NAMESPACE" apply \
  -k "$GUIDE_DIR/modelserver/$ACCELERATOR_TYPE/$MODEL_SERVER/$INFRA_PROVIDER"
kubectl --context "$CTX" -n "$NAMESPACE" wait --for=create enginegroup/iro-qwen --timeout=5m
kubectl --context "$CTX" -n "$NAMESPACE" wait --for=condition=FullCapacity enginegroup/iro-qwen --timeout=30m
```
<!-- guide:deploy.modelserver end -->

## Verify

### Check both replicas

<!-- guide:verify.tests.status start -->
```bash
kubectl --context "$CTX" -n "$NAMESPACE" get enginegroup iro-qwen
```
<!-- guide:verify.tests.status end -->

```text
NAME       REPLICAS   SERVING   MODE      AVAILABLE   FULLCAPACITY   BLOCKED   REASON              AGE
iro-qwen   2          2         Recover   True        True           False     AllMembersServing   5m
```

Send a few requests through the router. The [script](verify.py) counts how many
each replica answered. The router picks by load, so the split can be uneven.

<!-- guide:verify.tests.request start -->
```bash
python3 "$GUIDE_DIR/verify.py"
```
<!-- guide:verify.tests.request end -->

### Stop a worker

This kills vLLM on the last worker of replica 0 while requests keep coming. The Pod and its node stay up.

<!-- guide:verify.tests.recovery start -->
<!-- llm-d-cicd:skip start -->
```bash
python3 "$GUIDE_DIR/verify.py" --fail-worker
```
<!-- llm-d-cicd:skip end -->
<!-- guide:verify.tests.recovery end -->

The left column is the number of seconds since the kill. How long each stage takes depends on your cluster.

```text
   0s  Stopped vLLM on iro-qwen-0-3
 ...s  IRO saw the fault
 ...s  iro-qwen-0 serves on three workers
 ...s  The replacement is joining
 ...s  iro-qwen-0 serves on four workers

ok    iro-qwen-1 kept its route and its workers
ok    iro-qwen-1 answered ... requests during the repair
ok    iro-qwen-0 served on three workers before the replacement joined
ok    The three healthy workers were never restarted
```

A full restart would also bring traffic back, so the last two checks are the ones that prove an
in-place repair. The healthy workers are still the same processes and never reloaded the model.

The script also counts the requests that failed. Expect some around the kill. They don't fail the test.

## Cleanup

Remove the workers first, while IRO is still running. It has to confirm that they stopped before
it lets go of the `EngineGroup`.

<!-- guide:cleanup.workload start -->
```bash
kubectl --context "$CTX" -n "$NAMESPACE" delete leaderworkerset iro-qwen --ignore-not-found
kubectl --context "$CTX" -n "$NAMESPACE" wait --for=delete pod -l leaderworkerset.sigs.k8s.io/name=iro-qwen --timeout=5m
kubectl --context "$CTX" -n "$NAMESPACE" wait --for=delete enginegroup/iro-qwen --timeout=2m
```
<!-- guide:cleanup.workload end -->

If the last command times out, IRO missed a Pod's final status. Once the second command has
confirmed that all the Pods are gone, release the `EngineGroup` yourself.

<!-- guide:cleanup.finalizer start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl --context "$CTX" -n "$NAMESPACE" patch enginegroup iro-qwen --type=merge -p '{"metadata":{"finalizers":null}}'
```
<!-- llm-d-cicd:skip end -->
<!-- guide:cleanup.finalizer end -->

Then remove everything else, including the downloaded model.

<!-- guide:cleanup.namespace start -->
```bash
helm uninstall "$GUIDE_NAME" --kube-context "$CTX" -n "$NAMESPACE" --ignore-not-found
kubectl --context "$CTX" delete namespace "$NAMESPACE"
```
<!-- guide:cleanup.namespace end -->

The `EngineGroup` CRD is shared by the whole cluster. Delete it only if nobody else uses IRO.
The InferencePool CRD is shared too, and other llm-d guides need it.

<!-- guide:cleanup.crd start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl --context "$CTX" delete crd enginegroups.iro.llm-d.ai
```
<!-- llm-d-cicd:skip end -->
<!-- guide:cleanup.crd end -->

## Troubleshooting

Start with what IRO is doing on each replica.

<!-- guide:verify.tests.replicas start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl --context "$CTX" -n "$NAMESPACE" get enginegroup iro-qwen -o json | jq -r '
  .status.replicas[]? | [
    .leaderPodName,
    "\(.admitted // [] | length) workers",
    (.pendingAction.kind // "no action"),
    (.conditions[]? | select(.type == "Blocked") | "blocked=\(.status) \(.reason)")
  ] | @tsv'
```
<!-- llm-d-cicd:skip end -->
<!-- guide:verify.tests.replicas end -->

A reason with `blocked=False` is only progress. With `blocked=True`, IRO is waiting for something.

| What you see | What to check |
| --- | --- |
| The model download doesn't finish | `kubectl logs job/download-model` in the guide's namespace, and whether the volume is bound. |
| No `EngineGroup` appears | IRO's logs, and the `iro.llm-d.ai` annotations on the LeaderWorkerSet. |
| Workers run but never open | The model download Job, then RDMA. A worker must reach every other worker in its group first. |
| Replica 0 stays on three workers | Whether the new Pod got a GPU and a network interface. Replica 1 must also be healthy before IRO adds the worker back. |
| `DisruptionBudgetDenied` | A PodDisruptionBudget is stopping IRO from replacing the failed Pod. |
| `WaitingForScaleProtection` | An autoscaler can remove one of the replicas. Set its minimum to 2. |
| `LeaderLost`, `MultipleFailures` or `UnprovenMembership` | A leader, several workers, or a Pod or node was lost. IRO can't repair this replica in place. |
| Requests return 503 | Neither replica is open, or the request reached a worker just as it closed. Retry it. |

<!-- guide:verify.tests.logs start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl --context "$CTX" -n "$NAMESPACE" get events --sort-by=.metadata.creationTimestamp
kubectl --context "$CTX" -n "$NAMESPACE" logs -l app.kubernetes.io/name=iro --prefix --tail=50
kubectl --context "$CTX" -n "$NAMESPACE" logs -l leaderworkerset.sigs.k8s.io/name=iro-qwen -c engine --prefix --tail=20
```
<!-- llm-d-cicd:skip end -->
<!-- guide:verify.tests.logs end -->

## Tuning

If you adapt this to your own model, keep these four things.

- **Room for the missing experts.** Three workers must be able to hold every expert. Here
  `num_redundant_experts` reserves that space, and it uses GPU memory all the time.
- **At least two replicas.** IRO closes a replica while its replacement loads the model. By default it
  waits until another replica is serving.
- **`restartPolicy: None` on the LeaderWorkerSet.** Otherwise one failed worker restarts its whole group.
- **No liveness probe on vLLM.** IRO pauses workers during a repair, and a restart would lose the model.

IRO's timeouts are in the `iro-config` ConfigMap. `growthTimeout` has to cover the time a
replacement needs to start and load the model.
