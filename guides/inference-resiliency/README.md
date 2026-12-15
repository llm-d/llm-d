# Inference Resiliency with llm-d

## Overview

When one GPU worker fails, how soon can the group answer requests again? Do you have to wait for
a replacement to start and load the model?

With [wide expert parallelism (Wide-EP)](https://github.com/llm-d/llm-d/tree/main/guides/wide-ep),
workers share parts of the model called experts. Even a request sent to a healthy worker can stall
if it needs an expert on the failed worker. Sending traffic elsewhere within the same group
won't fix that dependency.

The [llm-d Resiliency Operator (IRO)](https://github.com/llm-d-incubation/llm-d-resiliency-operator)
coordinates recovery across the group. When the workers can recover in place, the healthy ones
keep the model in memory. They can start answering requests again while a replacement starts up.

## What you get

You'll run one group of four workers behind the llm-d Router and interrupt a streamed reply twice.
Watch for two separate milestones. **Service returns** when the group can answer requests again.
**Full capacity returns** when all four workers can serve.

| What happens | How the group recovers | What you'll see |
| --- | --- | --- |
| A worker stops responding briefly | The group pauses and retries together. | The same four workers resume serving. |
| A worker dies | The remaining workers take over its share of the model. | Three workers resume serving, then a replacement joins them. |

In both tests, the whole group pauses. The router stops sending new requests to workers
as it learns they're unavailable. A stream can break, and new requests can fail during the pause
because this example has no second group to take the traffic.

IRO records how recovery ended. Look for `Recovered` when all four workers can serve again.
If the replacement misses its deadline, the group can keep serving on three workers (`Shrunk`).
If IRO can't recover safely in place, it requests a full restart (`Reset`) and every worker
loads the model again.

## Prerequisites

This experimental example runs vLLM with one data parallel (DP) rank per Pod.
Each rank runs on one GPU. For four GPUs on one node, see the [single-Pod quickstart](quickstart/README.md).

Use an isolated test cluster. The tests stop a worker and use an authenticated launcher over plain HTTP.

- An OpenShift test cluster running the [LeaderWorkerSet controller](https://lws.sigs.k8s.io/docs/installation/)
  with the InferencePool CRD. The reference setup uses [LeaderWorkerSet v1.0.0](https://github.com/kubernetes-sigs/lws/releases/tag/v1.0.0)
  and [InferencePool v1.6.2](https://github.com/kubernetes-sigs/gateway-api-inference-extension/releases/tag/v1.6.2).
- Four H100 80 GB GPUs with a driver that supports CUDA 13. NIXL EP needs GPU-initiated RDMA
  between Pods. Each Pod requests 2 CPUs, 48 GiB of RAM and 100 GiB of ephemeral storage.
  The router requests another 8 CPUs and 16 GiB of RAM.
- One SR-IOV network interface per Pod. The [OpenShift configuration](modelserver/gpu/vllm/ocp/kustomization.yaml)
  uses `default/compute-p1v0` on `net1`, with `openshift.io/p1_sriov_nodepolicy` and `rdma/roce_gdr`.
  If your cluster uses different names, change them in that file before deploying.
- Access to [Qwen/Qwen3-30B-A3B](https://huggingface.co/Qwen/Qwen3-30B-A3B). Each Pod downloads about 57 GiB.
- Permission to create and delete the test namespace and its workloads, install the router's
  cluster roles and bindings, read logs and run `kubectl exec`.
- Bash, Git, Helm 3, `kubectl` 1.32 or later, Python 3.10 or later, OpenSSL and `jq`.

### What in-place recovery needs

The example sets this up for you. If you're adapting an existing deployment, check these settings first.

- **Engine and capacity.** The engine must be able to pause and change which workers share the model.
  After one worker fails, the remaining GPUs need enough room for every expert.
  This example reserves extra space for experts so three workers can take over the work of four.
- **Worker replacement.** The workload must let IRO replace one worker without restarting the others.
  The four-Pod example uses `restartPolicy: None` on the LeaderWorkerSet.
- **Health checks and routing.** A paused worker is still alive. Keep it out of the router's
  choices while it recovers, and make sure a liveness probe won't restart it during the pause.

### Get the guide

<!-- guide:prerequisites.clone start -->
<!-- llm-d-cicd:skip start -->
```bash
git clone https://github.com/llm-d/llm-d.git
cd llm-d
```
<!-- llm-d-cicd:skip end -->
<!-- guide:prerequisites.clone end -->

In the same Bash session, export `KUBECONFIG` (absolute path) and `CTX` (test context).
Set `IRO_TAG`, `VLLM_TAG` and `ROUTER_CHART_VERSION` to matching release versions.
Use IRO with capacity restoration, vLLM with fault-tolerant elastic EP and a router that supports
per-rank health filtering.

<!-- guide:env.static start -->
```bash
export REPO_ROOT="$(git rev-parse --show-toplevel)"
export GUIDE_NAME=inference-resiliency
export GUIDE_DIR="${REPO_ROOT}/guides/${GUIDE_NAME}"
export NAMESPACE=llm-d-iro
export ACCELERATOR_TYPE=gpu # options: gpu
export MODEL_SERVER=vllm # options: vllm
export INFRA_PROVIDER=ocp # options: ocp
export MODEL=Qwen/Qwen3-30B-A3B
export KUBECONFIG="${KUBECONFIG:?Set the path to your test kubeconfig}"
export CTX="${CTX:?Set the name of your test context}"
export LAYOUT="${LAYOUT:-distributed}"
export IRO_TAG="${IRO_TAG:?Set the integrated IRO image tag}"
export VLLM_TAG="${VLLM_TAG:?Set the matching vLLM image tag}"
export ROUTER_CHART_VERSION="${ROUTER_CHART_VERSION:?Set the llm-d Router chart version}"
source "${REPO_ROOT}/guides/env.sh"
```
<!-- guide:env.static end -->

Check that the cluster serves LeaderWorkerSet `v1` and InferencePool `v1`.

<!-- guide:prerequisites.cluster start -->
```bash
kubectl --context "$CTX" get crd leaderworkersets.leaderworkerset.x-k8s.io \
  inferencepools.inference.networking.k8s.io \
  -o 'custom-columns=NAME:.metadata.name,SERVED:.spec.versions[?(@.served==true)].name'
```
<!-- guide:prerequisites.cluster end -->

Create a fresh namespace and a key for the launcher. Keep this shell open for cleanup.
If setup fails, stop here and check the error before deploying.

<!-- guide:prerequisites.namespace start -->
```bash
case "$LAYOUT" in
  distributed|shared)
    NS_UID=$(kubectl --context "$CTX" create namespace "$NAMESPACE" -o jsonpath='{.metadata.uid}') &&
      export NS_UID && (
        set -o pipefail
        openssl rand -hex 32 |
          kubectl --context "$CTX" -n "$NAMESPACE" create secret generic iro-auth --from-file=token=/dev/stdin
      ) ;;
  *) echo "Choose distributed or shared." >&2; false ;;
esac
```
<!-- guide:prerequisites.namespace end -->

## Deploy

Install the standalone router. Its endpoint picker checks each rank's health before choosing where to send a request.

<!-- guide:deploy.standalone start -->
```bash
(
  set -euo pipefail
  : "${NS_UID:?Create the test namespace first}"
  VALUES=()
  if [[ "$LAYOUT" == shared ]]; then VALUES=(-f "$GUIDE_DIR/quickstart/ports.yaml"); fi
  helm install "$GUIDE_NAME" "$ROUTER_STANDALONE_CHART" \
    --kube-context "$CTX" --namespace "$NAMESPACE" --version "$ROUTER_CHART_VERSION" \
    -f "$REPO_ROOT/guides/recipes/router/base.values.yaml" \
    -f "$GUIDE_DIR/router/$GUIDE_NAME.values.yaml" ${VALUES[@]+"${VALUES[@]}"} --wait --timeout 5m
)
```
<!-- guide:deploy.standalone end -->

Start IRO and the four workers. The first run can take several minutes while the Pods download the model.

<!-- guide:deploy.modelserver start -->
```bash
(
  set -euo pipefail
  : "${NS_UID:?Create the test namespace first}"
  OVERLAY="$GUIDE_DIR/modelserver/$ACCELERATOR_TYPE/$MODEL_SERVER/$INFRA_PROVIDER"
  if [[ "$LAYOUT" == shared ]]; then OVERLAY="$GUIDE_DIR/quickstart"; fi
  bash "$GUIDE_DIR/render.sh" "$OVERLAY" | kubectl --context "$CTX" -n "$NAMESPACE" apply -f -
  kubectl --context "$CTX" -n "$NAMESPACE" rollout status deployment/iro --timeout=5m
  python3 "$GUIDE_DIR/verify.py" --bootstrap
  kubectl --context "$CTX" -n "$NAMESPACE" get pods -l "llm-d.ai/guide=$GUIDE_NAME" -o wide
)
```
<!-- guide:deploy.modelserver end -->

## Verify

### Check routing before the fault

<!-- guide:verify.endpoint.standalone start -->
```bash
kubectl --context "$CTX" -n "$NAMESPACE" get service "$GUIDE_NAME-epp"
```
<!-- guide:verify.endpoint.standalone end -->

The [verification script](verify.py) sends 32 requests through the router and counts successful
replies by rank. Check that every rank, from `dp0` to `dp3`, handled at least one request.

<!-- guide:verify.tests.request start -->
```bash
python3 "$GUIDE_DIR/verify.py"
```
<!-- guide:verify.tests.request end -->

### What if the worker comes back?

Pause one worker during a streamed reply, then let it continue. The script does both for you.
IRO pauses the other workers so the group can retry together. A timeout alone doesn't tell
IRO that a worker has died.

<!-- guide:verify.tests.transient start -->
<!-- llm-d-cicd:skip start -->
```bash
python3 "$GUIDE_DIR/verify.py" --stall
```
<!-- llm-d-cicd:skip end -->
<!-- guide:verify.tests.transient end -->

Look for successful replies from all four ranks again. The script checks that the same workers
are still running and that IRO kept everyone in the group. A retry restores the group.
If your original request failed, your client still needs to send it again.

### What if the worker dies?

After the first test passes, stop the worker on `dp3` during another streamed reply.
The node stays up. This time, watch for traffic to resume before the replacement is ready.

<!-- guide:verify.tests.mechanism start -->
<!-- llm-d-cicd:skip start -->
```bash
python3 "$GUIDE_DIR/verify.py" --fail-dp3
```
<!-- llm-d-cicd:skip end -->
<!-- guide:verify.tests.mechanism end -->

Once IRO confirms the worker has died, it removes that rank from the paused group.
The remaining workers share the work and IRO checks that each one can answer a request.

- **At reduced capacity**, look for replies from `dp0`, `dp1` and `dp2`, with zero from `dp3`.
  If the replacement joins too quickly to sample traffic, the script reports that it missed
  this window. The recovery record still shows when inference checks passed.
- **At full capacity**, all four ranks should handle requests again. The script checks
  that only the worker on `dp3` changed. A full restart would also bring traffic back,
  so successful replies alone can't prove the group recovered in place.

### How long did the group serve at reduced capacity?

Read IRO's record of the latest incident. To inspect the temporary stall, run this command
after the first test, before you stop the worker.

<!-- guide:verify.tests.journal start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl --context "$CTX" -n "$NAMESPACE" get configmap iro-qwen-ft-state -o json |
  jq '.data["state.json"] | fromjson | .last_incident |
    {outcome, serving_restored, capacity_restored, target_members,
     steps: [.reconfigs[] | {remove: .reconfig.Remove, add: .reconfig.Add, result: .progress.State}]}'
kubectl --context "$CTX" -n "$NAMESPACE" logs deployment/iro |
  grep -E 'reconfig started|incident closed|group reset requested'
```
<!-- llm-d-cicd:skip end -->
<!-- guide:verify.tests.journal end -->

For the worker failure, look for `Recovered` and two successful steps. One removes the failed
rank and the other adds its replacement. The time between `serving_restored` and
`capacity_restored` tells you how long the group ran with fewer workers.
For the temporary stall, expect one retry with no change in membership.

## Cleanup

This removes the router and deletes the namespace if its UID still matches the one you created.

<!-- guide:cleanup.resources start -->
```bash
if [[ $(kubectl --context "$CTX" get namespace "$NAMESPACE" -o jsonpath='{.metadata.uid}') == "${NS_UID:?}" ]]; then
  helm uninstall "$GUIDE_NAME" --kube-context "$CTX" -n "$NAMESPACE" --ignore-not-found &&
    kubectl --context "$CTX" delete namespace "$NAMESPACE"
else
  echo "Namespace changed. Skipping cleanup." >&2
  false
fi
```
<!-- guide:cleanup.resources end -->

## Troubleshooting

| What you see | What to check |
| --- | --- |
| A Pod stays Pending | Check GPU availability, the network attachment and RDMA resources in the Pod events. |
| No requests get through | Check the active ports and health metric. The router rejects requests when it has no eligible rank. |
| The incident ends with `Shrunk` | Service resumed on fewer ranks. Check why the replacement missed the capacity deadline. |
| The incident ends with `Reset` | IRO requested a full group restart. Check the last failed step and IRO logs. |

### Check which workers can receive traffic

<!-- guide:verify.tests.ports start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl --context "$CTX" -n "$NAMESPACE" get pods -l "llm-d.ai/guide=$GUIDE_NAME" -o json |
  jq -r '.items[] | [.metadata.name, .metadata.uid, .metadata.annotations["llm-d.ai/active-ports"]] | @tsv'
kubectl --context "$CTX" -n "$NAMESPACE" exec iro-qwen-0 -c vllm -- \
  curl -fsS http://127.0.0.1:8000/metrics | grep '^vllm:engine_healthy'
```
<!-- llm-d-cicd:skip end -->
<!-- guide:verify.tests.ports end -->

In the four-Pod example, IRO lists port `8000` in `llm-d.ai/active-ports` for each admitted rank.
The second command checks `vllm:engine_healthy` on `dp0`. A healthy rank reports `1`.
A paused rank can keep its port while reporting `0`. The router filters it out once it sees the update.

### Inspect a restart

Check the events and logs for a diagnosis timeout, a failed change to the group or a failed
inference check. These can lead IRO to restart the group.

<!-- guide:verify.tests.logs start -->
<!-- llm-d-cicd:skip start -->
```bash
kubectl --context "$CTX" -n "$NAMESPACE" get events --sort-by=.metadata.creationTimestamp
kubectl --context "$CTX" -n "$NAMESPACE" logs -l "llm-d.ai/guide=$GUIDE_NAME" -c vllm --prefix --tail=20
kubectl --context "$CTX" -n "$NAMESPACE" logs deployment/iro --tail=30
kubectl --context "$CTX" -n "$NAMESPACE" logs "deployment/$GUIDE_NAME-epp" -c envoy-proxy --tail=10
```
<!-- llm-d-cicd:skip end -->
<!-- guide:verify.tests.logs end -->
