# Workload and State Model

When multiple users, applications, and agent harnesses share an `InferencePool`, traffic arrives with mixed operational needs. Workloads combine single-turn stateless API calls, multi-turn chat sessions, parallel multi-agent trees where a root session forks worker sub-agents, and multi-turn batch evaluation jobs.

To queue, prioritize, and place this traffic without cross-tenant interference or sub-agent queue amplification, the [Endpoint Picker (EPP)](epp.md) models requests across four workload levels and three replica-local state domains.

> [!NOTE]
> By default, Flow Control is disabled and the EPP routes each request independently using prompt-prefix hashing and live endpoint load. Priority queues, `<tenant>/<program>` composition, and trajectory-aware fairness require `featureGates: [flowControl]` and opt-in plugins (`--allow-experimental-plugins` for alpha plugins); see [EPP Configuration](configuration.md).

---

## Request Hierarchy and Trust

A flat per-request model cannot tell an independent single-turn call apart from a coding agent that forks parallel sub-agents across tool pauses. The EPP organizes requests into four levels:

<p align="center">
  <picture>
    <img src="../../assets/router-workload-graph.svg" alt="Workload hierarchy across priority bands">
  </picture>
</p>

* **Tenant (Quota Scope)**: The authenticated user, team, organization, or API key stamped on the request (`x-llm-d-inference-fairness-id`). Requests with no fairness header, `TenantKey`, lineage, or session identity fall back to `default-flow`.
* **Program (Root Workflow Scope)**: A user task or root agent workflow. When a root session (`t-root`) forks sub-agents (`t-worker-1`, `t-worker-2`), the lineage processor walks parent links back to the root (`derived-root`). With `requestHandler.composeFairnessIDs: true`, the EPP composes `FairnessID` as `<tenant>/<program>` (`team-alpha/t-root`), collapsing a `1 → N` tree into one queue per priority band while separating concurrent sessions (`team-alpha/chat-9`).
* **Thread (Sequential Branch Scope)**: An individual sequential conversation or worker branch accumulating turns and tokens (`agent-identity` / `thread-id`, or `x-session-id` for sticky routing). For single-user chat or multi-turn batch evaluations, Program and Thread coincide.
* **Request (Single Inference Turn)**: A single inference call with a prompt and token budget, tracked by `RequestID`. Stateless calls attach directly from Tenant to Request with no Program or Thread state.
* **Priority Bands (`InferenceObjective`)**: Integer priority tiers (`100` Critical, `0` Standard, `-10` Batch) applied across the hierarchy; multi-turn batch evaluations run in negative bands. With `agent-lineage`, a parented sub-agent under a stamped tenant inherits its parent's band (`resolved-band`) to prevent priority inversion across a join, while an explicit objective takes `min(explicit, parent)` so async branches (`t-worker-2`) can opt down without escalating. Bands resolve once before admission and never migrate after queuing.

### When Session Headers Are Needed

Content-addressed KV prefix caching works without session or lineage headers:

* **Prefix caching needs no session headers**: Standard `/v1/chat/completions` clients resend conversation history on every turn. Prefix scorers hash prompt token blocks directly from the request payload, accelerating stateless calls, shared system prompts, and Turn 1 of newly forked sub-agents automatically.
* **Session and lineage headers serve Flow Control and engine-side state**: Send them when you need `<tenant>/<program>` queue grouping, automatic parent band inheritance, trajectory-aware fairness, or sticky routing for unshared engine-side state (such as in-memory `/v1/responses` with `previous_response_id` or opaque payloads routed via session affinity).

### Ingress Trust Boundary

Because HTTP headers carry both cross-tenant entitlements and intra-tenant workflow hints, multi-tenant gateways enforce an asymmetric boundary upstream of Envoy `ext_proc`:

* **Gateway-stamped entitlements**: Strip untrusted external entitlement and control headers (`x-llm-d-inference-fairness-id`, `x-llm-d-inference-objective`, deprecated aliases, model rewrites, SLO overrides, and untrusted session tokens), stamp the authenticated tenant ID, and clamp the objective to the caller's authorized priority ceiling.
* **Always stamp a non-empty tenant**: If a gateway strips `x-llm-d-inference-fairness-id` without stamping a fallback such as `anonymous`, the tenant remains empty. The EPP Director then falls back to client-supplied session or lineage attributes even when `composeFairnessIDs` is `false`, letting untrusted clients mint arbitrary flow queues or collide with stamped tenant IDs.
* **Pass-through client hints**: Within an authenticated tenant, harness lineage headers (`x-opencode-session-id`, `x-parent-session-id`, `x-claude-code-session-id`, `x-llm-d-thread-id`, `session-id`) and per-request queue-wait tightening (`x-llm-d-inference-ttl`) pass through safely. They only subdivide queues within the tenant's bucket or shorten wait bounds; they cannot escalate tenant priority.

A canonical trace illustrates this boundary:

```text
Ingress Gateway stamps:  x-llm-d-inference-fairness-id: team-alpha
Agent harness sends:     x-opencode-session-id: t-worker-1, x-parent-session-id: t-root
EPP Director derives:    FairnessID = team-alpha/t-root, band inherited from t-root
```

See [EPP HTTP Headers Reference](../../api-reference/epp-http-headers.md#session-and-agent-lineage) for the normative 3-step Ingress Gateway Policy, `TenantKey` and fallback resolution order, tenant `/` escaping, and per-harness header tables.

---

## How the EPP Tracks State

The EPP separates workload tracking into three independent state domains that exchange data through request attributes on `InferenceRequest`:

<p align="center">
  <picture>
    <img src="../../assets/router-state-stores.svg" alt="EPP pipeline stages and replica-local state domains">
  </picture>
</p>

### Flow Control vs. Scheduling

The EPP separates dispatch timing and fairness from endpoint placement:

* **Flow Control (Who & When)**: Checks pool saturation before committing a request to an endpoint. When the pool is saturated, Flow Control holds requests in memory queues and picks which priority band and tenant or program flow dispatches next.
* **Request Scheduling (Where)**: Runs after Flow Control admits the request. It evaluates filter and scorer plugins against live endpoint metrics and resident KV block indexes to select the target endpoint.

### State Lifetimes and Replica Locality

Each state domain operates on a different clock: lineage trees span `~30m` tool-call pauses, session trajectory counters decay over minutes to an hour, and engine load shifts on millisecond ticks.

All three domains live in replica-local memory with zero cross-replica RPCs on the admission path. Multi-replica EPP instances converge on pool state through continuous metric scraping (`metrics-data-source`), KV event streams, and optional asynchronous peer sync (`redis-syncer` or `p2p-syncer` for Data Layer state, plus `flowControl.crossReplica` for per-band queue demand). Stateless requests skip Domain 1 and per-session tracking in Domain 2 with zero session allocation overhead.

The table below maps each state domain to its runtime keys, retention window, plugins, and stateless fast path:

| State Domain | Runtime Keys | State & Typical Window | Primary EPP Plugins | Stateless Traffic Path |
| :--- | :--- | :--- | :--- | :--- |
| **1. Agent Lineage** | `(Tenant, Session)` | In-memory parent fork map and node bands (`30m` TTL, `4096`-entry cap) resolving `derived-root` and `resolved-band` | `agent-lineage` *(alpha)*, `agent-identity` *(alpha)* | Bypassed (no lookup or table write) |
| **2. Session & Flow State** | `agent-identity`, `FlowKey` (`FairnessID`) | Raw per-session facts (`1h` TTL) written in Request Handling and response hooks, plus per-flow service ledgers (`mins–1h`) | `session-state-producer` *(alpha)*, `program-aware-fairness` *(beta)*, `weighted-fair-share-fairness-policy` *(alpha)* | Uses `<tenant>` `FlowKey`; `session-state-producer` bypassed |
| **3. Live Load & KV Index** | `RequestID`, prompt hash, `Endpoint` | In-flight requests, scraped engine metrics, and KV block index (`ms–s`) | `inflight-load-producer` *(beta)*, `approx-prefix-cache-producer` *(beta)*, `prefix-cache-scorer` *(beta)*, `utilization-detector` *(beta)* | Active for all traffic via prompt hash and load metrics |

In Domain 2, `session-state-producer` writes raw per-session facts (`TurnsTaken`, `InFlightRequests`, `LastResponseAt`, token totals) during Request Handling and response hooks so session-aware consumers share one source of truth.

Fairness policies keep their own per-flow (`FlowKey`) policy ledgers: decayed token service in `program-aware-fairness` (`las`) and virtual-time token cost in `weighted-fair-share-fairness-policy`. When configured with `sessionStateProducerName`, `turn-priority` reads `SessionState` for each queue head and falls back to per-flow counters. See [Flow Control Fairness Policies](flow-control.md#fairness-policies) for policy mechanics.

Two replica-local boundaries matter in production:

* **Lineage expiry before session expiry**: `agent-lineage` defaults to a `30m` TTL (`parentEntryTtlSeconds`) and a `4096`-entry per-replica cap (`maxParentEntries`), while `session-state-producer` defaults to a `1h` TTL. If a parent link expires or evicts while the root program is still active, a later sub-agent turn resolves its own session ID as the root instead of `t-root`, splitting its flow queue and resetting fairness history mid-run; raise `parentEntryTtlSeconds` to at least match the session TTL for long-paused workflows.
* **Multi-replica turn splitting**: Lineage maps, per-session `SessionState`, and fairness ledgers stay local to each EPP replica; peer syncers propagate Data Layer and band-demand signals, not lineage or session tables. If Envoy distributes turns of a session or sub-agent tree across different EPP replicas, the receiving replica misses the parent link (breaking tree collapsing and `resolved-band` inheritance) and splits per-session counters and fairness history; configure consistent-hash affinity to EPP replicas when running multi-replica stateful workloads.

---

## Routing Behavior by Workload Type

The table below shows how the EPP coordinates Flow Control, endpoint placement, and overload protection for common traffic patterns:

| Workload Archetype | Flow Control (Who & When) | Endpoint Placement (Where) | Behavior Under Saturation |
| :--- | :--- | :--- | :--- |
| **Stateless API / Single-Turn Batch** | Direct `<tenant>` queue; lineage and session tracking bypassed | Content-addressed prefix scoring on prompt hashes; load-balancing scorers | Buffered in tenant queue or dropped if negative priority |
| **Interactive Multi-Turn Chat** | Grouped by `<tenant>/<session>`; prioritized by Least Attained Service or Turn Priority | KV prefix cache affinity reuses resident context across turns | Higher priority bands preserve low Time to First Token |
| **Parallel Multi-Agent Tree** | Sub-agents collapse into one `<tenant>/<program>` ID per band instead of `N` separate queues | Turn 1 hits root KV cache via prefix hash; workers place across candidate endpoints | Blocking sub-agents inherit the parent band (`resolved-band`); async branches opt down and shed first |
| **Multi-Turn Batch Evaluation** | Negative priority band buffers in background queues without starving standard traffic | Content-hashed KV prefix reuse across evaluation turns | Queue drains during off-peak periods; shed first under peak load |

---

## Related Documentation

* **[Endpoint Picker (EPP)](epp.md)**: Routing engine architecture, plugin interfaces, and request processing lifecycle.
* **[Request Handling](request-handling.md)**: Request parsing, header extraction, and attribute propagation.
* **[Flow Control](flow-control.md)**: Priority queuing, `SaturationDetector`, and fair-share queue topologies.
* **[Request Scheduling](scheduling.md)**: Filter, Scorer, and Picker plugin pipeline.
* **[Data Layer](datalayer.md)**: Endpoint discovery, metric scrapers, and prefix cache index.
* **[EPP Configuration](configuration.md)**: Declarative YAML configuration schema and plugin setup.
* **[Turn-Priority and Fairness Guide](../../../guides/turn-priority-fairness/README.md)**: Configuring `program-aware-fairness` (`las` and `turn-priority`) with `InferenceObjective` priority tiers.
* **[EPP HTTP Headers Reference](../../api-reference/epp-http-headers.md)**: Specification of supported wire headers, gateway trust rules, and configuration options.
