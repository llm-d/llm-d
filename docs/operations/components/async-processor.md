# Async Processor Operations

This guide covers operational best practices, scaling behavior, and container sizing recommendations for the [Async Processor](https://github.com/llm-d/llm-d-async).

The Async Processor is a **lightweight dispatch agent**, not an inference engine. It pulls requests from a message queue (Redis or GCP Pub/Sub), passes them through dispatch gates, and forwards them to the llm-d Router over HTTP. Because the heavy lifting (token generation) happens on the model servers, the processor is almost entirely **I/O-bound**: each worker spends the vast majority of its lifetime blocked on a long-running HTTP call to the Router. This shapes every sizing decision below — the container is small, and the constraint is concurrency and payload buffering, not compute.

> [!NOTE]
> The **concurrency** guidance in [§2](#2-choosing-concurrency-the-most-important-sizing-decision) is backed by the measured sweep in that section. The **CPU/memory** figures in [§3](#3-container-resource-sizing) are architecture-derived starting points — validate them against your own workload and prefer your own measurements where you have them.

---

## 1. Throughput Model

Understanding how the processor scales is a prerequisite to sizing it.

- **Workers are the unit of in-flight concurrency.** Each worker pulls one request, dispatches it, and blocks until the Router returns a result (or the deadline expires). The total number of requests the processor can have in flight at once is the sum of its worker counts.
- **Worker capacity does not determine throughput on its own.** Inference-server capacity, the Router, queue transport, and [dispatch gates](../../architecture/batch/async-processor.md#dispatch-gates) can each limit dispatch rate. Adding workers beyond the capacity of the rest of the path does not guarantee more throughput.
- **Replica capacity is additive for supported transports.** With Redis Sorted Set, running N replicas against the same queue gives `total worker capacity = replicas × workers-per-replica`. This is a concurrency ceiling, not a promise of linear throughput: the inference pool, Router, queue, and dispatch gates can become the bottleneck first. Transport and gate support differs; use the [multi-replica support matrix](https://github.com/llm-d/llm-d-async/blob/main/docs/guides/multi-replica.md) before scaling out.

### Concurrency Configuration

In the helm chart, concurrency is controlled by `ap.concurrency` (default `64`), or per-pool via `ap.workerPools` when you need independent parallelism for different queues/topics:

```yaml
ap:
  concurrency: 64       # global worker count (default)
  # OR, for per-queue control:
  workerPools:
    - id: "high-priority"
      workers: 16
    - id: "bulk"
      workers: 8
```

When `workerPools` is set, the per-pool `workers` value overrides the global `concurrency` for that pool. Total in-flight concurrency for the replica is the sum of all pool worker counts.

---

## 2. Choosing Concurrency (the most important sizing decision)

Concurrency is the single highest-impact knob. The default of `64` is a sane starting point — enough to keep a modest pool busy — but it is **not** automatically right for yours: a single large GPU still has headroom above it, and high-throughput or long-output workloads need considerably more. The sizing rule is Little's Law:

```text
required_workers ≈ target_throughput (req/s) × avg_request_latency (s)
```

Because LLM requests are slow (seconds to minutes end-to-end), the latency multiplier is large: with a 2 s average request, `concurrency: 64` caps you at `64 / 2 = 32 req/s`, no matter how much GPU sits behind the Router (the old default of `8` capped you at just `4 req/s`).

### Measured sweep

We ran a closed-loop sweep (each worker holds one in-flight request for its full duration, approximating Async Processor worker concurrency) against a live llm-d stack: **Llama-3.1-8B on vLLM (`--max-num-seq 1024`), a single H100-80GB**, ~256-token outputs, dispatched through the inference gateway + EPP. Throughput and vLLM KV-cache utilization vs. concurrency:

| Concurrency | Throughput (req/s) | Mean latency (s) | GPU KV used | Notes |
| :--- | :--- | :--- | :--- | :--- |
| 8 | 4.2 | 1.9 | <1% | old default — GPU essentially idle |
| 32 | 14.7 | 2.2 | 3% | |
| **64 (default)** | **24.1** | 2.6 | 5% | current default |
| 128 | 35.8 | 3.6 | 12% | approaching saturation |
| 192 | 40.4 | 4.7 | 16% | **knee — best throughput/latency** |
| 256 | 44.3 | 5.8 | 20% | past knee, latency climbing |
| 512 | 61.4 | 9.7 | 51% | unstable: errors in repeated runs |

Takeaways:

- **The `64` default reaches ~60% of peak throughput.** At `concurrency: 64` this H100 sustains ~24 req/s (KV 5%) — a solid start, but still short of the ~40 req/s at the knee. The old default of `8` managed only ~4 req/s (KV <1%), roughly **10× below** the knee.
- **The knee for this backend is ~128–192 — about 2–3× the `64` default.** Beyond it, latency rises faster than throughput (256→512 doubled latency for ~40% more throughput).
- **Little's Law held exactly.** In-flight requests (`throughput × latency`) matched the worker count at every stable point — workers are never idle in the closed loop, so concurrency directly sets the load on the backend.
- **This test path became unstable at high concurrency.** Errors recurred at 512 workers in repeated runs. The sweep does not isolate the cause or establish a portable per-replica limit. Measure the stable concurrency range of your own end-to-end path before increasing worker counts or adding replicas (see [§4](#4-horizontal-scaling)).

### Applying it

1. Estimate (or measure) your workload's average end-to-end request latency `W` at the Router.
2. Set `concurrency ≈ ceil(target_throughput × W × 1.3)` (the 1.3 is headroom).
3. Choose a per-replica concurrency that your end-to-end path handles reliably (the sweep above found its throughput/latency knee around 128–192). For supported multi-replica configurations, divide the required worker capacity across replicas and validate aggregate throughput and gate behavior under load.
4. **Account for gate placement when sizing workers and memory.** A pre-claim saturation gate can leave refused requests pending in the broker; gates evaluated after dequeue or configured to wait can retain requests in the processor. Measure both in-flight work and process-local waiting or buffered requests under load.

Quick anchor (derived from the sweep, ~256-token outputs):

| Scenario | Target tput | ~Latency | Suggested concurrency | Topology |
| :--- | :--- | :--- | :--- | :--- |
| Single small GPU (dev) | ~30 req/s | ~3–5 s | **128** | 1 replica |
| Saturate 1× H100 (8B) | ~40 req/s | ~5 s | **~192** | 1 replica |
| Larger fleet | measure aggregate | per workload | `tput × W × 1.3` total | N supported replicas, each measured under load |

> [!NOTE]
> For long-output workloads, `W` grows proportionally (a 5k-token completion is ~10–20× a 256-token one), so the required concurrency grows with it — long-output pipelines often need concurrency in the high hundreds to low thousands, split across replicas.

---

## 3. Container Resource Sizing

The chart's container defaults are deliberately conservative — suitable for the default `concurrency: 64` with small payloads:

```yaml
resources:
  requests:
    cpu: 100m
    memory: 256Mi
  limits:
    cpu: 500m
    memory: 512Mi
```

Scale these from the two variables that actually drive consumption: **worker concurrency** and **per-request payload size**.

### Memory Allocation

Memory is the dimension most likely to require tuning. Estimate it from the requests held locally and their payload sizes:

- **Per-request buffering can dominate.** In-flight workers buffer request and result payloads. Claimed, waiting, or merge-buffered requests can also retain request payloads. A conservative starting model is:

  ```text
  memory ≈ baseline (~128 MiB) + (peak process-local requests × peak payload size × buffering factor ~2)
  ```

  Count in-flight and locally waiting or buffered requests in the process-local peak. The factor accounts for simultaneous request and response buffers plus marshaling overhead; validate it against measured memory use.

- **Payload size and the number of locally held requests drive memory.** With no additional local waiters or buffers, `concurrency: 192` and ~16 KiB payloads account for `192 × 16 KiB × 2 ≈ 6 MiB` of payload memory. Large payloads change the estimate: at ~1 MiB per request and 256 active requests, the model gives `128 MiB + 256 × 1 MiB × 2 ≈ 640 MiB`. Add local waiters and buffers before choosing a limit, then measure it under load.

- **Broker backlog and process-local waiting are different memory costs.** Requests still pending in Redis or Pub/Sub do not occupy processor memory. Claimed requests, gate waiters, and requests buffered by a merge policy can occupy processor memory before downstream dispatch. Include those process-local requests when validating the memory estimate above.

### CPU Allocation

CPU consumption is low because workers are blocked on I/O most of the time. It scales with **dispatch rate**, not concurrency:

- **Per-dispatch cost** comes from JSON (de)serialization of request and result payloads, gate evaluation, and queue read/write. For typical agentic payloads, budget on the order of **0.5–1.0 vCPU per 100 dispatches/second**. Larger payloads raise the serialization cost proportionally.
- **Gate overhead.** The `prometheus-saturation`, `prometheus-budget` and `prometheus-query` gates query Prometheus when a worker evaluates them, with results shared for `ap.prometheusCacheTTL`; the cost is small, and a longer TTL reduces query frequency when many workers share a gate. The `constant` and `redis` gates add negligible CPU.
- **Redis Sorted Set polling.** With the Redis backend, `poll_interval_ms` (default `1000`) and `batch_size` (default `10`) in `ap.transportConfig` govern queue-read frequency. Aggressive (low-interval, small-batch) polling raises idle CPU and Redis load; tune `batch_size` up before lowering the interval.

### Sizing Reference (starting points)

Derived guidance for a single replica, by concurrency and payload profile. Treat as initial requests/limits to validate under load, not measured peaks.

| Workload profile | Concurrency | Payload (in/out) | CPU request | Memory request | Memory limit |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Default / light | 64 | small (≤4k/≤512) | 100m | 256Mi | 512Mi |
| Saturate 1 small GPU | 128–192 | small (≤4k/≤512) | 500m | 256Mi | 512Mi |
| Large agentic | 256 | large (100k/1k) | 1 | 1Gi | 2Gi |
| Long-output | 256 | large (100k/5k+) | 1 | 2Gi | 4Gi |

Note how the second row keeps the default memory despite 2–3× the concurrency — small payloads keep memory flat; only the large-payload rows need more.

Set the **memory limit from observed process-local request peaks and payload sizes**. Broker backlog alone does not increase processor memory, but local buffers and gate waits can. Keep CPU limits generous relative to requests to absorb dispatch bursts without throttling.

---

## 4. Horizontal Scaling

Before scaling horizontally, check the transport status and the semantics of each configured gate in the [multi-replica support matrix](https://github.com/llm-d/llm-d-async/blob/main/docs/guides/multi-replica.md).

- **Redis Sorted Set with standalone Redis 8 or Valkey 8 is supported.** Multiple processors atomically claim shared work. Scale-up, scale-down, claim-owner loss, same-build rolling replacement, and voluntary node drain are covered by multi-replica E2E tests. Redis Cluster and Sentinel are not covered.
- **GCP Pub/Sub and SQL are experimental in multi-replica mode.** Pub/Sub validation uses the emulator rather than production GCP. The SQL transport and its multi-replica lifecycle remain experimental.
- **Deprecated Redis Pub/Sub is unsupported.** It broadcasts each request to every subscriber instead of sharing work between replicas.
- **Worker capacity is local.** `total worker capacity = replicas × concurrency`. Additional workers raise throughput only until the inference pool, Router, queue, or gates saturate.
- **Gate scope matters.** `redis-leased-rate` and `redis-quota` share deployment-wide state in Redis. The plain `redis` budget and `local-max-concurrency` apply per replica. Metric gates cache their observations independently, so stale-open admission opportunities and metric-source load grow with replica count and cache TTL. Validate the TTL against the deployment's peak gate-evaluation rate.
- **Ordering and fairness are not global.** Redis Sorted Set claims earlier-deadline work first, but concurrent replicas can complete requests out of order. Random-robin and tier-priority scheduling state is local to each replica.
- **Metrics need ownership-aware aggregation.** Sum process-local capacity, in-flight, queue, counter, and histogram series. Deduplicate replicated observations of shared broker state, such as backlog, rather than summing them. The support matrix links the complete aggregation contract and PromQL examples.
- **Graceful shutdown has a bound.** The processor drains in-flight work on termination (`drainTimeout`, default `2m`). Keep `terminationGracePeriodSeconds` at least as large as `drainTimeout`; abandoned Redis Sorted Set claims become available after lease expiry.

The Async Processor chart defaults to one replica. Use a chart version that exposes the multi-replica values below. A supported multi-replica deployment can set the replica count, preserve capacity during rolling updates, spread pods across nodes, and optionally protect voluntary disruptions:

```yaml
ap:
  replicaCount: 3
  podDisruptionBudget:
    enabled: true
    minAvailable: 2
```

The default topology spread is a soft preference. Use strict topology spread or anti-affinity when replicas must occupy separate failure domains. A PDB limits voluntary eviction but does not protect against node failure, and an overly strict PDB can block maintenance when replacement capacity is unavailable.

### Helm Resource Override Example

Example values overriding concurrency and container resources for a large-agentic profile (100k/1k payloads) at higher concurrency. Save them as `resource_overrides.yaml` and layer the file on the guide's install:

```yaml
ap:
  concurrency: 256
  resources:
    requests:
      cpu: "1"
      memory: "1Gi"
    limits:
      cpu: "2"
      memory: "2Gi"
```

`TARGET_KEY` is the per-queue (`ap.transportConfig.queues[0].igw_base_url`) or per-topic (`ap.transportConfig.topics[0].igw_base_url`) URL key from the [guide](../../../guides/batch-serving/asynchronous-processing/README.md#installation); the global `ap.igwBaseURL` is not applied once `ap.transport` is set.

```bash
helm install llm-d-async \
  oci://ghcr.io/llm-d/charts/llm-d-async \
  -f ${REPO_ROOT}/guides/batch-serving/asynchronous-processing/${MQ_PROVIDER}/values.yaml \
  -f resource_overrides.yaml \
  --set ${TARGET_KEY}=http://${IP}:80 \
  -n ${NAMESPACE} --create-namespace --version ${ASYNC_VERSION}
```

## Related

- [Asynchronous Processing guide](../../../guides/batch-serving/asynchronous-processing/README.md) — deploy the Async Processor with Redis or GCP Pub/Sub.
- [Async Processor Architecture](../../architecture/batch/async-processor.md) — internal mechanics, gates, and queue integrations.
- [llm-d Router Operations Guide](router.md) — sizing for the Router/EPP and standalone proxy.
