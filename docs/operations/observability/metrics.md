# Collect Metrics

This page covers how to scrape metrics from an llm-d deployment into Prometheus and query them. For monitoring stack setup, see [Set Up the Monitoring Stack](./setup.md).

> [!NOTE]
> Commands in this page use `${NAMESPACE}` for the namespace where your llm-d workload runs. Set it before following along:
>
> ```bash
> export NAMESPACE=<your-llm-d-namespace>
> ```

## Prerequisites

- A running llm-d deployment with an InferencePool and model servers — see the [quickstart](../../getting-started/quickstart.md) if needed
- A monitoring stack configured — see [Set Up the Monitoring Stack](./setup.md)

> [!NOTE]
> TPU hardware metrics require the [GKE TPU monitoring recipe](../../../guides/recipes/observability/tpu/), which scrapes the GKE device-plugin exporter rather than the model server.
> [Monitor GKE TPUs](./tpu.md) documents metric names, units, labels, and environment checks. Metric availability depends on the GKE runtime and TPU type; the vLLM image version alone does not determine that interface.

## Step 1: Scrape Model Server Metrics

Model server metrics are enabled by default on port `8000` (at `/metrics` for **vLLM** and **SGLang**, and at `/prometheus/metrics` for **TensorRT-LLM**).

<!-- tabs:start group=monitoring -->
<details open>
<summary><b>OSS Prometheus / OpenShift</b></summary>

Apply the Kustomize monitoring component to create `PodMonitor` (`monitoring.coreos.com/v1`) resources for `/metrics` (vLLM and SGLang):

```bash
kubectl apply -n ${NAMESPACE} -k guides/recipes/modelserver/components/monitoring
```

Or include the monitoring component directly in your `kustomization.yaml`:

```yaml
components:
  - ../../../recipes/modelserver/components/monitoring       # decode PodMonitor
  # - ../../../recipes/modelserver/components/monitoring-pd  # add for prefill/decode disaggregation
  # - ../../../recipes/modelserver/components/monitoring-epd # add for encode disaggregation (E/PD, E/P/D)
```

See [`guides/recipes/modelserver/components/monitoring/`](../../../guides/recipes/modelserver/components/monitoring/) for details (for TensorRT-LLM, set `path: /prometheus/metrics` on the `PodMonitor` endpoint).

Verify the `PodMonitor` resources exist:

```bash
kubectl get podmonitors -n ${NAMESPACE}
```

Expected output (`prefill` also appears when `monitoring-pd` is applied, and `encode` when `monitoring-epd` is applied):

```text
NAME                    AGE
decode                  5m
```

### Group P/D model server metrics by deployment profile

To compare model server metrics across Prefill/Decode (P/D) layouts, give the
Prefill and Decode Pods in each deployment the same `serving_profile` label.
Use a stable value such as `2p4d` or `4p8d`. `PodMonitor.spec.podTargetLabels`
copies the label from each Pod onto the samples Prometheus collects. The
label describes the declared layout. Check Kubernetes workload status for
live replica counts.

For the [AWS GPU vLLM P/D overlay](../../../guides/pd-disaggregation/modelserver/gpu/vllm/aws/),
create `guides/pd-disaggregation/profile-example/kustomization.yaml` with the
following content. The example labels the overlay's one-Prefill, one-Decode
layout `1p1d`. It uses the DisaggregatedSet schema to patch the two Pod templates
by role name.

```yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - ../modelserver/gpu/vllm/aws
components:
  - ../../recipes/modelserver/components/disaggregatedset-schema
  - ../../recipes/modelserver/components/monitoring-pd
patches:
  - patch: |-
      apiVersion: disaggregatedset.x-k8s.io/v1
      kind: DisaggregatedSet
      metadata:
        name: pd-disagg-vllm
      spec:
        roles:
          - name: decode
            spec:
              leaderWorkerTemplate:
                workerTemplate:
                  metadata:
                    labels:
                      serving_profile: 1p1d
          - name: prefill
            spec:
              leaderWorkerTemplate:
                workerTemplate:
                  metadata:
                    labels:
                      serving_profile: 1p1d
  - target:
      group: monitoring.coreos.com
      version: v1
      kind: PodMonitor
      name: prefill|decode
    patch: |-
      - op: add
        path: /spec/podTargetLabels
        value: [serving_profile]
```

Use this overlay in place of the guide's model server and model server
monitoring overlays. It deploys the labeled model servers and configures both
PodMonitors.

```bash
kubectl apply -n "${NAMESPACE}" -k guides/pd-disaggregation/profile-example
```

After sending inference traffic, query the output token rate on Decode Pods.
Replace `llm-d` in both label matchers and `openai/gpt-oss-120b` with your
namespace and served model name, respectively. The query returns one series per
profile with samples in the selected time range.

```promql
sum by (serving_profile) (
  rate(vllm:generation_tokens_total{
    namespace="llm-d",
    job="llm-d/decode",
    model_name="openai/gpt-oss-120b",
    serving_profile!=""
  }[5m])
)
```

</details>
<details>
<summary><b>GKE (Managed Prometheus)</b></summary>

When [GKE automatic application monitoring](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/configure-automatic-application-monitoring) is enabled (`--auto-monitoring-scope=ALL`; see [GKE Monitoring & Telemetry](../../infrastructure/providers/gke/README.md#monitoring--telemetry)), GKE automatically detects **vLLM** and **SGLang** model server workloads and provisions `PodMonitoring` (`monitoring.googleapis.com/v1`) resources labeled `source: gke-auto-monitoring` in your workload namespace.
You do **not** need to manually create `PodMonitor` resources or apply the Kustomize monitoring component for vLLM or SGLang.

Verify the auto-generated `PodMonitoring` resource in your namespace:

```bash
kubectl get podmonitoring -n ${NAMESPACE} -l source=gke-auto-monitoring
```

Expected output:

```text
NAME                                                                     AGE
gke-ac-9b1b9035d7cd5d78ca0d37904b667bddb67b31c156d4822687e8c3e1725f0947   1m
```

For **TensorRT-LLM** (`trtllm-serve`), which exposes Prometheus metrics at `/prometheus/metrics` rather than `/metrics`, apply a `PodMonitoring` resource targeting `/prometheus/metrics`:

```yaml
apiVersion: monitoring.googleapis.com/v1
kind: PodMonitoring
metadata:
  name: trtllm-decode
  namespace: ${NAMESPACE}
spec:
  selector:
    matchLabels:
      llm-d.ai/guide: optimized-baseline
      llm-d.ai/role: decode
  endpoints:
    - port: modelserver
      path: /prometheus/metrics
      interval: 15s
```

</details>
<!-- tabs:end -->

## Step 2: Scrape EPP Metrics

The router Helm chart configures EPP metrics scraping via a monitoring values file (see [Router Recipes — Enable Prometheus Monitoring](../../../guides/recipes/router/README.md#enable-prometheus-monitoring-optional)):

<!-- tabs:start group=monitoring -->
<details open>
<summary><b>OSS Prometheus / OpenShift</b></summary>

Layer [`guides/recipes/router/features/monitoring.values.yaml`](../../../guides/recipes/router/features/monitoring.values.yaml) when installing or upgrading the router Helm chart to create a `ServiceMonitor` (`monitoring.coreos.com/v1`) for the EPP.

Verify the `ServiceMonitor` exists:

```bash
kubectl get servicemonitors -n ${NAMESPACE}
```

Expected output:

```text
NAME                    AGE
epp-servicemonitor      5m
```

</details>
<details>
<summary><b>GKE (Managed Prometheus)</b></summary>

GKE automatic application monitoring creates `PodMonitoring` resources for model servers (`vLLM` and `SGLang`), not for the EPP deployment (`*-epp`).
Layer [`guides/recipes/router/features/monitoring-gke.values.yaml`](../../../guides/recipes/router/features/monitoring-gke.values.yaml) when installing or upgrading the router Helm chart (add `--set router.monitoring.provider.gmp.autopilot=true` on GKE Autopilot) so the chart creates an authenticated `PodMonitoring` (`monitoring.googleapis.com/v1`) for the EPP (`:9090/metrics`), along with the metrics-reader `ServiceAccount`, token `Secret`, and RBAC bindings for `gmp-system`.

Verify the EPP `PodMonitoring` resource exists:

```bash
kubectl get podmonitoring -n ${NAMESPACE}
```

Expected output:

```text
NAME                 AGE
optimized-baseline   1m
```

</details>
<!-- tabs:end -->

### Metrics port authentication and pprof

`--metrics-endpoint-auth` defaults to `true` and wraps the metrics endpoint in
`WithAuthenticationAndAuthorization`, so a scraper must present a credential the
Kubernetes API server accepts. That filter is installed only when the EPP runs
against an API server, and
[`monitoring.values.yaml`](../../../guides/recipes/router/features/monitoring.values.yaml)
sets `router.monitoring.prometheus.auth.enabled: false`, which passes
`--metrics-endpoint-auth=false`, so layering it in Step 2 turns the filter off as
well. Under file discovery the metrics port is a plain `http.ServeMux` bound to
every interface with no authentication and no TLS, whatever
`--metrics-endpoint-auth` is set to. Restrict reachability at the network layer
in both cases.

`--enable-pprof` defaults to `true` and mounts the Go profiling handlers on the
same port: `/debug/pprof/` and its `cmdline`, `profile`, `symbol`, `trace`,
`heap`, `goroutine`, `allocs`, `threadcreate`, `block`, and `mutex` endpoints.
`/debug/pprof/heap` returns a dump of the process heap and `/debug/pprof/cmdline`
returns the EPP's full argument list; `/debug/pprof/profile` and
`/debug/pprof/trace` sample for 30 seconds per request. Those handlers sit behind
the same filter as `/metrics` on Kubernetes and behind nothing under file
discovery. Pass `--enable-pprof=false` outside development.

## Step 3: Scrape Coordinator Metrics

The coordinator serves `llm_d_coordinator_*` metrics on its own listener, separate from the serving port (`server.listen_addr`, default `:8080`). The metrics listener is configured by `server.metrics_port` in the coordinator config file: it defaults to `9090`, serves `/metrics` over plain HTTP unless `server.metrics_cert_dir` enables TLS on it, and is disabled when `server.metrics_port` is non-positive.

The `PodMonitor` and `PodMonitoring` examples below select the coordinator pods by label and scrape the named container port `metrics`. The [coordinator disaggregation](../../../guides/coord-disaggregation/README.md) and [multitenant](../../../guides/batch-serving/asynchronous-processing/multitenant/README.md) guides already declare that port and ship both resources,
so apply the guide's own monitoring resources instead of the examples here: `coordinator/monitoring` for coord-disaggregation and `manifests/monitoring` for multitenant. On GKE, apply `coordinator/monitoring/gmp-podmonitoring.yaml` for coord-disaggregation and `manifests/gmp-podmonitoring.yaml` for multitenant. If your own coordinator Deployment only declares the serving port, add the metrics port first:

```yaml
ports:
  - name: metrics
    containerPort: 9090
    protocol: TCP
```

<!-- tabs:start group=monitoring -->
<details open>
<summary><b>OSS Prometheus / OpenShift</b></summary>

Create a `PodMonitor` (`monitoring.coreos.com/v1`) for the coordinator:

```yaml
apiVersion: monitoring.coreos.com/v1
kind: PodMonitor
metadata:
  name: llm-d-coordinator
  namespace: ${NAMESPACE}
  labels:
    app: llm-d-coordinator
spec:
  selector:
    matchLabels:
      app: llm-d-coordinator
  podMetricsEndpoints:
    - port: metrics
      path: /metrics
      interval: 30s
```

Apply it and verify the resource exists:

```bash
kubectl apply -n ${NAMESPACE} -f coordinator-podmonitor.yaml
kubectl get podmonitors -n ${NAMESPACE}
```

</details>
<details>
<summary><b>GKE (Managed Prometheus)</b></summary>

GKE automatic application monitoring does not create a `PodMonitoring` for the coordinator. Create one (`monitoring.googleapis.com/v1`) so Managed Service for Prometheus collects the coordinator metrics:

```yaml
apiVersion: monitoring.googleapis.com/v1
kind: PodMonitoring
metadata:
  name: llm-d-coordinator
  namespace: ${NAMESPACE}
  labels:
    app: llm-d-coordinator
spec:
  selector:
    matchLabels:
      app: llm-d-coordinator
  endpoints:
    - port: metrics
      path: /metrics
      interval: 30s
```

Apply it and verify the resource exists:

```bash
kubectl apply -n ${NAMESPACE} -f coordinator-podmonitoring.yaml
kubectl get podmonitoring -n ${NAMESPACE}
```

</details>
<!-- tabs:end -->

Confirm the target is `UP` in Prometheus, then send a request and query `llm_d_coordinator_request_total` to check that series are arriving. The request counters only appear after the coordinator handles traffic. See [Coordinator Metrics](./router-metrics.md#coordinator-metrics) for the available metric names.

## Step 4: Scrape Disaggregation Sidecar Metrics

The disaggregation sidecar exports `llm_d_disagg_sidecar_*` and `moriio_dns_*` metrics at `/metrics`, but its metrics listener is **disabled by default**. Enable it with `--metrics-port` on the `routing-proxy` container. Use port `9095` and the port name `sc-metrics`, the values the Wide-EP AMD overlay uses:

```yaml
- name: routing-proxy
  args:
    - --port=8000
    - --metrics-port=9095
  ports:
    - name: sc-metrics
      containerPort: 9095
      protocol: TCP
```

`--metrics-port` is independent of the proxy serving port (`--port`) and of `--secure-serving`; `0` disables the endpoint. The metrics listener serves plain HTTP unless `--metrics-cert-dir` is set.

> [!NOTE]
> The Wide-EP AMD overlay enables the listener at `--metrics-port=9095` with the port name `sc-metrics` in [`guides/wide-ep/modelserver/amd/vllm/base/disaggregatedset.yaml`](../../../guides/wide-ep/modelserver/amd/vllm/base/disaggregatedset.yaml). Keep those values so the scrape resources below match that overlay's pods. The other P/D guides do not set `--metrics-port` yet, so add the flag and a matching named port before creating the scrape resource below.

The sidecar runs next to the model server in the same pod, so select the pod by its shared label and scrape only the named sidecar metrics port:

<!-- tabs:start group=monitoring -->
<details open>
<summary><b>OSS Prometheus / OpenShift</b></summary>

```yaml
apiVersion: monitoring.coreos.com/v1
kind: PodMonitor
metadata:
  name: llm-d-disagg-sidecar
  namespace: ${NAMESPACE}
  labels:
    app: llm-d-disagg-sidecar
spec:
  selector:
    matchLabels:
      llm-d.ai/inference-serving: "true"
  podMetricsEndpoints:
    - port: sc-metrics
      path: /metrics
      interval: 30s
```

Apply it and verify the resource exists:

```bash
kubectl apply -n ${NAMESPACE} -f sidecar-podmonitor.yaml
kubectl get podmonitors -n ${NAMESPACE}
```

</details>
<details>
<summary><b>GKE (Managed Prometheus)</b></summary>

```yaml
apiVersion: monitoring.googleapis.com/v1
kind: PodMonitoring
metadata:
  name: llm-d-disagg-sidecar
  namespace: ${NAMESPACE}
  labels:
    app: llm-d-disagg-sidecar
spec:
  selector:
    matchLabels:
      llm-d.ai/inference-serving: "true"
  endpoints:
    - port: sc-metrics
      path: /metrics
      interval: 30s
```

Apply it and verify the resource exists:

```bash
kubectl apply -n ${NAMESPACE} -f sidecar-podmonitoring.yaml
kubectl get podmonitoring -n ${NAMESPACE}
```

</details>
<!-- tabs:end -->

The `llm_d_disagg_sidecar_requests_total` counter only appears after the sidecar handles traffic; after a request, query it to confirm series are arriving. See [Disaggregation Sidecar Metrics](./router-metrics.md#disaggregation-sidecar--mori-io-dns) for the available metric names.

## Step 5: Query Metrics in Prometheus

<!-- tabs:start group=monitoring -->
<details open>
<summary><b>OSS Prometheus / OpenShift</b></summary>

Port-forward the Prometheus service:

```bash
kubectl port-forward -n llm-d-monitoring svc/llmd-kube-prometheus-stack-prometheus 9090:9090
# Open http://localhost:9090 (or https://localhost:9090 if TLS is enabled)
```

To visualize these metrics in Grafana, see [Use Grafana Dashboards](./dashboards.md).

</details>
<details>
<summary><b>GKE (Managed Prometheus)</b></summary>

Open [Metrics Explorer](https://console.cloud.google.com/monitoring/metrics-explorer) in the Google Cloud console (select **PromQL** mode to run Prometheus queries) or view the out-of-the-box Cloud Monitoring dashboards described in [GKE Monitoring & Telemetry](../../infrastructure/providers/gke/README.md#monitoring--telemetry).

</details>
<!-- tabs:end -->

## Metric Reference

| Page | Covers |
| --- | --- |
| [Model Server Metrics](./model-server-metrics.md) | vLLM (including NIXL KV transfer and KV offloading) and SGLang (including HiCache) |
| [Router (EPP) Metrics](./router-metrics.md) | Requests and latency, inference pool, scheduler and plugins, flow control, prefix and multimodal cache, predicted latency |
| [Coordinator Metrics](./router-metrics.md#coordinator-metrics) | Requests, errors and latency, per-step timings, and upstream calls |
| [Disaggregation Sidecar Metrics](./router-metrics.md#disaggregation-sidecar--mori-io-dns) | Requests, disaggregation stage durations and errors, and MoRI-IO DNS resolution |
| [Batch Gateway Metrics](./batch-gateway-metrics.md) | Batch Gateway API server, processor, and GC reconciler |
| [Track Inference Cost](./inference-cost.md) | Per-model hourly cost and cost per million tokens via OpenCost |

For ready-to-run queries, see the [PromQL Query Reference](./promql.md).

## Troubleshooting

### Metrics not appearing in Prometheus

1. Check that scraping resources exist:
   - **OSS Prometheus / OpenShift:** `kubectl get podmonitors,servicemonitors -n ${NAMESPACE}`
   - **GKE (Managed Prometheus):** `kubectl get podmonitoring -n ${NAMESPACE}`

2. Verify the collector is scraping the targets. On the OSS Prometheus UI (`http://localhost:9090/targets`), check that model server, EPP, and coordinator targets show `UP`. On GKE, verify that the `PodMonitoring` status reports `ConfigurationCreateSuccess=True`.

3. Confirm pods expose metrics:

   ```bash
   MODEL_POD=$(kubectl get pods -n ${NAMESPACE} -l llm-d.ai/role=decode -o jsonpath='{.items[0].metadata.name}')
   kubectl port-forward -n ${NAMESPACE} ${MODEL_POD} 8000:8000
   curl http://localhost:8000/metrics | head -20
   ```

For Prometheus TLS and installation issues, see the [setup troubleshooting](./setup.md#troubleshooting).
