# EvoDP Scheduling Policy (Reference Implementation)

Standalone, opt-in, standard-library-only Go reference implementation of a capacity- and prefix-aware decode scheduling policy inspired by **EvoDP** (*"Capacity- and Prefix-Aware Decode Rank Scheduling for Disaggregated LLM Serving"*, [arXiv:2612.26085](https://arxiv.org/abs/2612.26085)), created as a porting target for proposal issue [llm-d/llm-d#3409](https://github.com/llm-d/llm-d/issues/3409).

## Scope: What This Is and Is Not

- **What this is:**
  - A self-contained Go module (`github.com/llm-d/llm-d/helpers/evodp-scheduling-policy`, `go 1.23`, zero external dependencies) implementing the core EvoDP decode scheduling mechanisms in package `evodp`.
  - A deterministic discrete-event trace-replay simulator (`sim` package and `cmd/evodp-sim` CLI) comparing plain token-count balancing, pure cache-aware routing, and EvoDP on an identical synthetic skewed-prefix workload.
- **What this is not:**
  - It is **not** wired into any `llm-d` guide, Helm chart, Kustomize overlay, or runtime deployment.
  - It is **not** an `llm-d-inference-scheduler` plugin binary. Inference scheduler source code lives in the `llm-d-inference-scheduler` repository.

### Porting Notes for `llm-d-inference-scheduler`

When porting this policy into `llm-d-inference-scheduler`:

1. **Telemetry ingestion (`UpdateEndpoint`):** Feed asynchronous pod KV-cache capacity, active KV usage, queue depth, and in-flight token counts from the EPP datastore / scraped vLLM metrics into `EndpointReport`. Populate `AccountedRequestIDs` when request admission is reflected in reported `UsedKVTokens`, or rely on `Release` on request completion.
2. **Prefix overlap tracking (`UpdatePrefixCache` / `ReplaceEndpointPrefixes`):** Bridge the scheduler's prefix-cache index (approximate or KV-event-driven) into per-endpoint cached prefix token counts.
3. **Admission, scoring, and queueing (`Enqueue` / `Schedule` / `Admit`):** Map capacity-gated admission and bounded top-K preference into the scheduler's filter and scorer extension points, or wrap the decode-selection path with an explicit waiting queue to support aged spill and queue-head protection.
4. **Completion hook (`Release`):** Call `Release(requestID)` when a decode request completes or aborts so in-flight reservations are freed promptly rather than waiting for `ReservationTTL`.
5. **Opt-in rollout (`Config.Enabled`):** Keep `Enabled: false` as the default so existing clusters continue using baseline balancing until explicitly enabled.

## Policy Design

Package `evodp` is mutex-protected, deterministic (ties broken by lexicographically smallest `EndpointID`), uses an injectable clock (`WithClock`), and spawns no background goroutines.

### 1. Capacity-Gated Admission

- Endpoints report `TotalKVTokens`, `UsedKVTokens`, `QueueDepth`, `InFlightTokens`, and `ReportedAt` asynchronously via `UpdateEndpoint`. Out-of-order reports older than an endpoint's latest `ReportedAt` are ignored.
- Because telemetry lags behind concurrent scheduling decisions, `Scheduler` maintains a conservative **in-flight reservation ledger** (`reservedByEP`) tracking `EstimatedKVTokens` for requests admitted but not yet reflected in endpoint reports.
- **Stale report handling:** If `now - ReportedAt > ReportTTL`, reported free capacity is scaled down conservatively by `StaleCapacityScale` (`floor(reportedFree * StaleCapacityScale)`), and `StalePenalty` is subtracted from the endpoint's score so fresh endpoints are preferred. Setting `StaleCapacityScale = 0` blocks admission to stale endpoints until refreshed.
- **Admission rule:** An endpoint passes admission for request `r` only if:
  ```text
  effectiveFree = max(0, scaledReportedFree - reservedTokens) >= r.EstimatedKVTokens
  ```
- **Reservation lifecycle:** Reservations are released on `Release(requestID)` (completion callback), atomically via `EndpointReport.AccountedRequestIDs`, or automatically once `ReservationTTL` elapses.

### 2. Bounded Prefix Affinity & Multi-Resource Scoring

- For a request with a non-empty `PrefixKey`, `Scheduler` identifies at most `K = MaxPreferredEndpoints` (default `2`) **preferred endpoints** holding the largest positive cached-prefix token overlap for `PrefixKey` (tie-broken by `EndpointID` ascending).
- While a request's queue age is below `SpillAgeThreshold`, admission is confined to its preferred set whenever at least one endpoint caches the prefix. Cold prefixes (zero overlap on all endpoints) are eligible for all admissible endpoints immediately.
- Admissible candidates are scored with a linear combination of prefix locality and multi-resource load:
  ```text
  locality     = clamp01(cachedOverlap / PrefixTokens)
  kvUtil       = clamp01((UsedKVTokens + reserved) / TotalKVTokens)
  queueNorm    = QueueDepth / (QueueDepth + QueueDepthNormScale)
  inFlightNorm = clamp01((InFlightTokens + reserved) / TotalKVTokens)

  score = LocalityWeight   * locality
        - KVUtilWeight     * kvUtil
        - QueueDepthWeight * queueNorm
        - InFlightWeight   * inFlightNorm
        - (stale ? StalePenalty : 0)
  ```
- Ties within `1e-9` are broken deterministically by smallest `EndpointID`.

### 3. Aged Spill & Queue-Head Protection

- Waiting requests are stored in a queue ordered by `(EnqueuedAt ASC, arrival sequence ASC)`, so index `0` is always the oldest waiting request (the **queue head**).
- **Aged spill:** Once `now - req.EnqueuedAt >= SpillAgeThreshold`, a waiting request may spill beyond its top-`K` preferred endpoints to any endpoint passing admission (preferred endpoints retain their locality score advantage if they become free).
- **Queue-head protection:**
  1. In `Schedule()`, the queue head is always evaluated first; if admissible anywhere, it is admitted before any younger request.
  2. In direct `Admit()` calls while a queue head exists, a younger request is rejected on any endpoint `e` where the head is currently admissible if admitting the younger request would leave `effectiveFree(e) - req.EstimatedKVTokens < head.EstimatedKVTokens`.
  3. When the queue head is waiting and `headAge >= HeadProtectionAgeThreshold`, `Scheduler` identifies a single **protected target** endpoint among the head's eligible endpoints with `TotalKVTokens >= head.EstimatedKVTokens`: the endpoint with the highest current `effectiveFree` (tie-broken by highest cached prefix overlap for the head, then lowest `EndpointID`). No younger request may reduce that target endpoint's remaining free capacity below `head.EstimatedKVTokens`. Non-target endpoints remain available to younger requests so the cluster stays work-conserving while preventing head starvation.

### Opt-In Disabled Fallback (`Config.Enabled == false`)

`DefaultConfig()` sets `Enabled: false`. When disabled, `Admit` and `Schedule` bypass capacity gating, prefix confinement, aged spill, and head protection, falling back to **plain token-count balancing**: every request is immediately assigned to the registered endpoint with the lowest `UsedKVTokens + InFlightTokens + reserved` (ties broken by `EndpointID` ascending), with `Decision.UsedFallback = true`.

## Configuration Reference

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `Enabled` | `bool` | `false` | Enables EvoDP; `false` uses plain token-count balancing fallback |
| `ReportTTL` | `time.Duration` | `5s` | Age after which an endpoint's telemetry report is treated as stale |
| `StaleCapacityScale` | `float64` | `0.5` | Multiplier in `[0, 1]` applied to reported free KV on stale endpoints |
| `StalePenalty` | `float64` | `0.25` | Score penalty subtracted for stale endpoints |
| `ReservationTTL` | `time.Duration` | `30s` | Expiry window for unreleased in-flight token reservations |
| `MaxPreferredEndpoints` | `int` | `2` | Maximum preferred endpoints (`K`) for bounded prefix affinity |
| `SpillAgeThreshold` | `time.Duration` | `100ms` | Wait age before a request may spill beyond its preferred set |
| `HeadProtectionAgeThreshold` | `time.Duration` | `100ms` | Queue-head wait age before its target endpoint's headroom is protected |
| `LocalityWeight` | `float64` | `0.50` | Score weight for cached prefix overlap fraction |
| `KVUtilWeight` | `float64` | `0.25` | Score penalty weight for effective KV utilization |
| `QueueDepthWeight` | `float64` | `0.15` | Score penalty weight for normalized endpoint queue depth |
| `InFlightWeight` | `float64` | `0.10` | Score penalty weight for normalized in-flight token load |
| `QueueDepthNormScale` | `float64` | `4.0` | Smooth normalization constant `q / (q + scale)` for queue depth |

## Running Tests and Simulator

```bash
cd helpers/evodp-scheduling-policy
gofmt -l .
go vet ./...
go test ./... -count=1
go test -race ./... -count=1
go run ./cmd/evodp-sim
```

`cmd/evodp-sim` also accepts flags (`-seed`, `-requests`, `-endpoints`, `-arrival-rate`, `-zipf`, `-spill-age`, `-max-preferred`) for parameter sweeps.

## Trace-Replay Simulator

### Methodology

`sim.RunComparison` generates a single deterministic request trace from a seeded PCG PRNG and replays that exact trace against three policies:

1. **`token-count`**: `evodp.Scheduler` with `Enabled: false` (balances token load, ignores prefix locality and KV capacity gate).
2. **`cache-aware`**: Pure cache-aware routing (always selects the endpoint with maximum cached prefix overlap from the latest telemetry view, ties broken by lowest token load then `EndpointID`, no capacity gate).
3. **`evodp`**: `evodp.Scheduler` with `Enabled: true`.

**Cluster and workload model (default parameters):**
- `8` decode endpoints, each with `32,768` tokens of active KV capacity and a `32,768`-token LRU prefix cache.
- `2,000` requests arriving as a Poisson process at `55.0 req/s` (`seed=42`).
- `48` distinct prefix keys with lengths drawn uniformly from `[2048, 6144]` tokens and selected via a Zipf-like distribution (`exponent = 1.25`).
- Per-request decode footprint drawn uniformly from `[512, 1536]` tokens (`KVFootprint = PrefixTokens + DecodeTokens`), decode service rate `2,000 tok/s`.
- Asynchronous endpoint telemetry emitted every `25ms` to all policies identically.
- EvoDP configured with `K = 2`, `SpillAgeThreshold = 40ms`, `HeadProtectionAgeThreshold = 40ms`.
- A request dispatched to an endpoint lacking `KVFootprint` free KV waits in that endpoint's local FIFO queue until active requests finish and free capacity.

**Metric definitions:**
- **Total Logical KV Traffic (tokens):** Sum over all requests of `max(0, PrefixTokens - cachedPrefixTokensAtDispatch)` — prefix tokens not already cached at the chosen endpoint that must be transferred or recomputed.
- **Queueing Delay:** `startedAt - arrivalTime` (scheduler queue wait plus endpoint local-queue wait). **p99 Queueing Delay** uses deterministic nearest-rank indexing (`ceil(0.99 * N) - 1`).
- **TTFT-Proxy Attainment:** Fraction of requests satisfying:
  ```text
  queueingDelay + (missingPrefixTokens / KVTransferRateTokensPerSec) <= TTFTProxySLOBudget
  ```
  with `KVTransferRateTokensPerSec = 25,000 tok/s` and `TTFTProxySLOBudget = 200ms`.

### Measured Output (`go run ./cmd/evodp-sim`)

```text
Workload: seed=42 requests=2000 endpoints=8 kv_cap=32768 prefix_cache=32768 arrival_rate=55.0/s zipf=1.25 prefixes=48 slo=200ms telemetry=25ms spill_age=40ms K=2
```

| Policy | Total Logical KV Traffic (tokens) | Cache Hit Rate | TTFT-Proxy Attainment | p99 Queueing Delay | Mean Queueing Delay |
| --- | ---: | ---: | ---: | ---: | ---: |
| token-count | 4,123,294 | 54.2% | 83.0% | 0.0 ms | 0.2 ms |
| cache-aware | 325,587 | 96.4% | 53.9% | 19448.7 ms | 3531.5 ms |
| evodp | 1,016,250 | 88.7% | 95.0% | 44.3 ms | 9.4 ms |

On the default skewed workload, EvoDP reduces logical KV traffic by **75.4%** relative to plain token-count balancing (`1,016,250` vs. `4,123,294` tokens), avoids the single-endpoint saturation tail of pure cache-aware routing (`44.3 ms` vs. `19,448.7 ms` p99 queueing delay), and achieves the highest TTFT-proxy attainment (`95.0%`).

## Limitations vs. the Paper

This reference implementation and simulator are intentionally simplified and make **no production performance claims**:

- **Synthetic trace:** Uses a stationary Zipf-like prefix distribution and Poisson arrivals rather than real multi-turn or agentic LLM traces with bursty phase shifts.
- **Proxy metrics:** TTFT attainment uses a linear transfer-rate proxy (`missingPrefixTokens / rate`) plus simulated queueing delay rather than measured GPU prefill, NIXL/RDMA KV transfer, or scheduler RPC latencies.
- **Simplified decode execution:** Models per-request service duration as `DecodeTokens / ServiceRate` under a finite KV token budget, omitting continuous-batching iteration-level interference, memory fragmentation, radix-tree partial block reuse, and chunked prefill coupling.
- **No prefill-side co-scheduling:** Models only decode endpoint selection, without prefill pool contention or disaggregated KV transport congestion.

## References

- Proposal issue: [llm-d/llm-d#3409](https://github.com/llm-d/llm-d/issues/3409)
- Paper: *EvoDP: Capacity- and Prefix-Aware Decode Rank Scheduling for Disaggregated LLM Serving* ([arXiv:2612.26085](https://arxiv.org/abs/2612.26085))
