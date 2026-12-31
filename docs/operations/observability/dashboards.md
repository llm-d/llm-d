# Use Grafana Dashboards

llm-d provides pre-built Grafana dashboards for common monitoring scenarios.

> [!NOTE]
> On GKE, out-of-the-box Cloud Monitoring dashboards are available without installing Grafana; see [GKE Monitoring & Telemetry](../../infrastructure/providers/gke/README.md#monitoring--telemetry). You can also connect Grafana to GMP using the [GMP Grafana integration guide](https://docs.cloud.google.com/stackdriver/docs/managed-prometheus/query#ui-grafana) to use the Grafana dashboards below.

## Access Grafana

> [!NOTE]
> The commands below use namespace and service names from the bundled install script. If you use an existing Prometheus or Grafana instance, adjust the namespace and service names accordingly.

```bash
kubectl port-forward -n llm-d-monitoring svc/llmd-grafana 3000:80
# Open http://localhost:3000
# Default login: admin / admin
```

## Import Dashboards

Load all llm-d dashboards into Grafana:

```bash
./guides/recipes/observability/load-llm-d-dashboards.sh
```

Verify dashboards were imported:

```bash
kubectl get configmaps -n llm-d-monitoring -l grafana_dashboard=1
```

Expected output:

```text
NAME                                              DATA   AGE
llm-d-vllm-overview                               1      30s
llm-d-sglang-overview                             1      30s
llm-d-failure-saturation-dashboard                1      30s
llm-d-diagnostic-drilldown-dashboard              1      30s
llm-d-router                                      1      30s
llm-d-router-fairness-ids                         1      30s
llm-d-router-fairness-id-requests                 1      30s
llm-d-single-model-overview                       1      30s
llm-d-performance-kv-cache                        1      30s
llm-d-kv-cache-index                              1      30s
llm-d-pd-coordinator-metrics                      1      30s
llm-d-coordinator                                 1      30s
llm-d-batch-gateway-apiserver                     1      30s
llm-d-batch-gateway-processor                     1      30s
llm-d-batch-gateway-gc                            1      30s
llm-d-async-processor                             1      30s
llm-d-tpu-overview                                1      30s
```

Or import individual dashboard JSON files manually from `guides/recipes/observability/grafana/dashboards/`:

| Dashboard | What it shows |
| ----------- | -------------- |
| `llm-d-vllm-overview.json` | General vLLM metrics overview |
| `llm-d-sglang-overview.json` | General SGLang metrics overview |
| `llm-d-tpu-overview.json` | GKE TPU exporter health and hardware metrics; see the [TPU recipe](../../../guides/recipes/observability/tpu/) |
| `llm-d-failure-saturation-dashboard.json` | Failure and saturation indicators |
| `llm-d-diagnostic-drilldown-dashboard.json` | Detailed diagnostic metrics for troubleshooting |
| `llm-d-performance-kv-cache.json` | Performance metrics including KV cache utilization |
| `llm-d-kv-cache-index.json` | KV-cache index throughput, hit rate, lookup and tokenization latency, and KV-events subscriber health for precise prefix-cache routing |
| `llm-d-pd-coordinator-metrics.json` | Prefill/decode disaggregation metrics |
| `llm-d-coordinator.json` | llm-d Coordinator component metrics (`llm_d_coordinator_*`): request rates, error ratio, step errors, upstream calls, execution paths, and request latency |
| `llm-d-router.json` | llm-d Router (EPP) metrics: inference pool, inference objective, and flow control |
| `llm-d-router-fairness-ids.json` | One row per router (EPP) fairness ID, a tenant or a session: requests, TTFT, prompt, uncached and cached tokens, and errors |
| `llm-d-router-fairness-id-requests.json` | The requests of one router (EPP) fairness ID from Tempo traces: where each request's time went, and its status, pod, prefix-cache affinity decision, TTFT, e2e latency and tokens, the prefill pod with the P/D sidecar, and a link to its trace |
| `llm-d-single-model-overview.json` | One llm-d deployment on one page, picked by namespace: router latency and flow control, vLLM load, latency and throughput, prefix reuse, balance across pods, GPUs, speculative decoding, the KV offload tier, and the router's prefix index |
| `llm-d-batch-gateway-apiserver.json` | Batch Gateway API server request rate, latency, and in-flight requests |
| `llm-d-batch-gateway-processor.json` | Batch Gateway job throughput, queue wait, worker saturation, and token usage |
| `llm-d-batch-gateway-gc.json` | Batch Gateway GC reconciler cycles, orphan recovery, and errors |
| `llm-d-async-processor.json` | Async Processor request rate and outcomes, inference latency and queue residence time, deadline proximity, broker backlog and in-process queue depth per queue, plus dispatch budget, gate decisions, in-flight requests against the worker limit, and what metric gates last read |

The three Batch Gateway dashboards are only useful if you deployed the [Batch Gateway guide](../../../guides/batch-serving/batch-gateway/README.md), and the Async Processor dashboard only if you deployed the [asynchronous processing guide](../../../guides/batch-serving/asynchronous-processing/README.md) with the chart's `ap.podMonitor.enabled=true`; each has a `namespace` variable to select the namespace it runs in.

In the Router Fairness IDs dashboard, a row is whatever sets the fairness ID: a tenant or a session from the `x-llm-d-inference-fairness-id` header, a session from the `agent-identity` or `agent-lineage` plugin, or `<tenant>/<session>` with `requestHandler.composeFairnessIDs`. Requests without a fairness ID share the row `default-flow`, and requests over the EPP flag `--fairness-id-metric-label-limit` (default 1000) share the row `other`. The cached token columns need the model server to report cached tokens (vLLM `--enable-prompt-tokens-details`).

The Router Fairness ID Requests dashboard opens from a fairness ID in the Router Fairness IDs dashboard. It reads the Tempo data source (uid `tempo`) that `install-prometheus-grafana.sh` adds when Tempo runs next to Jaeger (see [Trace Requests](./tracing.md)), so it needs router (EPP) tracing, and model server tracing for the vLLM parts of each bar. Its table and bars were tested with Grafana 12.1 and show an error with Grafana 11.1, which `install-prometheus-grafana.sh` can install when the cluster runs a Prometheus operator older than v0.77 or of unknown version; the boxes work with both.

In the Router Fairness ID Requests dashboard, a row is one request, and one turn when the fairness ID is a session ID. With the coordinator, a row is one client request, which is up to three router requests: the conditional-decode probe, prefill and decode. Without a vLLM span, the time after router scheduling, and after the sidecar's prefill when the P/D sidecar runs it before decode, is one grey part of the bar.

The Cache affinity column is the decision of the prefix-cache-affinity filter, the only filter that records one; it is not shown when no request in the time range has a decision. TTFT, the token columns and the cached tokens come from the `llm_d.epp.ttft_ms` and `gen_ai.usage.*` attributes of the router request that answered. E2E latency and TTFT start when the coordinator receives the request, or the router when there is no coordinator.

The boxes at the top of the Router Fairness ID Requests dashboard compare the router's request count in the time range with the traced router requests. The router counts only the requests it sent to a pod, so both numbers leave out the requests it rejected and the coordinator's probes it answered itself (HTTP 204, or 412 with older routers). Traces are missing when sampling dropped them, and a search returns at most 1000 traces, so a shorter time range shows all of them.

With the coordinator, the Path column is `fast` when the decode pod answered the probe and `full` when the prefill step ran first. The bar adds the coordinator's own time and its calls through the gateway, the probe when the router answered it itself, and the prefill step as Remote prefill; the other parts come from the router request that answered.

The coordinator's encode step is not supported; the box **Rows with more than one router request** counts those rows, and rows whose trace holds several client requests. With encode disaggregation through the sidecar (multimodal), the vLLM parts of a bar can come from an encode pod.

The Status column is `ok` when the router recorded no error in its requests of the row, and otherwise shows the router's error. The router records no error for a request the client cancelled after routing or a response stream cut off before its end. A client that leaves while its request is queued gets the error `ServiceUnavailable`, and an error status on the response from the model server or the gateway gets `ModelServerError` or `ModelServerClientError`. An error of the coordinator itself is in the trace and not in the Status column.

With P/D, through the sidecar or the coordinator, Pod is the decode pod, and the decode pod's vLLM queue part also includes the wait for the KV cache from the prefill pod. The Prefill pod and Prefill cache affinity columns come from the router's profile named `prefill` with the sidecar, and from the coordinator's prefill step. The sidecar's prefill is the Remote prefill part of the bar when the sidecar runs it before decode.

The Single Model Overview dashboard reads one deployment: its `namespace` variable picks the namespace that holds the router (EPP) and the vLLM pods, and every panel is limited to it. With several EPPs in that namespace, as in the three-EPP layout of the [coordinator guide](../../../guides/coord-disaggregation/README.md), the **EPP scrape job** variable picks which ones the router panels read. The `cluster` variable only matters when the datasource holds several clusters under a `cluster` label.

Its rows follow the features in use and stay empty without them: flow control, speculative decoding, the KV offload tier, and the precise prefix-cache index. Container Restarts needs kube-state-metrics, and Pod CPU and Pod Memory need the kubelet's cAdvisor metrics.

Its GPU panels need the [NVIDIA DCGM exporter](https://github.com/NVIDIA/dcgm-exporter), with its pod attribution either as `namespace` and `pod` or as `exported_namespace` and `exported_pod`. They read `DCGM_FI_DEV_GPU_UTIL`, `DCGM_FI_DEV_POWER_USAGE`, `DCGM_FI_PROF_DRAM_ACTIVE`, `DCGM_FI_DEV_XID_ERRORS` and `DCGM_FI_DEV_PCIE_REPLAY_COUNTER`, the default names of dcgm-exporter up to 4.8.4; from 4.9.0 the exporter's default list exports these fields under other names, with GPU utilization as a 0 to 1 ratio, so the GPU panels stay empty with that list.

The KV-Cache Index dashboard is only populated when the router runs the `precise-prefix-cache-producer`, as in the [precise prefix cache routing guide](../../../guides/precise-prefix-cache-routing/README.md). The series are listed under [KV-Cache Index & Events](./router-metrics.md#kv-cache-index--events-precise-prefix-cache).

The dashboard's index panels also need `indexerConfig.kvBlockIndexConfig.enableMetrics: true` on that producer. The precise guide sets it; the [P2P KV-cache sharing](../../../guides/p2p-kv-cache-sharing/README.md) and [GLM-5.2](../../../guides/models/glm-5-2/README.md) router values do not, so add it there to use those panels. Without it the index counters stay at zero and the ratio panels show no data, while the KV-events and render panels still report.

A few of its panels need more than the router's own metrics: EPP Restarts needs kube-state-metrics, and the model servers' hit-rate line needs the vLLM model servers to be scraped (see [Collect Metrics](./metrics.md)). The memory and goroutine panels use the EPP's standard Go process metrics.

For the metrics behind these panels, see [Model Server Metrics](./model-server-metrics.md), [Router (EPP) Metrics](./router-metrics.md), [Batch Gateway Metrics](./batch-gateway-metrics.md), [Async Processor metrics](https://github.com/llm-d/llm-d-async/blob/main/README.md#prometheus-metrics), and [Track Inference Cost](./inference-cost.md).

## Troubleshooting

### Grafana dashboards show "No data"

1. Verify the Grafana datasource points to the correct Prometheus URL
2. Check that metrics are flowing in Prometheus first (use the Prometheus UI)
3. If using TLS, ensure the Grafana datasource is configured for HTTPS with the correct CA certificate

If only **Scheduler Health** is empty, set **EPP scrape job** in the Failure & Saturation dashboard to a regex that matches your Prometheus `job` label. The default matches job names such as `gaie-optimized-baseline-epp` and `llm-d-epp`.
For a setup with no `namespace` label on the EPP target, select **All** for `namespace` when the selector is populated.
