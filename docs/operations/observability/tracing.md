# Trace Requests

This guide shows how to enable [OpenTelemetry](https://opentelemetry.io/) distributed tracing across llm-d components and view traces in **Jaeger** or **Google Cloud Trace** (on GKE).

> [!NOTE]
> This guide assumes a running llm-d deployment with an InferencePool and model servers. For metrics and dashboards, see [Collect Metrics](./metrics.md) and [Use Grafana Dashboards](./dashboards.md).

Commands in this guide use `${NAMESPACE}` for the namespace where your llm-d workload runs:

```bash
export NAMESPACE=<your-llm-d-namespace>
```

## Request Path

An online request crosses up to four llm-d components before it reaches a model server. Each one exports its own spans, and W3C `traceparent` propagation joins them into one trace:

1. **Gateway or router proxy.** In the standalone router chart, Envoy can start the trace (see the table below). The gateway recipes do not enable tracing, so with a gateway the first llm-d component on the path usually starts it.
2. **Payload processor** (optional, `ext_proc`): request and response plugins, and model selection in multi-model routing.
3. **EPP** (`ext_proc`): filtering, scoring, tokenization and KV-cache lookups for the request.
4. **Routing proxy** on the decode pod (P/D disaggregation), or **Coordinator** (`coord-disaggregation`), which calls the gateway once per phase so that each EPP call joins the Coordinator's trace.
5. **Model servers** (prefill and decode).

Batch and asynchronous requests enter through their own services first: the **batch gateway** API server and batch processor, or the **async processor**, which pulls requests from a queue and sends them to the gateway.

## What Gets Traced

| Component | How tracing is turned on | Default sampler | `service.name` | Traced operations |
| --- | --- | --- | --- | --- |
| **vLLM / SGLang** (prefill + decode) | Kustomize: container args + `OTEL_*` env vars ([Step 2](#step-2-enable-tracing-on-the-model-server-and-routing-proxy)) | From `OTEL_TRACES_SAMPLER`; Step 2 sets `parentbased_traceidratio`, `1.0` | `OTEL_SERVICE_NAME` per engine and role, e.g. `vllm-decode` | Inference engine spans (`llm_request`, model loading, compilation) |
| **Routing proxy** (P/D sidecar) | `--tracing=true` + `OTEL_*` env vars ([Step 2](#step-2-enable-tracing-on-the-model-server-and-routing-proxy)) | `parentbased_traceidratio`, `0.1` unless `OTEL_TRACES_SAMPLER` or `OTEL_TRACES_SAMPLER_ARG` is set; Step 2 sets `1.0` | `llm-d-disagg-sidecar`, or `OTEL_SERVICE_NAME` (Step 2 uses `routing-proxy`) | KV transfer coordination |
| **EPP** | Helm: [`tracing.values.yaml`](../../../guides/recipes/router/features/tracing.values.yaml) or [`tracing-gke.values.yaml`](../../../guides/recipes/router/features/tracing-gke.values.yaml) ([Step 3](#step-3-enable-tracing-on-epp)) | Chart: `parentbased_traceidratio`, `0.1`; the recipe values set `0.05` | `llm-d-router/epp` | Request routing, endpoint filtering/scoring, KV-cache indexing, tokenization |
| **KV-cache indexer** (in the EPP) | EPP tracing; KV-event spans also need `kvEventsConfig.tracing: true` on the precise prefix cache producer | Same as the EPP | `llm-d-router/epp` | KV-event receive, decode and processing (opt-in), index lookups |
| **Coordinator** | `tracing: true` in its configuration (or `--tracing`), with `OTEL_*` env vars | `parentbased_traceidratio`, `0.1` unless `OTEL_TRACES_SAMPLER` or `OTEL_TRACES_SAMPLER_ARG` is set | `llm-d-coordinator`, or `OTEL_SERVICE_NAME` | One span per request, pipeline, step and gateway call |
| **Router proxy** (`llm-d-router-standalone` chart) | Helm: `router.proxy.tracing.enabled: true` | `router.proxy.tracing.samplingPercentage: 10` for requests that arrive without a sampling decision | `envoy-proxy` (`router.proxy.tracing.serviceName`) | Proxy span; the trace context is passed to the EPP on the `ext_proc` stream |
| **Payload processor** | Helm ([`llm-d-inference-payload-processor`](https://github.com/llm-d/llm-d-inference-payload-processor) chart): `payloadProcessor.tracing.enabled: true` (adds `--tracing=true`) and `otelExporterEndpoint` | `payloadProcessor.tracing.sampling`: `parentbased_traceidratio`, `0.1` | `inference.llm-d.ai/inference-payload-processor` (`otelServiceName`) | Gateway request, request and response plugins, model selection |
| **Batch gateway** (API server and processor) | Helm ([`llm-d-batch-gateway`](https://github.com/llm-d/llm-d-batch-gateway) chart): `global.otel.endpoint` (empty by default) | `global.otel.sampler: parentbased_traceidratio` with `samplerArg: "1.0"`, so every trace | `batch-gateway` for both; tell them apart by `k8s.pod.name` | Batch processing, storage and reconciler operations; `postgresqlTracing` adds per-query spans |
| **Async processor** | Helm ([`llm-d-async`](https://github.com/llm-d/llm-d-async) chart): `ap.otel.endpoint` (empty by default; the processor traces only when `OTEL_EXPORTER_OTLP_ENDPOINT` is set) | `ap.otel.sampler: parentbased_traceidratio` with `samplerArg: "1.0"`, so every trace | `llm-d-async` | One span per processed request (`process-request`); `redisTracing` adds per-command spans |

All components export traces via OTLP gRPC to an OpenTelemetry Collector (`http://otel-collector:4317` for the in-namespace collector or `http://opentelemetry-collector.gke-managed-otel.svc.cluster.local:4317` for GKE Managed OpenTelemetry), which filters noise (e.g., `/metrics` scraping spans), batches traces, and forwards them to Jaeger or Google Cloud Trace.

### Sampling Across Components

With a `parentbased_*` sampler, a component that receives a `traceparent` follows the decision of the component that started the trace. Only the component that starts a trace applies its own ratio. The defaults differ:

- The router, Coordinator, routing proxy and payload processor default to 10% (`0.1`), and the router recipe values to 5% (`0.05`).
- The batch gateway and async processor charts default to `samplerArg: "1.0"`, so they trace every request they start. A batch or async request is then traced at every component on its path, at any router ratio.

To keep one rate across the deployment, give every component that can start a trace the same ratio:

- EPP: `router.tracing.sampling.samplerArg`
- Router proxy: `router.proxy.tracing.samplingPercentage`, in percent (`5` for `0.05`)
- Payload processor: `payloadProcessor.tracing.sampling.samplerArg`
- Coordinator: `OTEL_TRACES_SAMPLER_ARG`. In `coord-disaggregation` inference requests reach the Coordinator first, so its ratio, not the EPP's, sets their rate.
- Batch gateway: `global.otel.samplerArg`
- Async processor: `ap.otel.samplerArg`

A gateway or client that sends `traceparent` makes the decision for the whole trace.

## Step 1: Set Up the Tracing Collector and Backend

<!-- tabs:start group=tracing -->
<details open>
<summary><b>Jaeger (OSS / OpenShift)</b></summary>

Deploy the OTel Collector and Jaeger into the same namespace as your llm-d workload:

```bash
./guides/recipes/observability/install-otel-collector-jaeger.sh -n ${NAMESPACE}
```

> [!NOTE]
> If the [OpenTelemetry Operator](https://opentelemetry.io/docs/kubernetes/operator/) is installed, the script uses an `OpenTelemetryCollector` CR. Otherwise it deploys a standalone collector Deployment.

Verify the components are running:

```bash
kubectl get pods -n ${NAMESPACE} -l app=otel-collector
kubectl get pods -n ${NAMESPACE} -l app=jaeger
```

Expected output:

```text
NAME                              READY   STATUS    RESTARTS   AGE
otel-collector-xxxxxxxxx-xxxxx    1/1     Running   0          30s

NAME                      READY   STATUS    RESTARTS   AGE
jaeger-xxxxxxxxx-xxxxx    1/1     Running   0          30s
```

### Manual Deployment

If you prefer to apply manifests directly:

```bash
# Standalone collector (no operator)
kubectl apply -n ${NAMESPACE} -f guides/recipes/observability/tracing/jaeger-all-in-one.yaml \
  -f guides/recipes/observability/tracing/otel-collector.yaml

# Or with the OTel Operator installed
kubectl apply -n ${NAMESPACE} -f guides/recipes/observability/tracing/jaeger-all-in-one.yaml \
  -f guides/recipes/observability/tracing/otel-collector-operator.yaml
```

Verify with the same `kubectl get pods` commands above.

### Add Grafana Tempo (optional)

Grafana's Jaeger data source lists traces with their name and total duration. To query span attributes, for example one row per request with the EPP's and vLLM's values for each span, add [Grafana Tempo](https://grafana.com/docs/tempo/latest/) next to Jaeger. Tempo answers [TraceQL](https://grafana.com/docs/tempo/latest/traceql/) queries, and the collector exports every trace to both backends:

```bash
./guides/recipes/observability/install-otel-collector-jaeger.sh --tempo -n ${NAMESPACE}
kubectl get pods -n ${NAMESPACE} -l app=tempo
```

Then run `install-prometheus-grafana.sh` again. It adds a Tempo data source (uid `tempo`) to Grafana and points the latency exemplar links at it.

The Tempo in [`tempo.yaml`](../../../guides/recipes/observability/tracing/tempo.yaml) keeps traces on an `emptyDir` volume for 24 hours, and loses them when the pod restarts. For longer retention, deploy Tempo with object storage.

`install-otel-collector-jaeger.sh --tempo` adds the collector settings in [`otel-collector-tempo-exporter.yaml`](../../../guides/recipes/observability/tracing/otel-collector-tempo-exporter.yaml) to the collector config. To apply the manifests directly, apply `tempo.yaml` and add these settings to the collector config yourself.

</details>
<details>
<summary><b>GKE (Google Cloud Trace)</b></summary>

Enable [GKE Managed OpenTelemetry](https://cloud.google.com/kubernetes-engine/docs/how-to/managed-otel-gke) (`--managed-otel-scope=COLLECTION_AND_INSTRUMENTATION_COMPONENTS`; see [GKE Monitoring & Telemetry](../../infrastructure/providers/gke/README.md#monitoring--telemetry)):

```bash
gcloud container clusters update <cluster-name> \
  --location=<region-or-zone> \
  --managed-otel-scope=COLLECTION_AND_INSTRUMENTATION_COMPONENTS
```

GKE deploys and manages an OpenTelemetry Collector in the `gke-managed-otel` namespace (`http://opentelemetry-collector.gke-managed-otel.svc.cluster.local:4317` for OTLP gRPC, `:4318` for OTLP HTTP) with built-in authentication to [Google Cloud Trace](https://cloud.google.com/trace/docs) and automatic Kubernetes resource attribute enrichment (`k8s.cluster.name`, `k8s.namespace.name`, `k8s.pod.name`, `k8s.node.name`). No collector deployment or Workload Identity IAM configuration is required in your workload namespace.

Verify the managed collector is running:

```bash
kubectl get pods,svc -n gke-managed-otel
```

Expected output:

```text
NAME                                         READY   STATUS    RESTARTS   AGE
pod/opentelemetry-collector-xxxxxxxx-xxxxx   1/1     Running   0          1m

NAME                              TYPE        CLUSTER-IP       EXTERNAL-IP   PORT(S)             AGE
service/opentelemetry-collector   ClusterIP   34.118.234.183   <none>        4317/TCP,4318/TCP   1m
```

> [!NOTE]
> **Fallback (Self-Managed Collector for Cloud Trace):** If `--managed-otel-scope` is not enabled on your cluster, grant `roles/cloudtrace.agent` to the `default` ServiceAccount in `${NAMESPACE}` via Workload Identity and deploy the standalone Cloud Trace collector with `./guides/recipes/observability/install-otel-collector-jaeger.sh --gke -n ${NAMESPACE}` (which applies [`otel-collector-gke.yaml`](../../../guides/recipes/observability/tracing/otel-collector-gke.yaml) at `http://otel-collector:4317`).

</details>
<!-- tabs:end -->

## Step 2: Enable Tracing on the Model Server and Routing Proxy

Model servers are deployed with Kustomize. Several guide overlays (such as [`guides/optimized-baseline/modelserver/gpu/vllm/base/patch-vllm.yaml`](../../../guides/optimized-baseline/modelserver/gpu/vllm/base/patch-vllm.yaml)) include commented-out tracing blocks that can be uncommented before applying the overlay.

Set the collector endpoint according to your Step 1 backend:

- **Jaeger (OSS / OpenShift):** `http://otel-collector:4317`
- **GKE (Managed OpenTelemetry):** `http://opentelemetry-collector.gke-managed-otel.svc.cluster.local:4317` (or `http://otel-collector:4317` if using the self-managed fallback collector)

### Model Server (`modelserver` container)

The example below uses vLLM; SGLang and other OpenTelemetry-capable model servers use the same `OTEL_*` environment variables with `OTEL_SERVICE_NAME` set to match the engine and role. Add the engine's tracing flags to its serve command and the `OTEL_*` environment variables to the `modelserver` container:

```yaml
# Add to the modelserver container args (vLLM shown):
#   - "--otlp-traces-endpoint=http://otel-collector:4317"
#   - "--collect-detailed-traces=all"

# Add to the modelserver container env (applies to any OpenTelemetry-capable engine):
env:
  - name: OTEL_SERVICE_NAME
    value: "vllm-decode"  # name per engine/role, e.g. vllm-decode, vllm-prefill, sglang-decode
  - name: OTEL_EXPORTER_OTLP_ENDPOINT
    value: "http://otel-collector:4317"
  - name: OTEL_TRACES_SAMPLER
    value: "parentbased_traceidratio"
  - name: OTEL_TRACES_SAMPLER_ARG
    value: "1.0"
```

### Routing Proxy (`routing-proxy` sidecar, P/D disaggregation only)

For prefill/decode disaggregated deployments, enable tracing on the `routing-proxy` initContainer on the decode pod by adding `--tracing=true` to `args` and the `OTEL_*` environment variables to `env`:

```yaml
initContainers:
  - name: routing-proxy
    args:
      - --tracing=true
    env:
      - name: OTEL_SERVICE_NAME
        value: "routing-proxy"
      - name: OTEL_EXPORTER_OTLP_ENDPOINT
        value: "http://otel-collector:4317"
      - name: OTEL_TRACES_SAMPLER
        value: "parentbased_traceidratio"
      - name: OTEL_TRACES_SAMPLER_ARG
        value: "1.0"
```

> [!NOTE]
> Updating container `args` or `env` restarts the model server pods and reloads the model. Wait for the rollout before sending test requests:
>
> ```bash
> # Deployment-based guides (e.g. optimized-baseline)
> kubectl rollout status deployment -n ${NAMESPACE} -l llm-d.ai/role
> # P/D and wide-EP guides (DisaggregatedSet)
> kubectl wait --for=condition=Available disaggregatedset -n ${NAMESPACE} --all --timeout=1800s
> ```

## Step 3: Enable Tracing on EPP

Layer the tracing values file for your platform when installing or upgrading the router Helm chart (see [Router Recipes — Enable Distributed Tracing](../../../guides/recipes/router/README.md#enable-distributed-tracing-optional)). Because the recipes default to a 5% sampling ratio (`samplerArg: "0.05"`), override `router.tracing.sampling.samplerArg="1.0"` when verifying with a small number of test requests:

<!-- tabs:start group=tracing -->
<details open>
<summary><b>Jaeger (OSS / OpenShift)</b></summary>

Re-run your guide's router `helm upgrade --install` command with the tracing values file ([`guides/recipes/router/features/tracing.values.yaml`](../../../guides/recipes/router/features/tracing.values.yaml), which exports to `http://otel-collector:4317`) added after the guide's own values files:

```bash
  -f ${REPO_ROOT}/guides/recipes/router/features/tracing.values.yaml \
  --set router.tracing.sampling.samplerArg="1.0"
```

</details>
<details>
<summary><b>GKE (Google Cloud Trace)</b></summary>

Re-run your guide's router `helm upgrade --install` command with [`guides/recipes/router/features/tracing-gke.values.yaml`](../../../guides/recipes/router/features/tracing-gke.values.yaml) (`http://opentelemetry-collector.gke-managed-otel.svc.cluster.local:4317`) added after the guide's own values files:

```bash
  -f ${REPO_ROOT}/guides/recipes/router/features/tracing-gke.values.yaml \
  --set router.tracing.sampling.samplerArg="1.0"
```

If your cluster uses the self-managed fallback collector from Step 1 (`install-otel-collector-jaeger.sh --gke`), layer [`guides/recipes/router/features/tracing.values.yaml`](../../../guides/recipes/router/features/tracing.values.yaml) (`http://otel-collector:4317`) instead of `tracing-gke.values.yaml`.

</details>
<!-- tabs:end -->

Wait for the EPP rollout to complete:

```bash
kubectl rollout status deployment/${GUIDE_NAME}-epp -n ${NAMESPACE}
```

## Step 4: View Traces

Send a few inference requests through the router (for example, using the verification commands in your guide), then inspect the traces in your backend:

<!-- tabs:start group=tracing -->
<details open>
<summary><b>Jaeger (OSS / OpenShift)</b></summary>

Access the Jaeger UI:

```bash
kubectl port-forward -n ${NAMESPACE} svc/jaeger-collector 16686:16686
# Open http://localhost:16686
```

> [!TIP]
> When running `kubectl` on a remote workstation or cloud VM and opening the browser on your local machine, either forward port `16686` over SSH (`ssh -N -L 16686:localhost:16686 <remote-host>`) and open `http://localhost:16686`, or pass `--address 0.0.0.0,::` to `kubectl port-forward` and open `http://<remote-host>:16686`.

Verify traces are flowing:

1. Open the Jaeger UI (`http://localhost:16686`).
2. Select a service (e.g., `llm-d-router/epp` or `vllm-decode`).
3. Click **Find Traces**.

You should see traces with multiple spans covering the request lifecycle. You can also verify via the Jaeger API:

```bash
curl -s http://localhost:16686/api/services | jq '.data'
```

Expected output:

```json
[
  "vllm-decode",
  "llm-d-router/epp"
]
```

### Inspecting Per-Span Latency Distributions in Jaeger

In the Jaeger **Search** tab, filtering by **Operation** (such as `scoring`, `tokenize`, or `request_orchestration`) still plots the **end-to-end root trace duration** on the scatter plot rather than the child span's own duration. To inspect aggregate latency percentiles (p50/p95/p99) for individual spans:

- **Query the Jaeger REST API (`/api/traces`)**: Each span entry in `http://localhost:16686/api/traces?service=llm-d-router%2Fepp&limit=100` reports its `duration` in microseconds (`duration / 1000.0` ms), grouped by `operationName`.
- **Enable the OTel `spanmetrics` connector**: Configure the [`spanmetrics` connector](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/connector/spanmetricsconnector) in `otel-collector-config` to export per-span latency histograms (`traces_span_metrics_duration_milliseconds_bucket{service_name="...", span_name="..."}`) to Prometheus.

</details>
<details>
<summary><b>GKE (Google Cloud Trace)</b></summary>

Open [Trace Explorer](https://console.cloud.google.com/traces/explorer) in the Google Cloud console:

1. In the filter bar, filter by **ServiceName** (`llm-d-router/epp` or `vllm-decode`) and/or **SpanName** (e.g., `request`, `request_orchestration`, `run_scheduler_profile`, `filter_endpoints`, `filter_prefix_cache_affinity`, `scoring`, `pick_endpoints`, `tokenize`, or `llm_request`).
2. Inspect the **aggregate latency distribution** for the selected span in the top chart:
   - **Heatmap view**: Shows span duration density over time.
   - **Percentile view**: Plots **p50, p90, p95, and p99** latency lines for the filtered span.
3. Click any point in the heatmap to inspect the correlated waterfall span tree across `llm-d-router/epp` and `vllm-decode`.

</details>
<!-- tabs:end -->

If you only see generic `GET` spans, check that:

- The vLLM container args include `--collect-detailed-traces=all`
- The EPP deployment has `router.tracing.enabled=true` and `samplerArg` is high enough to sample your test traffic

## Production Recommendations

- **Sampling**: Set `samplerArg` to `"0.05"` (5%, the default in [`tracing.values.yaml`](../../../guides/recipes/router/features/tracing.values.yaml)) or `"0.1"` (10%) to bound tracing overhead under production load, and lower the batch gateway and async processor `samplerArg` from their `"1.0"` default (see [Sampling Across Components](#sampling-across-components))
- **Collector**: Use the OTel Collector to batch, filter `/metrics` spans, and export traces to a persistent backend
- **Backend**: Use Google Cloud Trace on GKE, Jaeger with Elasticsearch/Cassandra storage, or Grafana Tempo for long-term retention
- **Service names**: Set `OTEL_SERVICE_NAME` per container (e.g., `vllm-decode`, `vllm-prefill`, `routing-proxy`) to distinguish roles and environments

### Sampling by Fairness ID

A trace view of the requests of one router (EPP) fairness ID, a tenant or a session, shows only the sampled requests: with `samplerArg: "0.05"`, about 1 in 20 requests of each fairness ID. To trace every request, set `router.tracing.sampling.samplerArg="1.0"`. The model server's `parentbased_traceidratio` sampler follows the router's decision.

To store fewer traces and still keep every request of a kept fairness ID, keep the router at `"1.0"` and add the `tail_sampling` processor to the collector config (the `otel-collector-config` ConfigMap, or `spec.config` of the `OpenTelemetryCollector` CR):

```yaml
processors:
  tail_sampling:
    decision_wait: 10s
    num_traces: 100000
    policies:
      # About 1 in 10 fairness IDs, with all their requests.
      # OTTL has no modulo operator: x - (x / 10) * 10 is the remainder.
      - name: one-in-ten-fairness-ids
        type: ottl_condition
        ottl_condition:
          error_mode: ignore
          span:
            - 'attributes["llm_d.epp.fairness.source"] != nil and attributes["llm_d.epp.fairness.source"] != "default" and FNV(attributes["llm_d.epp.fairness.id"]) - (FNV(attributes["llm_d.epp.fairness.id"]) / 10) * 10 == 0'
      # About 1 in 10 requests without a fairness ID, which share "default-flow".
      - name: one-in-ten-default-requests
        type: and
        and:
          and_sub_policy:
            - name: source-default
              type: ottl_condition
              ottl_condition:
                error_mode: ignore
                span:
                  - 'attributes["llm_d.epp.fairness.source"] == "default"'
            - name: ten-percent
              type: probabilistic
              probabilistic:
                sampling_percentage: 10
service:
  pipelines:
    traces:
      processors: [filter/drop-metrics-scraping, tail_sampling, batch]
```

The first policy hashes `llm_d.epp.fairness.id`, so a fairness ID is kept or dropped with all its requests: whole sessions when the fairness ID is a session ID, and whole tenants when it is a tenant. Requests without a fairness ID have the source `default` and all share the fairness ID `default-flow`, so the second policy samples them per request. To keep 1 in N, replace both `10`s in the first policy's condition with N and set `sampling_percentage` to 100 / N.

The collector decides `decision_wait` after the first span of a trace arrives. Every router span carries the fairness ID, so the decision does not wait for the response. Spans that arrive later, such as the router's `request` span and the model server's `llm_request` span of a long streaming response, follow the decision while the trace is among the last `num_traces` traces, so `num_traces` must hold the traces that arrive during the longest request.

Tail sampling needs every span of a trace in one collector. The model server's spans do not carry the fairness ID, so with more than one collector replica, a first collector layer routes spans by trace ID with the `loadbalancing` exporter to the sampling collectors, here found through the DNS name `otel-sampler` (a headless Service):

```yaml
exporters:
  loadbalancing:
    routing_key: traceID
    protocol:
      otlp:
        tls:
          insecure: true
    resolver:
      dns:
        hostname: otel-sampler
        port: "4317"
```

Tail sampling can drop a trace after the router attached its exemplar to a metric (see the exemplar note in [Set Up the Monitoring Stack](./setup.md#step-3-install-distributed-tracing-optional)).

## Environment Variable Reference

When tracing is enabled, these environment variables are set on model server and `routing-proxy` containers, and the router, payload processor, batch gateway and async processor charts set them from their values:

| Variable | Description |
| --- | --- |
| `OTEL_SERVICE_NAME` | Service identifier (e.g., `vllm-decode`, `vllm-prefill`, `routing-proxy`) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Collector endpoint (`http://otel-collector:4317`) |
| `OTEL_TRACES_SAMPLER` | Sampler type (e.g., `parentbased_traceidratio`) |
| `OTEL_TRACES_SAMPLER_ARG` | Sampling ratio (`1.0` = 100%, `0.1` = 10%, `0.05` = 5%) |

## Cleanup

```bash
./guides/recipes/observability/install-otel-collector-jaeger.sh -u -n ${NAMESPACE}
```
