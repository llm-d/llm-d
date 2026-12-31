# Router High Availability

Every request to an llm-d endpoint passes through the llm-d Router. This page covers running more than one Endpoint Picker (EPP) replica: which replicas serve, how they share state, how they enter and leave rotation, and what happens when none answers. For container sizing, see [Router Operations](router.md).

The values on this page are for the `llm-d-router-standalone` chart unless a section says otherwise. The `p2p-syncer`, `redis-syncer` and `k8s-peer-discovery` plugins are **Alpha**; `router.epp.crossReplica.enabled: true` sets `--allow-experimental-plugins=true` automatically, while manual plugin configurations require `router.epp.flags.allow-experimental-plugins: true`.

## Overview

The router has two parts:

- **The proxy** (Envoy, or a Gateway API implementation in gateway mode) takes the client connection, asks the EPP where to send the request over an `ext_proc` stream, and forwards it. It holds no routing state, so adding proxy replicas is enough to make it highly available.
- **The EPP** picks a model server for each request. It holds state: the model server endpoints, prefix-cache indexes, the in-flight load on each endpoint, and, with flow control, queued requests. Running several EPP replicas means deciding which replicas serve and how they share that state.

## Choose an HA Mode

The four modes differ in which EPP replicas serve:

| | All-active | Priority routing | GKE preferred backends | Leader election |
| --- | --- | --- | --- | --- |
| Replicas that serve | All | The primaries; standbys when a primary fails | The preferred tier; the default tier on failure or over capacity | The lease holder |
| When a serving replica fails | The other replicas keep serving | Standbys take over in under 1 s | The default tier takes over in about 3 s | A standby serves after 10 to 30 s; requests fail open meanwhile |
| Routing throughput with more replicas | 2.0x at 2 replicas, 2.7x at 3, 3.5x at 4 | Grows with `primaryReplicas`; standbys add none | Grows with `preferredReplicas`; standbys add none | Unchanged |
| EPP workload | Deployment | StatefulSet | StatefulSet | Deployment |
| Autoscaling the EPP | Yes | No | No | No |
| Where it runs | Standalone or gateway mode | Standalone with `router.proxy.mode: service` | Gateway mode on GKE | Standalone or gateway mode |

The failover times and throughput factors come from the router's [operations guide](https://github.com/llm-d/llm-d-router/blob/main/docs/operations.md#4-high-availability-ha).

**All-active** has no failover step, and every replica serves. Use it when one EPP cannot carry the request rate, or when losing a replica must leave routing unchanged. Its replicas make the same decisions as one router only when they see the same state; see [Check What the Scheduling Profile Holds](#check-what-the-scheduling-profile-holds).

```yaml
router:
  epp:
    replicas: 2
    haMode: all-active
```

**Priority routing** sends every request to the primaries. The standbys run and are Ready, and they receive requests only when a primary fails. The proxies address each EPP pod by name and place it in an Envoy priority level, so a failed connection to a primary moves requests to the standbys.

A standby builds its own endpoint list, metrics and precise prefix index, and it holds none of the state that comes from the primaries' requests unless a syncer shares it; see [State After a Failover or Rollout](#state-after-a-failover-or-rollout). Use priority routing when the profile holds state that replicas cannot share, such as flow-control queues, and the primaries can carry the request rate.

```yaml
router:
  epp:
    haMode: priority-routing
  proxy:
    mode: service
    priorityRouting:
      primaryReplicas: 1
      standbyReplicas: 1
```

**GKE preferred backends** does the same in gateway mode on GKE; see [Preferred Backends](../../infrastructure/gateway/gke.md#option-b-high-availability-with-preferred-backends).

**Leader election** requires `router.epp.haMode: leader-elected` with `router.epp.replicas` above 1. The replicas contend for a `coordination.k8s.io/Lease`, and only the holder passes readiness. A failover waits for the lease to expire (`--ha-lease-duration`, 15 s by default), for the standby to become Ready, and for the Service to pick it up, so use priority routing or GKE preferred backends where one is available.

## Check What the Scheduling Profile Holds

All-active replicas make the same decision for a request only when each one sees the same state. Where each plugin gets its state from decides whether they do:

| State | Plugins | Across all-active replicas |
| --- | --- | --- |
| None | `random-picker`, `session-affinity-filter` with `encoded_endpoint_header` | Nothing to share. |
| Model server endpoints | Every profile | Every replica watches the Kubernetes API. |
| Model server metrics | `queue-scorer`, `kv-cache-utilization-scorer` | Every replica scrapes every model server. |
| In-flight load per endpoint | `inflight-load-producer` and the scorers and filters that read it | Shared through a syncer. Without one, a replica counts only its own requests. |
| Approximate prefix index | `approx-prefix-cache-producer` | Recent prefix hashes (`maxSyncedTokens`) are shared through a syncer. Without one, hit rates drop. |
| Precise prefix index | `precise-prefix-cache-producer` | With `kvEventsConfig.discoverPods: true`, every replica subscribes to every model server pod and builds its own copy. |
| Session bindings | `session-affinity-filter` with `session_id` | Kept per replica. |
| Flow-control queues and fairness | [Flow control](../../architecture/router/flow-control.md) | Kept per replica. See [Flow Control with Several Replicas](#flow-control-with-several-replicas). |
| Rollout revision of a request | `disaggregatedset-rollout-screener` | See [Request-level coordination](#request-level-coordination). |

## Share State Between Replicas

A producer plugin with `syncCrossReplicaState: true` (the default) hands its per-endpoint values to the syncer named in `dataLayer.crossReplica.syncerPluginRef`. Each replica publishes its values every `syncInterval` and adds its peers' latest values to its own when it reads them. With no syncer configured, the same plugins run on local state.

The router has two syncers:

| | `p2p-syncer` | `redis-syncer` |
| --- | --- | --- |
| Transport | One gRPC stream from each replica to each peer | A Redis 7.4+ server that you provision |
| Needs | Peer discovery, and a peer port that only EPP pods can reach | A Redis address, and optionally a password Secret |
| `syncInterval` | `20ms` by default in `router.epp.crossReplica` (`200ms` in raw EPP config, longer than the `100ms` `refreshInterval`). Changed values go out every tick, unchanged ones at least every `refreshInterval` | `200ms` by default |
| A replica stops | Its values count for `stateTTL` (2 s by default) after its last message | Its values expire `stateTTL` (2 s by default) after its last write |
| The transport is down | Each side drops the values of peers it cannot reach after `stateTTL` | Each replica keeps the last peer values it read |
| Request-level coordination | No | Yes |
| Security | No TLS, no authentication; isolate the port with a NetworkPolicy | No TLS, optional password |
| Peer limit | 64 replicas | None |

Both syncers are eventually consistent. Two replicas can place requests on the same endpoint before either sees the other's; with the `p2p-syncer` that window is one `syncInterval` plus a network hop. Treat shared load as a scheduling signal. It sets no cluster-wide admission limit.

### Redis syncer

`router.epp.crossReplica.enabled: true` needs an explicit `router.epp.haMode` other than `none`, and `type` defaults to `redis` for backwards compatibility:

```yaml
router:
  epp:
    replicas: 2
    haMode: all-active
    crossReplica:
      enabled: true
      type: redis
      redis:
        address: redis.example:6379
```

The chart does not deploy Redis. See the [`redis-syncer` README](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/framework/plugins/datalayer/cross_plugin/redis/README.md) for authentication and timing.

### Peer-to-peer syncer

The `p2p-syncer` needs no external store. Enable `router.epp.crossReplica` with `type: p2p`:

```yaml
router:
  epp:
    replicas: 2
    haMode: all-active
    crossReplica:
      enabled: true
      type: p2p
```

The chart exposes TCP container port `p2p` (`router.epp.crossReplica.p2p.port`, default `9005`), injects `POD_IP`, sets `--allow-experimental-plugins=true`, defaults `syncInterval` to `20ms`, and appends `k8s-peer-discovery` and `p2p-syncer` to the `llm-d.ai/v1` EPP config.

`crossReplica.enabled: true` renders under every mode but `none`, so `router.epp.haMode` picks one. Combining an active-passive mode (`priority-routing`, `gke-preferred-backends` or `leader-elected`) with `crossReplica.enabled: true` and `type: p2p` keeps standby prefix-cache state warm before failover. In `leader-elected` mode, the chart sets `includeNotReady: true` on `k8s-peer-discovery` automatically so the active leader streams state to `NotReady` standbys.

[`k8s-peer-discovery`](https://github.com/llm-d/llm-d-router/blob/main/docs/peer-discovery.md) lists Pods in the router's namespace matching the release selector labels, leaving out its own pod (by `POD_IP`). By default, a new replica joins its peers once it is Ready; a draining replica is unready, so its peers stop sending to it while it keeps sending its own values until it exits. Set `includeNotReady: true` in custom plugin configurations to include `Running`, non-terminating pods with a `PodIP` before readiness probes pass.

Restrict the peer port to the EPP pods with a NetworkPolicy. See the [`p2p-syncer` README](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/framework/plugins/datalayer/cross_plugin/p2p/README.md) for connection limits and network partitions, and the CI-validated [HA reference recipes](https://github.com/llm-d/llm-d-router/tree/main/config/charts/examples/ha) and [chart documentation](https://github.com/llm-d/llm-d-router/blob/main/config/charts/README.md) for complete Helm values.

### Request-level coordination

During a [safe rollout](../disaggregation/safe-rollouts.md), the `disaggregatedset-rollout-screener` keeps all stages of a request on one revision. When separate replicas can handle the stages of one request in parallel, they agree on the revision through the syncer: the first replica to choose stores it under the request ID, and the others read it. The `redis-syncer` supports this, and the `p2p-syncer` does not.

With the `p2p-syncer`, set `revisionGating.disableCoordination: true` on the screener. This is safe for sequential P/D, where prefill chooses the revision and the coordinator forwards it to decode in the `x-llm-d-disagg-revision` header. The EPP fails at startup when a configured plugin needs coordination and the syncer cannot provide it.

## State After a Failover or Rollout

A replica that starts serving has the state it built itself and the state a syncer delivered. This holds for a standby that takes over, a replica added by a scale-up, and each new replica of a rollout. A standby has routed no requests, so the state that comes from routing is empty on it unless a syncer is configured.

| State | On a replica that starts serving |
| --- | --- |
| Model server endpoints and metrics | Complete. Every replica watches and scrapes on its own, and reports Ready only with the endpoint list loaded. |
| Precise prefix index | A standby that has been running has its own copy. Under the defaults of the [precise-prefix-cache-routing guide](../../../guides/precise-prefix-cache-routing/README.md), a new replica starts with an empty index and fills it from live events only: that guide's router values set no `podDiscoveryConfig.replaySocketPort`, the router main image it installs has no replay client and ignores that field (llm-d-router #4982 and #4983), and the snapshot path is not enabled by default. An engine-side replay endpoint, such as the one that guide's vLLM overlays still pass on port 5559 (5560 on NPU), does not restore replay through that image. Hit rates therefore dip after a rollout or a scale-up. See [Index recovery](../../../guides/precise-prefix-cache-routing/README.md#index-recovery). |
| Approximate prefix index | Holds the prefixes of the requests the replica routed, so it starts empty and hit rates drop until it refills. With either `redis-syncer` or `p2p-syncer`, the background importer reads peer snapshots (`CrossReplicaPeerReader`) off the request path to populate idle standbys and newly started replicas, and retains imported prefix entries past `stateTTL` as long as a peer overlaps during startup or rollout. With `redis-syncer`, setting `crossReplicaStateTTL` on `approx-prefix-cache-producer` also keeps published prefixes in Redis past `stateTTL` so an in-place container restart can recover the replaced process's window. |
| In-flight load per endpoint | Counts the replica's own requests, plus its peers' with a syncer. The requests a stopped replica placed leave its peers' view `stateTTL` after its last publish, even when they still run on the model servers. |
| Session bindings (`session_id`) | Not shared. A session that moves to another replica is bound again and can land on a different model server. |
| Flow-control queues and fairness | Not shared. A draining replica answers its queued requests with a retryable `503`, a crashed replica's queued requests fail, and fairness accounting starts over on the replica that takes over. |

What that means for each mode:

- **All-active.** The remaining replicas keep their own state. What only the stopped replica held goes with it: its session bindings, its queued requests and, `stateTTL` after its last publish, the values it shared through a syncer.
- **Priority routing and GKE preferred backends.** A standby takes over with the state in the table. Without a syncer, a failover resets in-flight load, the approximate prefix index and session bindings.
- **Leader election.** The new lease holder takes over the same way as a standby, after the lease expires. With `router.epp.crossReplica` (`type: p2p`) and `haMode: leader-elected`, the chart sets `includeNotReady: true` on `k8s-peer-discovery` automatically so unready standbys discover the active leader and import peer state before promotion (set `includeNotReady: true` manually in custom plugin configs).
- **Rollouts.** A rollout replaces every replica, so state that lives only in EPP memory and that no syncer carries is rebuilt from nothing. With `redis-syncer` or `p2p-syncer`, each new replica imports peer state off the request path while an old replica is still publishing (in custom `p2p-syncer` plugin configs, set `includeNotReady: true` on `k8s-peer-discovery` to begin importing before readiness probes pass). Replace one replica at a time (see [Survive Disruptions and Rollouts](#survive-disruptions-and-rollouts)).

When the syncer's transport fails, the replicas keep serving on local state. The table in [Share State Between Replicas](#share-state-between-replicas) says what each keeps of its peers' values.

## Keep Unready Replicas Out of Rotation

The EPP serves gRPC health on `router.epp.grpcHealthPort` (9003), and the Kubernetes readiness probe reads the same port. A new replica reports serving once it has loaded the InferencePool's endpoints and the initial state of its other watches, and its `ext_proc` server is bound and serving. It reports `NOT_SERVING` as soon as it starts draining.

In all-active service mode the proxies resolve the headless `<release>-epp-discovery` Service, which lists the Ready EPP pods, and spread `ext_proc` streams across them. Envoy sets `dns_refresh_rate: 1s` and `ignore_health_on_host_removal: true` on that cluster, so a pod that leaves the headless Service exits rotation at the next DNS refresh without waiting for health checks to fail. Each proxy also health-checks each EPP pod:

| Setting | Default | Effect |
| --- | --- | --- |
| `router.proxy.healthCheckInterval` | `5s` | Time between checks of one EPP pod. |
| `router.proxy.healthCheckTimeout` | `2s` | Time one check may take. |
| `router.proxy.healthCheckUnhealthyThreshold` | `2` | Failed checks before a proxy stops using the pod. |
| `router.proxy.healthCheckHealthyThreshold` | `1` | Passing checks before a proxy uses it again. |

**A deleted replica** sleeps 5 s (`preStop`), then starts draining on `SIGTERM`: its readiness fails, and it keeps answering `ext_proc` for `--drain-timeout`. Requests the replica had queued in flow control get a retryable `503`. See [Graceful Shutdown & Draining](../lifecycle/graceful-shutdown.md).

Where the proxies health-check port 9003 (sidecar mode, all-active service mode and priority routing), they stop using a draining replica within 10 s (and in all-active service mode at the next 1 s DNS refresh after the pod leaves the headless Service). The chart sets `--drain-timeout=45s` so the drain outlasts the checks; raise both together.

In service mode with a single EPP or leader election, the proxies reach the EPP through its ClusterIP Service and check the `ext_proc` port (9002), which does not report the drain. There `--drain-timeout` keeps the EPP default of 30 s, and a proxy's open connection stays on the replica until it exits.

Keep `router.epp.terminationGracePeriodSeconds` (130 s by default) above the `preStop` sleep plus `--drain-timeout`. Otherwise the kubelet kills the EPP before its drain ends.

**A crashed replica** stays in rotation until its health checks fail, up to 10 s with the defaults (or until the next DNS refresh in all-active service mode once Kubernetes removes the pod from the headless Service), and requests sent to it meanwhile can fail. Lower `healthCheckInterval` or `healthCheckUnhealthyThreshold` to shorten that window.

## Fail Open When No Replica Answers

With `router.proxy.failOpen: true`, the chart default, Envoy sends a request straight to a model server pod once its health checks mark every EPP replica unhealthy. Until then, a request whose `ext_proc` stream fails after Envoy sent the body gets a `500`. In gateway mode the InferencePool's [`failureMode`](../../architecture/router/inferencepool.md) (`FailOpen` or `FailClose`) sets the same behavior.

Failing open when the EPP pods are lost needs a proxy that outlives them: `router.proxy.mode: service`, or gateway mode. In the chart's default sidecar mode each EPP pod carries its own Envoy, so a lost EPP pod takes its proxy with it.

A request that fails open gets no prefix-cache affinity, no load-aware placement and no flow control. With all-active replicas this happens only when every replica is gone. With leader election it also happens during every failover. Set `failOpen: false` when clients retry and an error costs less than an unscheduled request.

## Flow Control with Several Replicas

Each serving replica runs its own flow controller. Queues, fairness accounting and queue limits are per replica, so priority and fairness hold within each replica's share of the traffic, and N replicas can together queue N times each limit.

How much the replicas dispatch together depends on the saturation detector:

- `utilization-detector` reads model server metrics, which include every replica's requests and lag by the scrape interval.
- `concurrency-detector` reads an `inflight-load-producer`. With a syncer, that load includes the other replicas' requests, about two `syncInterval`s late. Without one, each replica dispatches up to the full pool capacity.
- To keep total dispatch within pool capacity whatever the syncer does, give each replica a fixed share: point `concurrency-detector` at a producer with `syncCrossReplicaState: false` and divide `maxConcurrency` by the number of replicas.

`flowControl.crossReplica` publishes each replica's queued requests, bytes, and dispatched count per priority band to its peers. When configured, `peer-demand-holdback-policy` reads peer band demand to hold lower priority bands while a peer queues higher-priority work, `concurrency-detector` counts peer dispatched requests against concurrency capacity, and `llm_d_epp_flow_control_replicas_*` exports pool-wide summed gauges.

Queues, per-replica queue caps, and intra-band fairness accounting remain per replica; when strict priority and fairness must hold across all traffic, run one serving replica with priority routing. The router's [flow control README](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/flowcontrol/README.md#multiple-active-replicas) has the configuration.

## Survive Disruptions and Rollouts

Run the proxies in their own Deployment (`router.proxy.mode: service`) so that proxy and EPP pods scale, roll and fail independently.

```yaml
router:
  epp:
    replicas: 2
    haMode: all-active
    podDisruptionBudget:
      enabled: true
      minAvailable: 1
  proxy:
    mode: service
    replicas: 2
    podDisruptionBudget:
      enabled: true
      minAvailable: 1
    deploymentStrategy:
      type: RollingUpdate
      rollingUpdate:
        maxUnavailable: 0
        maxSurge: 1
```

- **PodDisruptionBudgets** are off by default. With `minAvailable: 1`, a node drain evicts one pod of a tier and waits for its replacement. The chart rejects `minAvailable` with fewer than two replicas, since that would block every drain.
- **Rollouts.** In all-active mode and under autoscaling, the chart rolls the EPP with `maxUnavailable: 0` and `maxSurge: 1`, so a new replica is Ready before an old one drains. Keep `maxUnavailable: 0` when you set `router.epp.deploymentStrategy`, or use `maxUnavailable: 1` where the cluster has no room to surge. Either replaces one replica at a time, which limits the routing capacity a rollout removes and leaves peers publishing to each new replica. A leader-elected Deployment defaults to `Recreate`. `router.epp.minReadySeconds` holds each new replica before the rollout moves on.
- **Placement.** Set `topologySpreadConstraints` on both tiers so that a node or zone failure takes one replica of each.
- **Proxy shutdown.** A deleted proxy pod leaves the Service's endpoints and keeps serving through its `preStop` sleep (5 s by default, `router.proxy.lifecycle`). Envoy cuts any request still running when it exits, so size the sleep and `terminationGracePeriodSeconds` to the longest request that should survive a rollout.

## Autoscale the Router

The chart creates a HorizontalPodAutoscaler for the EPP only in all-active mode, and for the proxies in service mode. [Router Operations](router.md#horizontal-pod-autoscaling-hpa) has the configuration and target utilization for both.

Peers discover a new replica once it is Ready, and a removed replica drains like any deleted pod. Each replica keeps its own prefix index and a subscriber per model server pod, so index memory and event processing grow with the replica count.

## Monitor State Sharing

While a syncer is configured, each EPP replica reports what it publishes to its peers:

| Metric | Use |
| --- | --- |
| `llm_d_epp_cross_replica_publishes_total{outcome}` | Values handed to the syncer, by outcome: `success`, `error` or `timeout`. Alert on a nonzero `error` or `timeout` rate. |
| `llm_d_epp_cross_replica_last_publish_timestamp_seconds` | Time of the last publish cycle with no failure. Its age bounds how stale this replica's load looks to its peers. |
| `llm_d_epp_cross_replica_publish_cycle_duration_seconds` | Time one publish cycle takes. A cycle longer than `syncInterval` delays the next one. |

`llm_d_epp_request_total` per pod shows how the proxies spread requests over the replicas. See [Router (EPP) Metrics](../observability/router-metrics.md).

## Additional Resources

- [Router Operations](router.md)
- [Graceful Shutdown & Draining](../lifecycle/graceful-shutdown.md)
- [Readiness Probes](../lifecycle/readiness-probes.md)
- [Proxy](../../architecture/router/proxy.md) and [Endpoint Picker (EPP)](../../architecture/router/epp.md)
- [`llm-d-router` operations guide](https://github.com/llm-d/llm-d-router/blob/main/docs/operations.md)
- [`llm-d-router` Helm chart documentation](https://github.com/llm-d/llm-d-router/blob/main/config/charts/README.md) and [HA reference recipes](https://github.com/llm-d/llm-d-router/tree/main/config/charts/examples/ha)
