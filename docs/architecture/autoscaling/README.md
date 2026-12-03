# Autoscaling

With autoscaling, model servers are added or removed automatically to keep
serving capacity aligned with inference demand. llm-d scales on signals emitted
by the Endpoint Picker (EPP) — queued requests, active concurrency, token
backlog, or estimated latency against an SLO — because accelerator utilization
is an unreliable proxy for LLM load: GPU utilization can sit near 100% during
active batching whether the server is lightly loaded or saturated.

## KEDA + EPP Metrics (Recommended)

KEDA's Prometheus scaler reads EPP metrics, evaluates them into a scaler value,
and creates and owns the HPA that scales model server replicas. There is no
custom controller and no Prometheus Adapter in the loop.

See [KEDA with EPP Metrics](./keda-epp.md) for the pipeline, the metric
isolation rules, ownership semantics, scale-to-zero, and limitations.

Five signals share that pipeline, each with its own deployable guide:

| Signal | Scales on | Guide |
| --- | --- | --- |
| **Queue depth** | Absolute per-replica queued-request and running-request targets | [keda-epp (`SIGNAL=queue`)](../../../guides/workload-autoscaling/keda-epp/README.md) |
| **Pool saturation** | A normalized saturation ratio (0.0–1.0+), more portable across hardware | [keda-epp (`SIGNAL=saturation`)](../../../guides/workload-autoscaling/keda-epp/README.md) |
| **Token backlog** | Seconds of prefill queue wait plus KV cache occupancy — for widely varying prompt sizes | [keda-epp-token-aware](../../../guides/workload-autoscaling/keda-epp-token-aware/README.md) |
| **Uncached concurrency** | Prefill on offered uncached prompt tokens per second, decode on requests in progress — for P/D deployments with prefix caching | [keda-epp-uncached-concurrency](../../../guides/workload-autoscaling/keda-epp-uncached-concurrency/README.md) |
| **Estimated latency** | Predicted (or measured) TTFT/TPOT against latency SLOs | [slo-aware](../../../guides/workload-autoscaling/slo-aware/README.md) |

The latency-driven variant is the one design worth reading separately: it
collapses its triggers into a single formula whose output is the desired replica
count. See
[SLO-Aware Autoscaling with KEDA — the control law](./slo-aware-keda.md) for the
derivation, and the
[SLO-aware autoscaling guide](../../../guides/workload-autoscaling/slo-aware/README.md)
for the deployable setup.
