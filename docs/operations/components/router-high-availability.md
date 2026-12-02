# Router High Availability

Every request to an llm-d endpoint passes through the llm-d Router. This page covers running more than one Endpoint Picker (EPP) replica: which replicas serve, how they share state, how they enter and leave rotation, and what happens when none answers. For container sizing, see [Router Operations](router.md).

The values on this page are for the `llm-d-router-standalone` chart unless a section says otherwise. The `p2p-syncer`, `redis-syncer` and `k8s-peer-discovery` plugins are **Alpha** and need `router.epp.flags.allow-experimental-plugins: true`.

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
| Routing throughput with more replicas | 2.0x at 2 replicas, 2.7x at 3, 3.5x at 4 | Unchanged | Unchanged | Unchanged |
| EPP workload | Deployment | StatefulSet | StatefulSet | Deployment |
| Autoscaling the EPP | Yes | No | No | No |
| Where it runs | Standalone or gateway mode | Standalone with `router.proxy.mode: service` | Gateway mode on GKE | Standalone or gateway mode |

The failover times and throughput factors come from the router's [operations guide](https://github.com/llm-d/llm-d-router/blob/main/docs/operations.md#4-high-availability-ha).

**All-active** has no failover step, and it is the only mode where more replicas add routing capacity. Use it when one EPP cannot carry the request rate, or when losing a replica must leave routing unchanged. Its replicas make the same decisions as one router only when they see the same state; see [Check What the Scheduling Profile Holds](#check-what-the-scheduling-profile-holds).

```yaml
router:
  epp:
    replicas: 2
    haMode: all-active
```

**Priority routing** keeps one set of replicas serving and the rest warm. The proxies address each EPP pod by name and place it in an Envoy priority level, so a failed connection to a primary moves requests to the standbys. Use it when the profile holds state that replicas cannot share, such as flow-control queues, and one EPP can carry the request rate.

```yaml
router:
  proxy:
    mode: service
    priorityRouting:
      enabled: true
      primaryReplicas: 1
      standbyReplicas: 1
```

**GKE preferred backends** does the same in gateway mode on GKE; see [Preferred Backends](../../infrastructure/gateway/gke.md#option-b-high-availability-with-preferred-backends).

**Leader election** is what the chart selects when `router.epp.replicas` is above 1 and no other mode is set. The replicas contend for a `coordination.k8s.io/Lease`, and only the holder passes readiness. A failover waits for the lease to expire (`--ha-lease-duration`, 15 s by default), for the standby to become Ready, and for the Service to pick it up, so use a warm-standby mode where one is available.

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

A new replica's precise prefix index starts with what the model servers' replay buffers hold, so prefix-cache hit rates dip after a router rollout or a scale-up. See [Index recovery](../../../guides/precise-prefix-cache-routing/README.md#index-recovery).

## Share State Between Replicas

A producer plugin with `syncCrossReplicaState: true` (the default) hands its per-endpoint values to the syncer named in `dataLayer.crossReplica.syncerPluginRef`. Each replica publishes its values every `syncInterval` and adds its peers' latest values to its own when it reads them. With no syncer configured, the same plugins run on local state.

The router has two syncers:

| | `p2p-syncer` | `redis-syncer` |
| --- | --- | --- |
| Transport | One gRPC stream from each replica to each peer | A Redis 7.4+ server that you provision |
| Needs | Peer discovery, and a peer port that only EPP pods can reach | A Redis address, and optionally a password Secret |
| `syncInterval` | Short, such as 20 ms. Changed values go out every tick, unchanged ones at least every `refreshInterval` (100 ms by default) | 200 ms by default |
| A replica stops | Its values count for `stateTTL` (2 s by default) after its last message | Its values expire `stateTTL` (2 s by default) after its last write |
| The transport is down | Each side drops the values of peers it cannot reach after `stateTTL` | Each replica keeps the last peer values it read |
| Request-level coordination | No | Yes |
| Security | No TLS, no authentication; isolate the port with a NetworkPolicy | No TLS, optional password |
| Peer limit | 64 replicas | None |

Both syncers are eventually consistent. Two replicas can place requests on the same endpoint before either sees the other's; with the `p2p-syncer` that window is one `syncInterval` plus a network hop. Treat shared load as a scheduling signal. It sets no cluster-wide admission limit.

### Redis syncer

`crossReplica.enabled` in the chart selects all-active mode and adds the `redis-syncer` to the plugin config:

```yaml
router:
  epp:
    replicas: 2
    crossReplica:
      enabled: true
      redis:
        address: redis.example:6379
```

The chart does not deploy Redis. See the [`redis-syncer` README](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/framework/plugins/datalayer/cross_plugin/redis/README.md) for authentication and timing.

### Peer-to-peer syncer

The `p2p-syncer` needs no external store. Set it in the EPP plugin config together with a peer discovery plugin, and add the peer port to the EPP pods:

```yaml
router:
  epp:
    replicas: 2
    haMode: all-active
    flags:
      allow-experimental-plugins: true
    podLabels:
      llm-d.ai/router-peers: my-router
    env:
      - name: POD_IP
        valueFrom:
          fieldRef:
            fieldPath: status.podIP
    extraContainerPorts:
      - name: peer
        containerPort: 9005
        protocol: TCP
```

```yaml
plugins:
  - type: k8s-peer-discovery
    name: router-peers
    parameters:
      selector: "llm-d.ai/router-peers=my-router"
      port: "9005"
      namespace: my-namespace
  - type: p2p-syncer
    parameters:
      port: "9005"
      stateTTL: 2s
dataLayer:
  discovery:
    peers:
      pluginRef: router-peers
  crossReplica:
    syncerPluginRef: p2p-syncer
    syncInterval: 20ms
```

[`k8s-peer-discovery`](https://github.com/llm-d/llm-d-router/blob/main/docs/peer-discovery.md) lists the Ready Pods in the router's namespace that match `selector`, leaving out its own pod (by `POD_IP`). `namespace` must be the namespace the router runs in, or the EPP fails at startup. A new replica joins its peers once it is Ready. A draining replica is unready, so its peers stop sending to it, and it keeps sending its own values until it exits.

Restrict the peer port to the EPP pods with a NetworkPolicy. See the [`p2p-syncer` README](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/framework/plugins/datalayer/cross_plugin/p2p/README.md) for connection limits and network partitions.

### Request-level coordination

During a [safe rollout](../disaggregation/safe-rollouts.md), the `disaggregatedset-rollout-screener` keeps all stages of a request on one revision. When separate replicas can handle the stages of one request in parallel, they agree on the revision through the syncer: the first replica to choose stores it under the request ID, and the others read it. The `redis-syncer` supports this, and the `p2p-syncer` does not.

With the `p2p-syncer`, set `revisionGating.disableCoordination: true` on the screener. This is safe for sequential P/D, where prefill chooses the revision and the coordinator forwards it to decode in the `x-llm-d-disagg-revision` header. The EPP fails at startup when a configured plugin needs coordination and the syncer cannot provide it.

## Keep Unready Replicas Out of Rotation

The EPP serves gRPC health on `router.epp.grpcHealthPort` (9003), and the Kubernetes readiness probe reads the same port. A new replica reports serving once it has loaded the InferencePool's endpoints and the initial state of its other watches, so it takes requests only with a complete endpoint list. It reports `NOT_SERVING` as soon as it starts draining.

In all-active service mode the proxies resolve the headless `<release>-epp-discovery` Service, which lists the Ready EPP pods, and spread `ext_proc` streams across them. Each proxy also health-checks each EPP pod:

| Setting | Default | Effect |
| --- | --- | --- |
| `router.proxy.healthCheckInterval` | `10s` | Time between checks of one EPP pod. |
| `router.proxy.healthCheckTimeout` | `2s` | Time one check may take. |
| `router.proxy.healthCheckUnhealthyThreshold` | `3` | Failed checks before a proxy stops using the pod. |
| `router.proxy.healthCheckHealthyThreshold` | `1` | Passing checks before a proxy uses it again. |

**A deleted replica** sleeps 5 s (`preStop`), then starts draining on `SIGTERM`. Its readiness fails, the proxies stop using it within 30 s, and it keeps answering `ext_proc` for `--drain-timeout`. The chart sets `--drain-timeout=45s` wherever the proxies health-check the EPP, so the drain outlasts the checks; raise both together. Requests the replica had queued in flow control get a retryable `503`. See [Graceful Shutdown & Draining](../lifecycle/graceful-shutdown.md).

**A crashed replica** stays in rotation until its health checks fail, up to 30 s with the defaults, and requests sent to it meanwhile can fail. Lower `healthCheckInterval` or `healthCheckUnhealthyThreshold` to shorten that window.

## Fail Open When No Replica Answers

With `router.proxy.failOpen: true`, the chart default, Envoy sends a request straight to a model server pod once its health checks mark every EPP replica unhealthy. Until then, a request whose `ext_proc` stream fails after Envoy sent the body gets a `500`. In gateway mode the InferencePool's [`failureMode`](../../architecture/router/inferencepool.md) (`FailOpen` or `FailClose`) sets the same behavior.

A request that fails open gets no prefix-cache affinity, no load-aware placement and no flow control. With all-active replicas this happens only when every replica is gone. With leader election it also happens during every failover. Set `failOpen: false` when clients retry and an error costs less than an unscheduled request.

## Flow Control with Several Replicas

Each serving replica runs its own flow controller. Queues, fairness accounting and queue limits are per replica, so priority and fairness hold within each replica's share of the traffic, and N replicas can together queue N times each limit.

How much the replicas dispatch together depends on the saturation detector:

- `utilization-detector` reads model server metrics, which include every replica's requests and lag by the scrape interval.
- `concurrency-detector` reads an `inflight-load-producer`. With a syncer, that load includes the other replicas' requests, about two `syncInterval`s late. Without one, each replica dispatches up to the full pool capacity.
- To keep total dispatch within pool capacity whatever the syncer does, give each replica a fixed share: point `concurrency-detector` at a producer with `syncCrossReplicaState: false` and divide `maxConcurrency` by the number of replicas.

`flowControl.crossReplica` publishes each replica's queued requests and bytes per priority band to its peers. Dispatch does not read those values. When priority and fairness must hold across all traffic, run one serving replica with priority routing. The router's [flow control README](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/flowcontrol/README.md#multiple-active-replicas) has the configuration.

## Survive Disruptions and Rollouts

Run the proxies in their own Deployment (`router.proxy.mode: service`) so that proxy and EPP pods scale, roll and fail independently. In the default sidecar mode each EPP pod carries its own Envoy, and one pod failure takes both.

```yaml
router:
  epp:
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
- **Rollouts.** In all-active mode and under autoscaling, the chart rolls the EPP with `maxUnavailable: 0` and `maxSurge: 1`, so a new replica is Ready before an old one drains. A leader-elected Deployment defaults to `Recreate`. `router.epp.minReadySeconds` holds each new replica before the rollout moves on.
- **Placement.** Set `topologySpreadConstraints` on both tiers so that a node or zone failure takes one replica of each.
- **Proxy shutdown.** A deleted proxy pod leaves the Service's endpoints and keeps serving through its `preStop` sleep (5 s by default, `router.proxy.lifecycle`). Envoy cuts any request still running when it exits, so size the sleep and `terminationGracePeriodSeconds` to the longest request that should survive a rollout.

## Autoscale the Router

The chart creates a HorizontalPodAutoscaler for the EPP only in all-active mode, and `router.epp.replicas` is then ignored. In service mode `router.proxy.autoscaling` scales the proxies the same way.

```yaml
router:
  epp:
    haMode: all-active
    autoscaling:
      enabled: true
      minReplicas: 2
      maxReplicas: 6
      targetCPUUtilizationPercentage: 80
```

Peers discover a new replica once it is Ready, and a removed replica drains like any deleted pod. Each replica keeps its own prefix index and a subscriber per model server pod, so index memory and event processing grow with the replica count. See [Router Operations](router.md) for target utilization and sizing.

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
