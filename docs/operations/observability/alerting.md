# Configure Alerts

This page covers default sets of Prometheus alerting rules for the EPP (Endpoint Picker), the Coordinator, and the Batch Gateway. For Prometheus and Grafana installation, see [Set Up the Monitoring Stack](./setup.md) first, and for the metrics these alerts are built on, see [Router (EPP) Metrics](./router-metrics.md) (including [Coordinator Metrics](./router-metrics.md#coordinator-metrics)) and [Batch Gateway Metrics](./batch-gateway-metrics.md).

The rules ship as a [`PrometheusRule`](https://prometheus-operator.dev/docs/getting-started/design/#prometheusrule) custom resource, so they require the Prometheus Operator (bundled with the kube-prometheus-stack installed by the [setup guide](./setup.md)).

> [!NOTE]
> Commands on this page use `${NAMESPACE}` for the namespace where your llm-d workload runs. Set it before following along:
>
> ```bash
> export NAMESPACE=<your-llm-d-namespace>
> ```

## Prerequisites

- A running llm-d deployment with an InferencePool — see the [quickstart](../../getting-started/quickstart.md) if needed
- Prometheus and the Prometheus Operator installed — see [Set Up the Monitoring Stack](./setup.md)
- EPP metrics being scraped — see [Collect Metrics](./metrics.md#step-2-scrape-epp-metrics) (verify the `epp-servicemonitor` ServiceMonitor exists)

## Step 1: Apply the Alerting Rules

Apply the bundled `PrometheusRule`:

```bash
kubectl apply -n ${NAMESPACE} -f guides/recipes/observability/alerts/epp-alerting-rules.yaml
```

> [!NOTE]
> The bundled [`install-prometheus-grafana.sh`](../../../guides/recipes/observability/install-prometheus-grafana.sh) opens Prometheus' `ruleSelector` so any `PrometheusRule` is discovered (central mode). If you run the installer in individual/scoped mode, Prometheus only selects rules carrying the `monitoring-ns: ${NAMESPACE}` label in a namespace with the same label — add that label to the `PrometheusRule` (and its namespace) to match your `ServiceMonitor`. If you bring your own Prometheus, make sure its `ruleSelector` matches the `app: epp-metrics` label on this resource.

## Step 2: Verify

Confirm the rule was created:

```bash
kubectl get prometheusrules -n ${NAMESPACE}
```

Expected output:

```text
NAME                 AGE
epp-alerting-rules   10s
```

Then open the Prometheus UI and check that the rules loaded under **Status → Rule Health** (or `http://localhost:9090/rules` after port-forwarding — see [Collect Metrics](./metrics.md#step-5-query-metrics-in-prometheus)). You should see the `epp.availability` and `epp.selfhealth` groups.

## Alert Reference

All metric names use the current `llm_d_epp_*` prefix. Thresholds and `for:` windows are conservative defaults — tune them for your traffic profile (see [Customization](#customization)).

### Availability and errors (`epp.availability`)

| Alert | Severity | Fires when | Why it matters |
| --- | --- | --- | --- |
| `EPPHighErrorRatio` | warning | Error ratio > 5% for 10m | Backend or routing failures are degrading a meaningful share of requests |
| `EPPCriticalErrorRatio` | critical | Error ratio > 20% for 5m | The inference path is likely broken, not just degraded |
| `EPPNoReadyEndpoints` | critical | `llm_d_epp_ready_endpoints == 0` for 2m | The pool has no routable endpoints — every request fails |
| `EPPMetricsAbsent` | critical | `absent(llm_d_epp_ready_endpoints)` for 5m | Coarse cluster-wide signal: no EPP metrics from any pool — every EPP is down or scraping stopped entirely (a silent observability gap) |

The error-ratio alerts are `0/0`-safe: with no traffic the expression yields no value and stays silent. On very low-volume workloads you may see startup flapping — add a request-rate floor with `and sum(rate(llm_d_epp_request_total[5m])) > N`.

> [!NOTE]
> `EPPMetricsAbsent` uses `absent()`, which only fires when *no* `llm_d_epp_ready_endpoints` series exist at all. In multi-pool deployments, one pool's EPP can die while the others keep reporting — its series vanish rather than report `0`, so neither this alert nor `EPPNoReadyEndpoints` fires for it. For per-pool coverage, alert on series that existed recently but disappeared:
>
> ```promql
> llm_d_epp_ready_endpoints offset 15m unless llm_d_epp_ready_endpoints
> ```
>
> This fires once per vanished pool, at the cost of a fixed lookback window (a pool removed on purpose also fires until the offset ages out).

### EPP self-health (`epp.selfhealth`)

| Alert | Severity | Fires when | Why it matters |
| --- | --- | --- | --- |
| `EPPDataLayerPollErrors` | warning | `llm_d_epp_datalayer_poll_errors_total` increasing for 10m | A data source failed to poll — scheduling may be running on stale endpoint state |
| `EPPDataLayerExtractErrors` | warning | `llm_d_epp_datalayer_extract_errors_total` increasing for 10m | A data extractor failed — scheduling may be running on stale state |
| `EPPExtProcStreamErrors` | warning | `llm_d_epp_extproc_streams_total{code!~"OK\|Canceled"}` increasing for 10m | Envoy↔EPP `ext_proc` streams are terminating abnormally |

> [!NOTE]
> `EPPExtProcStreamErrors` relies on opt-in metrics enabled by the EPP `--enable-grpc-stream-metrics` flag. When the flag is unset, the series are absent and the alert never fires. The matcher excludes `OK` and `Canceled` (a normal client disconnect) — adjust it for your environment.

### Latency SLO burn rate

The optional `epp.slo` group alerts on the fraction of latency SLO evaluations that fail.
It requires a router build exporting `llm_d_epp_request_slo_evaluated_total`; router
`v1.1.0` does not export this counter. The plugin and per-request measurement requirements
are described in [Predicted Latency & SLO](./router-metrics.md#predicted-latency--slo).
These alerts cover evaluated latency rather than availability. Keep the availability and
self-health rules installed alongside them.

> [!IMPORTANT]
> A missing evaluation counter makes these rules silent. Send requests with SLO headers,
> allow at least two scrapes, and confirm the counter advances on each active replica before
> relying on the alerts. Absence can mean an incompatible build, no plugin, no SLO headers,
> no usable observations, or a scraping failure.

After generating SLO-tagged traffic, query:

```promql
sum by (namespace, job, instance, plugin_name, type) (
  increase(llm_d_epp_request_slo_evaluated_total[5m])
)
```

Install the SLO resource once per Prometheus selection domain, using the same
`ruleSelector` and scoped-mode labels as [Step 1](#step-1-apply-the-alerting-rules):

```bash
kubectl apply -n ${NAMESPACE} -f guides/recipes/observability/alerts/epp-slo-alerting-rules.yaml
```

The resource namespace does not scope the queries. The rules preserve `namespace` and
`job` to distinguish router deployments, plus `plugin_name`, `plugin_type`, `model_name`,
`target_model_name`, and `type`. They preserve `cluster` when that label is present in the
queried series. Custom scrape configurations must provide stable deployment labels;
queries across clusters also need a distinct cluster label. Prometheus external labels
alone are not present in locally evaluated queries. Replica labels such as `pod` and
`instance` are aggregated after calculating each counter's rate.

Under **Status → Rule Health**, confirm `epp.slo` contains six recording rules and three
alerts, with no evaluation errors. The group evaluates every minute. Query
`epp:slo_violation_rate:ratio5m` and `epp:slo_burn_rate_fast:ratio` to inspect its results.

#### Budget and alert defaults

The default attainment target is 99% of evaluations within the latency threshold specified
on each request, with a 1% error budget and a 30-day reference horizon. The latency
threshold in milliseconds and the attainment percentage are separate settings.
Burn rate is the violation ratio divided by the error budget. The windows follow the
[multi-window burn-rate approach](https://sre.google/workbook/alerting-on-slos/).

| Alert | Severity | Fires when |
| --- | --- | --- |
| `EPPSLOBurnRateFast` | critical | Burn rate > 14.4 in both 1h and 5m windows for 2m |
| `EPPSLOBurnRateSlow` | warning | Burn rate > 6 in both 6h and 30m windows for 15m |
| `EPPSLOViolationRatioHigh` | warning | More than 5% of evaluations violate their latency SLO over 5m for 10m |

At a steady rate, the fast threshold consumes 2% of the reference budget per hour and
the slow threshold consumes 5% per six hours. The slow alert uses warning severity in
this recipe. Each alert retains the SLO type, so TTFT and TPOT are independent.

To adjust attainment, replace `0.01` with `1 - target` in both burn-rate recording rules
and in the two burn-rate alert expressions, and update the target in their descriptions.
To adjust the reference horizon, recalculate
the burn thresholds as `budget_fraction_to_consume * horizon / long_window`. The direct
5% violation-ratio alert is independent of the error budget. Compare the ratio against
`burn_threshold * error_budget` before normalizing for display to avoid rounding an
exact threshold upward during division.

#### Interpreting zero and missing data

The denominator counts only evaluations of the relevant SLO type. Unannotated requests
do not dilute the ratio. Both counters are matched per replica before aggregation, so
violations from an older router cannot enter an instrumented denominator during a rollout.
Until every replica has been upgraded and evaluated tagged requests, coverage is partial.

Evaluated traffic with no violations produces zero. No evaluations in the window,
missing metrics, or fewer than two counter samples produce no ratio. This does not
establish health. The rules do not replace scrape monitoring; `EPPMetricsAbsent` retains
the cluster-wide limitation described in the availability section.

Rates use the history available in each range. A newly started router does not need six
hours of traffic to produce a six-hour recording, and that recording does not establish
six hours of observed compliance. The first observed counter value is a baseline;
events before the first scrape cannot be recovered from `rate()`.

There is no minimum request-count gate. A small number of failed evaluations can produce
a high ratio on a low-volume service. Tune durations or add an evaluation-count gate
using the same labels and population when that matches the service's operating policy.

#### Responding and routing

When an alert fires, identify the namespace, job, plugin, model, target model, and SLO type
from its labels. Check the client thresholds and `streamingMode`, then inspect queue wait,
endpoint health, saturation, and predictor failures using the
[PromQL reference](./promql.md). A latency violation alone does not identify a capacity
or predictor problem.

Group notifications by the deployment, plugin, model, and SLO type. A fast critical alert
can overlap both warnings; configure Alertmanager to inhibit `EPPSLOBurnRateSlow` and
`EPPSLOViolationRatioHigh` while `EPPSLOBurnRateFast` is firing with equal `cluster`,
`namespace`, `job`, `plugin_name`, `plugin_type`, `model_name`, `target_model_name`, and
`type` labels. Notification destinations remain part of the operator's Alertmanager configuration.

#### Testing the SLO rules locally

With PyYAML and a `promtool` binary installed, run:

```bash
python3 scripts/check-epp-slo-rules.py --promtool promtool
```

The command extracts the rule specification into a temporary directory, validates PromQL,
and executes synthetic histories covering the long windows without real-time waits.

### Coordinator (`coordinator.availability`, `coordinator.steps`)

These alerts cover the llm-d Coordinator, which runs the disaggregation pipeline (and the async-broker step) in front of the model servers. They are shipped as a separate `PrometheusRule` and are only relevant if your deployment runs the Coordinator.

> [!IMPORTANT]
> These rules only receive data once the Coordinator's own `/metrics` endpoint (named container port `metrics`, default `9090`) is scraped. Without it, `CoordinatorMetricsAbsent` fires permanently and the other alerts never evaluate.
> Create the Coordinator `PodMonitor` (or `PodMonitoring` on GKE) as described in [Collect Metrics](./metrics.md#step-3-scrape-coordinator-metrics). If you deployed the [coordinator disaggregation guide](../../../guides/coord-disaggregation/README.md), apply its `coordinator/monitoring` kustomization instead. Verify with `kubectl get podmonitors -n ${NAMESPACE}` and check that the `llm-d-coordinator` target shows `UP` at `http://localhost:9090/targets`.

```bash
kubectl apply -n ${NAMESPACE} -f guides/recipes/observability/alerts/coordinator-alerting-rules.yaml
kubectl get prometheusrules -n ${NAMESPACE}
```

You should then see the `coordinator.availability` and `coordinator.steps` groups under **Status → Rule Health** in the Prometheus UI. If you bring your own Prometheus, its `ruleSelector` must match this resource's label, `app: coordinator-metrics`.

| Alert | Severity | Fires when | Why it matters |
| --- | --- | --- | --- |
| `CoordinatorHighErrorRatio` | warning | Error ratio > 5% for 10m | Pipeline or upstream failures are degrading a meaningful share of client requests |
| `CoordinatorCriticalErrorRatio` | critical | Error ratio > 20% for 5m | The disaggregated inference path is likely broken, not just degraded |
| `CoordinatorMetricsAbsent` | warning | `absent(llm_d_coordinator_request_total)` for 5m | Coarse cluster-wide signal: no Coordinator metrics at all — every Coordinator is down or scraping stopped |
| `CoordinatorStepErrors` | warning | `llm_d_coordinator_step_errors_total{error_code!~"bad_request\|upstream_4xx"}` increasing for 10m, per `step` and `error_code` | A specific pipeline stage is failing |

The error-ratio alerts sum both sides before dividing (`request_error_total` has an `error_code` label that `request_total` lacks) and are `0/0`-safe, like the EPP ones.

The numerators count only server-side failures (`error_code` not `bad_request` or `upstream_4xx`); this differs from the EPP rules, which count every error code.

`CoordinatorStepErrors` covers every step, including `async-broker`. An `error_code` of `upstream_transport` means no response was received (connection refused, timeout, reset); on `step="async-broker"` it points at a Redis or network failure on the enqueue path.

> [!NOTE]
> `llm_d_coordinator_request_total` has no series until a Coordinator serves its first request, so `CoordinatorMetricsAbsent` also fires for a Coordinator that is running but has had no traffic since it last restarted. Like `EPPMetricsAbsent`, it will not catch one Coordinator dying while others keep reporting.

```promql
up{job=~"(.*/)?llm-d-coordinator"} == 0
```

This per-pod query avoids the idle false positive and catches a single dead coordinator once the PodMonitor is in place; adjust the job matcher if your resource has a different name.

### Batch Gateway (`batch-gateway.rules`)

These alerts cover the Batch Gateway processor and GC reconciler rather than the request path, so they are shipped as a separate `PrometheusRule` and are only relevant if you deployed the [Batch Gateway guide](../../../guides/batch-serving/batch-gateway/README.md).

```bash
kubectl apply -n ${NAMESPACE} -f guides/recipes/observability/alerts/batch-gateway-alerting-rules.yaml
kubectl get prometheusrules -n ${NAMESPACE}
```

You should then see the `batch-gateway.rules` group under **Status → Rule Health** in the Prometheus UI.

> [!IMPORTANT]
> Every expression in this file is scoped with `namespace="batch-gateway"`, the namespace the Batch Gateway guide deploys into. The Batch Gateway metric names are unprefixed and generic (`jobs_processed_total`, `active_workers`), so an unscoped rule can pick up unrelated workloads. If you deployed into a different namespace, edit the matchers to match — applying the `PrometheusRule` into your namespace does **not** scope its queries.
> If you bring your own Prometheus, its `ruleSelector` must match this resource's label, `app: batch-gateway-metrics` (not `app: epp-metrics`, which is specific to the EPP rule).

| Alert | Severity | Fires when | Why it matters |
| --- | --- | --- | --- |
| `BatchGatewayHighQueueWait` | warning | p95 `job_queue_wait_duration_seconds` > 300s for 15m | Jobs are backing up in the priority queue faster than workers drain it |
| `BatchGatewayHighJobFailureRate` | warning | Failed share of `jobs_processed_total` > 10% for 10m | Job execution is failing at a rate users will notice |
| `BatchGatewayExpiredJobsDetected` | warning | Expired share of `jobs_processed_total` > 3% for 10m | Jobs are aging out before execution — capacity or completion-window problem, not a code failure |
| `BatchGatewayWorkersSaturated` | warning | `active_workers / total_workers` > 90% for 15m | The worker pool is the bottleneck; raise `NumWorkers` or add replicas |
| `BatchReconcilerErrors` | warning | `batch_reconciler_errors_total` increased over 65m | The GC orphan reconciler is failing, so orphaned jobs are not being recovered |

The two ratio alerts use `clamp_min` on the denominator, so they stay silent when no jobs are being processed rather than dividing by zero.

`BatchReconcilerErrors` uses `increase()` over a 65m window rather than `rate()`: the reconciler runs on a 60m interval by default and increments the counter at most once per cycle, which is too sparse for a `rate()` threshold. If you shorten `reconciler.interval` in the GC config, shorten the window to match — a window shorter than the interval can miss a once-per-cycle failure, and a much longer one keeps the alert firing after the error has aged out.

## Customization

These rules are a starting point, not a tuned policy. Common adjustments:

- **Thresholds and durations** — edit the `expr` comparison (`> 0.05`) and the `for:` window per alert to match your SLOs and noise tolerance.
- **Routing** — the `severity: warning|critical` labels are the hook for Alertmanager routing (e.g. page on `critical`, Slack on `warning`). Configure routes in your Alertmanager config.
- **Scope** — to alert per pool or per model, add a `by (...)` clause to the error-ratio expressions using labels such as `name` or `model_name`.

See the [PromQL Reference](./promql.md) for more queries you can promote into alerts (for example latency SLOs and flow-control saturation).

## Cleanup

```bash
kubectl delete -n ${NAMESPACE} -f guides/recipes/observability/alerts/epp-alerting-rules.yaml
kubectl delete -n ${NAMESPACE} -f guides/recipes/observability/alerts/epp-slo-alerting-rules.yaml --ignore-not-found=true
kubectl delete -n ${NAMESPACE} -f guides/recipes/observability/alerts/coordinator-alerting-rules.yaml
kubectl delete -n ${NAMESPACE} -f guides/recipes/observability/alerts/batch-gateway-alerting-rules.yaml
```

## Troubleshooting

### Rules don't appear in the Prometheus UI

1. Confirm the resource exists: `kubectl get prometheusrules -n ${NAMESPACE}`.
2. Confirm Prometheus' `ruleSelector` matches the rule's labels. The bundled installer sets `ruleSelectorNilUsesHelmValues: false` with an open `ruleSelector` in central mode; in scoped mode add the `monitoring-ns` label (see [Step 1](#step-1-apply-the-alerting-rules)).
3. Check the Prometheus Operator logs for rule-rejection errors: `kubectl logs -n llm-d-monitoring -l app.kubernetes.io/name=prometheus-operator`.

### An alert never fires

- `EPPExtProcStreamErrors` needs the EPP `--enable-grpc-stream-metrics` flag (see the note above).
- Error-ratio alerts only evaluate once there is traffic — see the `0/0`-safe note above.
- Self-health counters only produce series after the first error occurs.
