# Autoscaling Workloads with KEDA and EPP Metrics

This guide configures [KEDA](https://keda.sh/) to scale an llm-d model server
Deployment from demand signals emitted by the Endpoint Picker (EPP). KEDA is the
recommended and user-facing autoscaling path described here.

This guide scales on EPP demand signals - in-flight load, queue depth, or pool
saturation - not CPU or GPU utilization, which an inference accelerator pins high at
both low and high concurrency. The default path scales on in-flight load and needs
no Flow Control.

For how KEDA+EPP scaling works and why demand signals beat utilization, see
[KEDA with EPP Metrics](../../../docs/architecture/autoscaling/keda-epp.md#the-llm-autoscaling-problem).

## Prerequisites

1. Complete the [optimized-baseline guide](../../optimized-baseline/README.md),
   including
   [enabling monitoring](../../optimized-baseline/README.md#1-deploy-the-llm-d-router).
   Confirm that Prometheus is scraping the EPP metrics endpoint before
   configuring autoscaling.

### Set Environment Variables

Set the guide environment variables. `SIGNAL` selects the scaling signal
(`inflight`, `queue`, or `saturation`) and `ENV` selects the platform (`existing`
or `ocp`); together they name the overlay you apply.

The deployment-specific variables are rendered into the overlay with `envsubst`
at apply time, so install `envsubst` (shipped with GNU gettext; `brew install
gettext` on macOS, where it is not present by default). The defaults below match
the stock optimized-baseline deployment, so if you followed that guide unchanged
you can leave them as-is.
When adapting the guide to your own deployment you typically change only two of
them, `NAMESPACE` and `MODEL`; the other three follow from the Helm release
name (and accelerator) you chose at install time:

- `NAMESPACE` - the namespace you deployed into.
- `MODEL` - the model you serve; must match the `model_name` label on the EPP
  metrics.
- `EPP_SERVICE` - the EPP service name, `<release>-epp`.
- `INFERENCE_POOL` - the InferencePool name, which equals `<release>`.
- `TARGET_DEPLOYMENT` - the decode Deployment the ScaledObject targets,
  `<release>-<accelerator>-vllm-decode` (for the stock release,
  `optimized-baseline-nvidia-gpu-vllm-decode`).

<!-- guide:env.static start -->
```bash
export BRANCH=main
export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))
export NAMESPACE=llm-d-optimized-baseline
export MONITORING_NAMESPACE=llm-d-monitoring
export KEDA_NAMESPACE=keda # options: keda, openshift-keda
export MODEL=Qwen/Qwen3-32B
export TARGET_DEPLOYMENT=optimized-baseline-nvidia-gpu-vllm-decode
export SCALEDOBJECT_NAME=optimized-baseline-keda-epp
export HPA_NAME=keda-hpa-optimized-baseline
export EPP_SERVICE=optimized-baseline-epp
export INFERENCE_POOL=optimized-baseline
export SIGNAL=inflight # options: inflight, queue, saturation, queue-policy
export ENV=existing # options: existing, ocp
export OVERLAY_ROOT=${REPO_ROOT}/guides/workload-autoscaling/keda-epp/optimized-baseline
```
<!-- guide:env.static end -->

Source the common guide environment variables:

<!-- guide:env.source start -->
```bash
source ${REPO_ROOT}/guides/env.sh
```
<!-- guide:env.source end -->

### Configure Prerequisites

1. Configure observability by following the shared
   [observability setup guide](../../../docs/operations/observability/setup.md).
   Record the Prometheus endpoint and its TLS and authentication requirements;
   you will use them when reviewing the example `ScaledObject`.

2. Install KEDA, or the platform-provided KEDA operator, as described in
   [Kubernetes Metrics Adapter](../README.md#kubernetes-metrics-adapter).

3. **Only for the `queue` and `saturation` signals** (which require EPP Flow
   Control): upgrade the optimized-baseline router with the KEDA+EPP overlay, which
   enables Flow Control. Reapply the monitoring feature values used during
   optimized-baseline installation so that the EPP metrics port and its
   `ServiceMonitor` remain enabled. **The default `inflight` signal needs no router
   change** - it scales on a metric the stock EPP already emits, so skip this step
   and apply the ScaledObject directly:

<!-- guide:prerequisites.router start -->
```bash
# only when SIGNAL=queue or saturation:
helm upgrade optimized-baseline \
  ${ROUTER_STANDALONE_CHART} \
  -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
  -f ${REPO_ROOT}/guides/optimized-baseline/router/optimized-baseline.values.yaml \
  -f ${REPO_ROOT}/guides/recipes/router/features/monitoring.values.yaml \
  -f ${OVERLAY_ROOT}/router.values.yaml \
  -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}

# only when SIGNAL=queue-policy:
helm upgrade optimized-baseline \
  ${ROUTER_STANDALONE_CHART} \
  -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
  -f ${REPO_ROOT}/guides/optimized-baseline/router/optimized-baseline.values.yaml \
  -f ${REPO_ROOT}/guides/recipes/router/features/monitoring.values.yaml \
  -f ${OVERLAY_ROOT}/router.values.yaml \
  -f ${OVERLAY_ROOT}/flow-control-policy.values.yaml \
  -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
```
<!-- guide:prerequisites.router end -->

   Confirm the EPP `ServiceMonitor` exists (and, for `queue`/`saturation`, that Flow
   Control is enabled):

<!-- guide:prerequisites.confirm start -->
```bash
# only when SIGNAL=inflight:
kubectl get servicemonitor -n ${NAMESPACE}

# only when SIGNAL=queue or saturation:
kubectl logs deployment/optimized-baseline-epp -c epp -n ${NAMESPACE} | grep "Initializing Flow Control layer"
kubectl get servicemonitor -n ${NAMESPACE}

# only when SIGNAL=queue-policy:
kubectl logs deployment/optimized-baseline-epp -c epp -n ${NAMESPACE} | grep "Initializing Flow Control layer"
kubectl get servicemonitor -n ${NAMESPACE}
kubectl get inferenceobjectives.llm-d.ai -n ${NAMESPACE}
```
<!-- guide:prerequisites.confirm end -->

## Validate EPP Metrics in Prometheus

First confirm that EPP exposes the metrics directly.

In terminal 1, keep the port-forward running:

```bash
kubectl port-forward -n ${NAMESPACE} \
  service/optimized-baseline-epp 9091:9090
```

In terminal 2, query the endpoint:

```bash
curl -s http://localhost:9091/metrics | \
  grep -E 'llm_d_epp_inflight_requests|llm_d_epp_flow_control_queue_size|llm_d_epp_flow_control_pool_saturation|llm_d_epp_request_running'
```

Then stop the EPP port-forward. Open the query interface for the Prometheus
installation configured in the observability setup and run the query for your
chosen signal:

```promql
sum(llm_d_epp_inflight_requests{namespace="llm-d-optimized-baseline",producer_name="inflight-load-producer"})
```

```promql
sum(llm_d_epp_flow_control_queue_size{namespace="llm-d-optimized-baseline",service="optimized-baseline-epp",model_name="Qwen/Qwen3-32B"})
```

```promql
max(llm_d_epp_flow_control_pool_saturation{inference_pool="optimized-baseline",namespace="llm-d-optimized-baseline"})
```

```promql
sum(llm_d_epp_request_running{namespace="llm-d-optimized-baseline",service="optimized-baseline-epp",model_name="Qwen/Qwen3-32B"})
```

Each query must return a scalar or a single-element vector. Inspect the raw
series in Prometheus before continuing and update the selectors for your
deployment. The `inflight` metric keys on `producer_name` (no `service` or
`model_name` label), so its query sums across the namespace - the guide assumes one
inference pool per namespace; in a multi-pool namespace, narrow the selector. The
running-request metric does not expose `inference_pool`, and the pool-saturation
metric keys on `inference_pool` (the InferencePool name, i.e. the EPP's
`--pool-name`), not `service`. Scrape-time labels vary between monitoring
installations; do not copy selectors without checking the live series.

The metrics may remain at zero until requests are sent. If a series is absent,
check the Prometheus target first rather than treating absence as zero.

## Configure Prometheus Access

KEDA reads authentication Secrets from the `ScaledObject` namespace. On generic
Kubernetes the checked-in `ScaledObject` reaches the bundled kube-prometheus-stack
over plain in-cluster HTTP with no client authentication, so there is no Secret to
create. If your Prometheus endpoint requires a bearer token, mTLS, basic
authentication, or cloud workload identity, update each trigger's `serverAddress`
and add a `TriggerAuthentication` using the
[KEDA Prometheus authentication documentation](https://keda.sh/docs/2.20/scalers/prometheus/#authentication-parameters).

> [!IMPORTANT]
> KEDA's prometheus scaler drops a `TriggerAuthentication` CA unless the trigger also
> sets `authModes`; a CA-only trigger fails serving-cert verification with `x509:
> certificate signed by unknown authority`. The generic-k8s path uses plain
> in-cluster HTTP for this reason; the OpenShift path sets `authModes: bearer`.

### Platform notes

The Prometheus endpoint, KEDA operator namespace, and authentication method depend
on the platform. Update `KEDA_NAMESPACE`, each trigger's `serverAddress`, and any
`TriggerAuthentication` before applying the example.

#### Bundled llm-d observability stack

The checked-in `ScaledObject` targets the bundled Prometheus installation
documented in the
[observability setup guide](../../../docs/operations/observability/setup.md),
reached over plain in-cluster HTTP at its service address - nothing to configure
and no Secret to create.

To open its Prometheus query UI, keep this command running in a terminal and open
`http://localhost:9090`:

```bash
kubectl port-forward -n ${MONITORING_NAMESPACE} \
  service/llmd-kube-prometheus-stack-prometheus 9090:9090
```

#### OpenShift

OpenShift environments use the Custom Metrics Autoscaler Operator (KEDA) and
cluster monitoring through Thanos Querier. The OpenShift leaf overlays
([`overlays/ocp/inflight`](optimized-baseline/overlays/ocp/inflight/),
[`overlays/ocp/queue`](optimized-baseline/overlays/ocp/queue/), and
[`overlays/ocp/saturation`](optimized-baseline/overlays/ocp/saturation/)) configure
this for you - apply the one for your signal instead of the `overlays/k8s/*` leaves:

- Points each trigger at `thanos-querier.openshift-monitoring.svc.cluster.local:9091`
  and enables `authModes: bearer`. Without it Thanos rejects the query (401 when
  unauthenticated, 403 when the ServiceAccount lacks `cluster-monitoring-view`), the
  trigger errors, and the ScaledObject goes `Ready=False` with `KEDAScalerFailed`
  events. No `fallback` is configured, so autoscaling fails visibly rather than
  looking healthy while doing nothing.
- Provisions a dedicated `keda-epp-metrics-reader` ServiceAccount granted the
  `cluster-monitoring-view` ClusterRole, and adds a `keda-prometheus-auth`
  `TriggerAuthentication` pointing at that SA's token Secret. On OpenShift the
  service-ca operator injects `service-ca.crt` (the CA that signs Thanos's serving
  certificate) into the token Secret automatically, so **no CA copy is required**.

The overlays carry `${...}` placeholders for the namespace, model, target
deployment, EPP service, and inference pool, so you set those as environment
variables and the apply step renders them with `envsubst` - no manual YAML edits.
The OCP leaf also renders the metrics-reader ClusterRoleBinding subject namespace
from `${NAMESPACE}`, so the binding follows your deployment namespace. Because the
ClusterRoleBinding is cluster-scoped, the OCP leaf also renders its name as
`keda-epp-metrics-reader-monitoring-view-${NAMESPACE}`, so deploying to multiple
namespaces on a shared cluster does not make the bindings collide - no manual
rename is needed.

## Choose Your Path

Pick one signal, set the matching environment variables, and apply the leaf overlay
below. Do not apply two `ScaledObject`s to one Deployment.

| `SIGNAL` | Leaf overlay | Use when |
| --- | --- | --- |
| `inflight` (default, recommended) | `overlays/{k8s,ocp}/inflight` | Simplest path; no Flow Control; nightly-covered; scales on EPP in-flight requests, emitted by the stock optimized-baseline EPP. |
| `queue` | `overlays/{k8s,ocp}/queue` | Requires Flow Control; mature; portable startup smoothing. |
| `saturation` (experimental) | `overlays/{k8s,ocp}/saturation` | Requires Flow Control; scale before requests queue; validate thresholds first. |
| `queue-policy` (experimental) | `overlays/{k8s,ocp}/queue-policy` | Queue depth shaped by a full flow-control policy (priority bands, per-band holdback ceilings, fairness, request TTL); per-band traffic; no nightly coverage yet; see the [queue-policy section](#queue-depth-autoscaling-with-a-flow-control-policy-queue-policy) below. |

Signal background and the saturation-detector choice: [Scaling Signals](../../../docs/architecture/autoscaling/keda-epp.md#scaling-signals), [Saturation Detector](../../../docs/architecture/autoscaling/keda-epp.md#saturation-detector), and [Flow Control On vs. Off](../../../docs/architecture/autoscaling/keda-epp.md#flow-control-on-vs-off). The `queue`, `saturation`, and `queue-policy` signals require EPP Flow Control; `inflight` does not. The `inflight` and `queue` signals have nightly end-to-end coverage; `saturation` and
`queue-policy` do not, so validate them against your own load before production use.

> [!NOTE]
> This guide is validated with vLLM model servers. The EPP demand signals are
> engine-agnostic, but the default thresholds are tuned for vLLM; validate them
> before relying on the guide with another engine.

## Configuration

The checked-in `ScaledObject` provides the following default configuration for
this guide:

| Parameter | Value |
| --- | --- |
| Target Deployment | `optimized-baseline-nvidia-gpu-vllm-decode` |
| Minimum replicas | 1 |
| Maximum replicas | 8 (inflight / queue) / 10 (saturation) |
| In-flight-request threshold | 16 (inflight) |
| Queue-size threshold | 1 (queue, queue-policy) |
| Pool-saturation threshold | 0.7 (saturation) |
| Running-request threshold | 16 (queue; deliberately absent in queue-policy — the policy-held queue is the signal) |
| Polling interval | 15s |
| Cooldown period | 300s |
| Scale-up stabilization window | 300s |
| Scale-down stabilization window | 300s |

For tuning guidance on each value, see [KEDA with EPP Metrics](../../../docs/architecture/autoscaling/keda-epp.md).

For how request-count thresholds use per-replica `AverageValue` targets while the
pool-saturation ratio uses a direct `Value` target, and how to validate them, see
[Dual-Metric Strategy](../../../docs/architecture/autoscaling/keda-epp.md#dual-metric-strategy).

For how flow-control on/off changes which trigger sees demand, see [Flow Control On vs. Off](../../../docs/architecture/autoscaling/keda-epp.md#flow-control-on-vs-off).

## Overshoot While Pods Start

New replicas take minutes to load a model, so scale-up can overshoot: the HPA keeps
seeing demand that in-flight capacity will soon absorb. The overlays smooth this with
HPA stabilization windows (300s scale-up and scale-down). For how this works, see
[Overshoot and Startup-Time Mitigation](../../../docs/architecture/autoscaling/keda-epp.md#overshoot-and-startup-time-mitigation).

## Apply the KEDA ScaledObject

Review the ScaledObject for your platform and signal before applying. Each overlay
carries a full
[`scaledobject.yaml`](optimized-baseline/overlays/k8s/queue/scaledobject.yaml) (the
link points at the generic-Kubernetes queue overlay). The namespace, target
deployment, ScaledObject and HPA names, and PromQL label selectors come from the
environment variables in the export block above. The apply commands use
`envsubst` to render those values. Review these fields directly in the YAML.

- Prometheus `serverAddress` (the bundled kube-prometheus-stack on generic
  Kubernetes; the OCP overlays point it at Thanos Querier)
- The trigger thresholds (`AverageValue` for request counts; `Value` for the
  normalized pool-saturation ratio)

This walkthrough intentionally begins with one target replica so that a 1-to-N
scale-up is observable. Scale the target Deployment down before creating the
`ScaledObject`, then wait for it to become available:

<!-- guide:deploy.prepare start -->
```bash
kubectl scale deployment ${TARGET_DEPLOYMENT} -n ${NAMESPACE} --replicas=1
kubectl rollout status deployment/${TARGET_DEPLOYMENT} -n ${NAMESPACE} --timeout=15m
```
<!-- guide:deploy.prepare end -->

Apply the leaf overlay for your `SIGNAL` and `ENV`. Each apply builds the leaf,
renders its `${...}` placeholders with `envsubst`, and pipes the result to
`kubectl apply`.

### Platform specifics

The apply command differs by platform: the overlay path (`overlays/k8s/*` vs
`overlays/ocp/*`) and the Prometheus auth are not the same on a generic cluster
and on OpenShift. Pick the block for your `ENV`.

#### Generic Kubernetes

On a generic Kubernetes cluster with the bundled kube-prometheus-stack (plain
in-cluster HTTP, no auth secret), use the `overlays/k8s/*` leaf.

In-flight-load signal (default, recommended; no Flow Control):

<!-- guide:deploy.apply_k8s_inflight start -->
```bash
# only when SIGNAL=inflight and ENV=existing:
: "${SCALEDOBJECT_NAME:?}" "${HPA_NAME:?}" && \
  kubectl kustomize ${OVERLAY_ROOT}/overlays/k8s/inflight | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl apply -f -
```
<!-- guide:deploy.apply_k8s_inflight end -->

Queue signal (requires Flow Control):

<!-- guide:deploy.apply_k8s_queue start -->
```bash
# only when SIGNAL=queue and ENV=existing:
: "${NAMESPACE:?}" "${MODEL:?}" "${TARGET_DEPLOYMENT:?}" "${EPP_SERVICE:?}" "${INFERENCE_POOL:?}" "${SCALEDOBJECT_NAME:?}" "${HPA_NAME:?}" && \
  kubectl kustomize ${OVERLAY_ROOT}/overlays/k8s/queue | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl apply -f -
```
<!-- guide:deploy.apply_k8s_queue end -->

Saturation signal (experimental):

<!-- guide:deploy.apply_k8s_saturation start -->
```bash
# only when SIGNAL=saturation and ENV=existing:
: "${NAMESPACE:?}" "${MODEL:?}" "${TARGET_DEPLOYMENT:?}" "${EPP_SERVICE:?}" "${INFERENCE_POOL:?}" "${SCALEDOBJECT_NAME:?}" "${HPA_NAME:?}" && \
  kubectl kustomize ${OVERLAY_ROOT}/overlays/k8s/saturation | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl apply -f -
```
<!-- guide:deploy.apply_k8s_saturation end -->

#### OpenShift

On OpenShift, use the `overlays/ocp/<signal>` leaf instead (see the [OpenShift](#openshift)
note - it points the trigger at Thanos Querier and bearer-authenticates via a
dedicated ServiceAccount; no CA copy is needed).

In-flight-load signal (default, recommended; no Flow Control):

<!-- guide:deploy.apply_ocp_inflight start -->
```bash
# only when SIGNAL=inflight and ENV=ocp:
: "${SCALEDOBJECT_NAME:?}" "${HPA_NAME:?}" && \
  kubectl kustomize ${OVERLAY_ROOT}/overlays/ocp/inflight | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl apply -f -
```
<!-- guide:deploy.apply_ocp_inflight end -->

Queue signal (requires Flow Control):

<!-- guide:deploy.apply_ocp_queue start -->
```bash
# only when SIGNAL=queue and ENV=ocp:
: "${NAMESPACE:?}" "${MODEL:?}" "${TARGET_DEPLOYMENT:?}" "${EPP_SERVICE:?}" "${INFERENCE_POOL:?}" "${SCALEDOBJECT_NAME:?}" "${HPA_NAME:?}" && \
  kubectl kustomize ${OVERLAY_ROOT}/overlays/ocp/queue | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl apply -f -
```
<!-- guide:deploy.apply_ocp_queue end -->

Saturation signal (experimental):

<!-- guide:deploy.apply_ocp_saturation start -->
```bash
# only when SIGNAL=saturation and ENV=ocp:
: "${NAMESPACE:?}" "${MODEL:?}" "${TARGET_DEPLOYMENT:?}" "${EPP_SERVICE:?}" "${INFERENCE_POOL:?}" "${SCALEDOBJECT_NAME:?}" "${HPA_NAME:?}" && \
  kubectl kustomize ${OVERLAY_ROOT}/overlays/ocp/saturation | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl apply -f -
```
<!-- guide:deploy.apply_ocp_saturation end -->

## Queue-Depth Autoscaling with a Flow-Control Policy (queue-policy)

> [!NOTE]
> `queue-policy` is **experimental**: it has no nightly end-to-end coverage
> yet. It was verified on a GPU cluster end to end (see the benchmark
> scenario's evidence thread), but validate it against your own load before
> production use. It moves to stable once nightly coverage exists.

The `queue-policy` overlay pairs the queue signal with a full EPP flow-control
policy, so the queue depth the scaler reads is *policy-shaped*: the policy
decides which requests enter the queue, so the policy sets the meaning of the
queue depth as a scaling signal.

**What changes vs the plain `queue` overlay** — the router runs
[`optimized-baseline/flow-control-policy.values.yaml`](optimized-baseline/flow-control-policy.values.yaml)
on top of `router.values.yaml`:

- three priority bands (100 / 0 / -10) with per-band admission limits
  (`maxRequests` 500/200/50), per-band round-robin fairness and FCFS ordering;
- a `priority-holdback-policy` (`flowControl.usageLimitPolicyPluginRef`) with
  explicit ceilings `{100: 0.95, 0: 0.70, -10: 0.30}`: as pool utilization
  rises, each band's admission ceiling drops to its fraction, so
  lower-priority traffic *waits in the queue* rather than being rejected or
  degrading the premium tier — and that held backlog is exactly what the
  queue trigger scales on;
- `defaultRequestTTL: 180s` (3 minutes), the queue-wait budget — set it above
  the time a new pod needs to start (selection rule below);
- the ScaledObject keeps a single `epp-queue-size` trigger, filtered to the
  paying classes (`priority!="-10"`): premium (100) and standard (0) demand
  buys capacity; the sheddable band (-10 — negative priorities are sheddable
  by design) waits for capacity the paying classes already paid for. Without
  the filter, any class — including free traffic — can grow the summed queue
  and spend GPUs. The plain `queue` overlay also races a running-requests
  trigger; here the policy-held backlog is the capacity signal. Pool
  saturation is a documented alternative
  (`overlays/{k8s,ocp}/saturation`), not shipped in this sample.

**Prerequisites** (in addition to the `queue` path's):

```bash
# InferenceObjective CRD (once per cluster):
kubectl apply -f https://github.com/llm-d/llm-d-router/releases/latest/download/manifests.yaml
```

<!-- guide:prerequisites.router start -->
```bash
# only when SIGNAL=queue or saturation:
helm upgrade optimized-baseline \
  ${ROUTER_STANDALONE_CHART} \
  -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
  -f ${REPO_ROOT}/guides/optimized-baseline/router/optimized-baseline.values.yaml \
  -f ${REPO_ROOT}/guides/recipes/router/features/monitoring.values.yaml \
  -f ${OVERLAY_ROOT}/router.values.yaml \
  -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}

# only when SIGNAL=queue-policy:
helm upgrade optimized-baseline \
  ${ROUTER_STANDALONE_CHART} \
  -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
  -f ${REPO_ROOT}/guides/optimized-baseline/router/optimized-baseline.values.yaml \
  -f ${REPO_ROOT}/guides/recipes/router/features/monitoring.values.yaml \
  -f ${OVERLAY_ROOT}/router.values.yaml \
  -f ${OVERLAY_ROOT}/flow-control-policy.values.yaml \
  -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
```
<!-- guide:prerequisites.router end -->

One targetable class per band, so the `x-llm-d-inference-objective` header
resolves to a band:

<!-- guide:prerequisites.objectives start -->
```bash
# only when SIGNAL=queue-policy:
envsubst '${INFERENCE_POOL}' < ${OVERLAY_ROOT}/objectives.yaml | kubectl apply -n ${NAMESPACE} -f -
```
<!-- guide:prerequisites.objectives end -->

**Apply** (generic Kubernetes shown; OpenShift uses
`overlays/ocp/queue-policy`, same variables):

<!-- guide:deploy.apply_k8s_queue_policy start -->
```bash
# only when SIGNAL=queue-policy and ENV=existing:
: "${NAMESPACE:?}" "${MODEL:?}" "${TARGET_DEPLOYMENT:?}" "${EPP_SERVICE:?}" "${INFERENCE_POOL:?}" "${SCALEDOBJECT_NAME:?}" "${HPA_NAME:?}" && \
  kubectl kustomize ${OVERLAY_ROOT}/overlays/k8s/queue-policy | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl apply -f -
```
<!-- guide:deploy.apply_k8s_queue_policy end -->

<!-- guide:deploy.apply_ocp_queue_policy start -->
```bash
# only when SIGNAL=queue-policy and ENV=ocp:
: "${NAMESPACE:?}" "${MODEL:?}" "${TARGET_DEPLOYMENT:?}" "${EPP_SERVICE:?}" "${INFERENCE_POOL:?}" "${SCALEDOBJECT_NAME:?}" "${HPA_NAME:?}" && \
  kubectl kustomize ${OVERLAY_ROOT}/overlays/ocp/queue-policy | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl apply -f -
```
<!-- guide:deploy.apply_ocp_queue_policy end -->

**Driving per-band traffic** — `llm-d-benchmark`'s `--per-band-traffic` launches
one load instance per band, each sending the `x-llm-d-inference-objective`
header of its class (premium/standard/best-effort), so one run exercises all
three bands concurrently and reports one result set per class:

```bash
llmdbenchmark --spec guides/keda-epp-queue-policy standup -p <namespace>
llmdbenchmark --spec guides/keda-epp-queue-policy run -p <namespace> \
  --harness inference-perf --workload sanity_random.yaml --per-band-traffic
```

See [llm-d-benchmark: Per-Band
Traffic](https://github.com/llm-d/llm-d-benchmark/blob/main/docs/run.md#per-band-traffic-flow-control)
and the scenario file,
[`config/scenarios/guides/keda-epp-queue-policy.yaml`](https://github.com/llm-d/llm-d-benchmark/blob/main/config/scenarios/guides/keda-epp-queue-policy.yaml).

> [!WARNING]
> **Trust boundary**: the `x-llm-d-inference-objective` header lets a client
> self-assert its traffic class. In production, a trusted gateway must assert
> it (and strip any client-supplied `x-llm-d-*` headers) — see the warning in
> the [flow-control guide](../../flow-control/README.md#use-cases).

**Selection rules** (all sample values come from public upstream material —
the flow-control guide, the priority-holdback plugin README, and this guide's
documented thresholds):

- **TTL**: set the waiting time above the time a new pod needs to start. A pod
  does not serve the moment the scaler decides: the scaler polls (15s), the
  scale-up policy releases one pod per 180s, and the pod then loads its model.
  Add these together for your fleet and keep the TTL above that span — a
  request that outlives its TTL is rejected while the help it waited for is
  still on the way. The sample is 180s (3 minutes); a pod that loads a large
  model needs longer, so measure your own span and raise the value. Keep the
  TTL under the client/gateway deadline.
- **Ceilings**: each maps a priority to the fraction of a saturated pool that
  the priority may still admit into. Ceilings must be in [0, 1] and
  monotonically non-increasing from highest to lowest priority. The sample
  adapts the priority-holdback README's explicit-domain example to this
  guide's bands.
- **Queue threshold**: the per-replica queued-request budget. The shipped 1
  (the guide default) treats any queued request as capacity demand — with
  holdback, held backlog is exactly the signal that more capacity would lift
  the ceilings and drain the queue. Raise it if normal-burst queuing should
  not buy GPUs; the 300s scale-up stabilization window damps overshoot.
- **Class filter**: the trigger reads the paying classes only
  (`priority!="-10"`). Three traps come with it. A band's `maxRequests`
  admission cap bounds the queue depth that band can ever show — keep the
  threshold below the cap of any band the trigger reads. When requests are
  shed or time out at the rate they arrive, the queue plateaus below the
  threshold while the class still misses its SLO — the per-band 429 and
  timeout counts are the direct signal. And the blast radius: with the
  filter on, best-effort-only load never scales the fleet. A stricter
  variant names one class (`priority="100"`); then only premium demand buys
  capacity.

## Verify KEDA Metric Evaluation

Check the `ScaledObject` status and events:

<!-- guide:verify.tests.scaledobject start -->
```bash
kubectl get scaledobject ${SCALEDOBJECT_NAME} -n ${NAMESPACE}
kubectl wait --for=condition=Ready scaledobject/${SCALEDOBJECT_NAME} -n ${NAMESPACE} --timeout=120s
```
<!-- guide:verify.tests.scaledobject end -->

`Ready=True` confirms that the scaler configuration is valid. Because this
example has `minReplicaCount: 1`, the `Active` condition is not the best signal
for 1-to-N scaling. Inspect the generated HPA's current metrics and the target
Deployment's replica count instead. `Active` becomes relevant to zero-to-one
activation in the optional scale-to-zero configuration below.

KEDA creates the HPA named in `horizontalPodAutoscalerConfig`:

<!-- guide:verify.tests.hpa start -->
```bash
kubectl get hpa ${HPA_NAME} -n ${NAMESPACE}
kubectl get hpa ${HPA_NAME} -n ${NAMESPACE} -o jsonpath='{.status.currentMetrics}' | jq
```
<!-- guide:verify.tests.hpa end -->

A non-empty `currentMetrics` list shows that the generated HPA is receiving
the metrics exposed by KEDA. It can take several polling intervals for the
first values to appear.

## Generate Bounded Load

> [!NOTE]
> These load commands target the EPP service directly (`${EPP_SERVICE}:80`). That
> path is valid only in standalone/`epponly` router mode, where the EPP pod carries
> the envoy-proxy sidecar (the topology the nightly exercises). In gateway mode
> (agentgateway/istio/gke), send inference through `llm-d-inference-gateway` instead;
> the EPP service `:80` returns 404.

Run a temporary curl pod in the workload namespace:

```bash
kubectl run curl-load --rm -it \
  --image=curlimages/curl \
  --restart=Never \
  --namespace=${NAMESPACE} \
  --env=MODEL=${MODEL} \
  --env=EPP_SERVICE=${EPP_SERVICE} -- sh
```

From inside the pod, send a bounded set of concurrent requests:

```bash
cat > /tmp/request.json <<EOF
{
  "model": "${MODEL}",
  "prompt": "Write a detailed explanation of how continuous batching works.",
  "max_tokens": 256
}
EOF

seq 1 100 | xargs -P 16 -I{} \
  curl -sS --max-time 180 -o /dev/null -w '%{http_code}\n' \
    -X POST http://${EPP_SERVICE}/v1/completions \
    -H 'Content-Type: application/json' \
    --data-binary @/tmp/request.json
```

Adjust concurrency only if the reference load does not cross the configured
threshold. Keep request counts and timeouts bounded while tuning.

For the default `inflight` signal, the reference load above drives scale-up directly:
in-flight requests rise with concurrency and cross the per-replica target (16). The
`queue` and `saturation` signals (Flow Control) behave differently - they stay near
zero until a replica is genuinely saturated. To exercise the queue trigger
specifically - where demand comes from a backlog rather than from concurrency - raise
`-P` (concurrency) and `max_tokens` until `llm_d_epp_flow_control_queue_size` goes
non-zero. The queue only forms once load exceeds a replica's serving capacity, and
the level needed depends on the model, accelerator, tensor-parallel degree, and
`max-model-len`, so climb from a few hundred concurrent requests rather than assuming
a fixed value.

## Verify Scale-Up

While the load is running, watch the ScaledObject, generated HPA, and target
Deployment:

```bash
kubectl get scaledobject,hpa -n ${NAMESPACE} -w
```

```bash
kubectl get deployment optimized-baseline-nvidia-gpu-vllm-decode \
  -n ${NAMESPACE} -w
```

An increased desired replica count confirms that the HPA made a scale-up
decision. A new replica can take substantially longer to become Ready while the
model is loading.

After the additional replica is Ready, repeat a normal inference request and
confirm it succeeds.

## Troubleshooting

### ScaledObject is not Ready

```bash
kubectl describe scaledobject optimized-baseline-keda-epp -n ${NAMESPACE}
kubectl get events -n ${NAMESPACE} --sort-by='.lastTimestamp'
kubectl logs -n ${KEDA_NAMESPACE} \
  -l app.kubernetes.io/name=keda-operator --all-containers
```

Common causes are an unreachable `serverAddress`, missing authentication (on
platforms that require it), a `TriggerAuthentication` CA that KEDA drops because
the trigger sets no `authModes`, or a PromQL query that returns more than one
element.

### Generated HPA shows unknown metrics

Re-run the exact query in Prometheus, verify its labels, and inspect the
generated HPA:

```bash
kubectl describe hpa keda-hpa-optimized-baseline -n ${NAMESPACE}
```

Do not create a second HPA to work around this condition. Fix the ScaledObject
query or Prometheus connectivity instead.

### Metrics are missing

```bash
kubectl get servicemonitor -n ${NAMESPACE} -o yaml
kubectl get endpoints optimized-baseline-epp -n ${NAMESPACE}
kubectl logs deployment/optimized-baseline-epp -n ${NAMESPACE}
```

Confirm the Prometheus target is `UP`, Flow Control is enabled, and the live
metric labels match the selectors in the ScaledObject.

By default, the KEDA Prometheus scaler ignores an empty Prometheus result
(`ignoreNullValues` defaults to `true`). If a scaler remains inactive
unexpectedly, verify that the PromQL query returns a value rather than relying
only on status conditions.

### Desired replicas increase but new replicas are not Ready

If the generated HPA raises the desired replica count but the Deployment's
Ready replica count does not increase, the scaler has already made its
decision. Inspect pod events, scheduling status, image or model download
progress, and model-server logs. Model startup delay is distinct from a
Prometheus or HPA metric failure.

### New replicas are Ready but receive no requests

If new replicas pass readiness but their request counters stay at zero while the
original replicas run a full batch, the `prefix-cache-affinity-filter` is keeping
requests on the replicas that hold the prefix cache. Check the filter's decisions:

```promql
sum by (outcome) (increase(llm_d_epp_prefix_cache_affinity_filter_decisions_total{namespace="${NAMESPACE}"}[5m]))
```

Almost all `sticky` and no `load_override` during the burst confirms it. See
[Prefix-Affinity Routing and Scale-Out](../../../docs/architecture/autoscaling/keda-epp.md#prefix-affinity-routing-and-scale-out)
for the cause and the configuration that lets new replicas take load.

### Deployment does not scale

Check whether another HPA or controller targets the same Deployment. This can
happen when a manually created HPA remains alongside KEDA or another
autoscaling controller manages the workload.

If autoscaling is managed exclusively by KEDA and there is exactly one
`ScaledObject` for the target Deployment, KEDA owns the generated HPA and this
duplicate-HPA scenario should not occur.

Also check that the HPA calculates a desired count above the current replica
count, `maxReplicaCount` is greater than the current count, metrics are
available, and the generated HPA has no scaling-limited conditions.

## Cleanup

<!-- guide:cleanup start -->
```bash
# only when SIGNAL=inflight and ENV=existing:
: "${SCALEDOBJECT_NAME:?}" "${HPA_NAME:?}" && \
  kubectl kustomize ${OVERLAY_ROOT}/overlays/k8s/inflight | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl delete --ignore-not-found=true -f -

# only when SIGNAL=inflight and ENV=ocp:
: "${SCALEDOBJECT_NAME:?}" "${HPA_NAME:?}" && \
  kubectl kustomize ${OVERLAY_ROOT}/overlays/ocp/inflight | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl delete --ignore-not-found=true -f -

# only when SIGNAL=queue and ENV=existing:
kubectl kustomize ${OVERLAY_ROOT}/overlays/k8s/queue | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl delete --ignore-not-found=true -f -

# only when SIGNAL=saturation and ENV=existing:
kubectl kustomize ${OVERLAY_ROOT}/overlays/k8s/saturation | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl delete --ignore-not-found=true -f -

# only when SIGNAL=queue and ENV=ocp:
kubectl kustomize ${OVERLAY_ROOT}/overlays/ocp/queue | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl delete --ignore-not-found=true -f -

# only when SIGNAL=saturation and ENV=ocp:
kubectl kustomize ${OVERLAY_ROOT}/overlays/ocp/saturation | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl delete --ignore-not-found=true -f -

# only when SIGNAL=queue-policy and ENV=existing:
kubectl kustomize ${OVERLAY_ROOT}/overlays/k8s/queue-policy | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl delete --ignore-not-found=true -f -

# only when SIGNAL=queue-policy and ENV=ocp:
kubectl kustomize ${OVERLAY_ROOT}/overlays/ocp/queue-policy | envsubst '$NAMESPACE $MODEL $TARGET_DEPLOYMENT $EPP_SERVICE $INFERENCE_POOL $SCALEDOBJECT_NAME $HPA_NAME' | kubectl delete --ignore-not-found=true -f -

# only when SIGNAL=queue-policy:
kubectl delete inferenceobjective -l llm-d.ai/guide=keda-epp -n ${NAMESPACE} --ignore-not-found=true
```
<!-- guide:cleanup end -->

Deleting the `ScaledObject` also removes the HPA managed by KEDA. It does not
delete the target Deployment and can leave that Deployment at its current
replica count. Scale the Deployment explicitly if a different post-cleanup
count is required.

## Optional: Scale to Zero

KEDA supports scale-to-zero without the Kubernetes `HPAScaleToZero` feature
gate. Set `minReplicaCount: 0` only after validating scale-up from one replica.

Scale-to-zero requires a Flow Control signal (the `queue` or `saturation`
path), not the default `inflight` signal. At zero replicas there are no
endpoints, so `llm_d_epp_inflight_requests` stays absent and cannot reactivate
the Deployment. Flow Control is what makes zero-to-one work: EPP buffers
incoming requests while no model server is Ready, which raises the
`llm_d_epp_flow_control_queue_size` metric, and KEDA activates the Deployment.
If you are on the default `inflight` path and want scale-to-zero, switch to the
`queue` signal.

For how zero-to-one activation, `cooldownPeriod`, and cold-start latency behave, see [Scale to Zero](../../../docs/architecture/autoscaling/keda-epp.md#scale-to-zero).

## Legacy Prometheus Adapter Path

Existing direct-HPA deployments can refer to the
[Prometheus Adapter notes](../promadapter.md) while migrating. New EPP
autoscaling deployments should use KEDA and should not install Prometheus
Adapter solely for this guide.
