# Router High Availability

Every request to an llm-d endpoint passes through the llm-d Router, so the endpoint is as available as the router is. This page covers the router's high-availability features: the modes for running more than one Endpoint Picker (EPP) replica, how replicas share the state they schedule on, how a replica enters and leaves rotation, and what happens when no replica is reachable. For container sizing, see [Router Operations](router.md).

The values on this page are for the `llm-d-router-standalone` chart unless a section says otherwise. The `p2p-syncer`, `redis-syncer` and `k8s-peer-discovery` plugins are **Alpha** and need `router.epp.flags.allow-experimental-plugins: true`.

## Overview

The router has two parts, and they fail differently:

- **The proxy** (Envoy, or a Gateway API implementation in gateway mode) takes the client connection, asks the EPP where to send the request over an `ext_proc` stream, and forwards it. It holds connections and nothing else, so any proxy pod can take any request.
- **The EPP** picks a model server for each request. It holds state: the set of model server endpoints, prefix-cache indexes, the in-flight load on each endpoint, and, when flow control is on, queued requests.

A second proxy is a matter of replicas. A second EPP replica raises the questions the rest of this page answers, because of that state.

| Feature | What it does | Where it is set |
| --- | --- | --- |
| [HA modes](#choose-an-ha-mode) | Decide which EPP replicas serve: all of them, a primary with warm standbys, or a lease holder. | `router.epp.haMode`, `router.proxy.priorityRouting` |
| [State sharing](#share-state-between-replicas) (Alpha) | Replicas share per-endpoint in-flight load and approximate prefix state. | `dataLayer.crossReplica` with `p2p-syncer` or `redis-syncer` |
| [Health-checked rotation and drain](#keep-unready-replicas-out-of-rotation) | The proxies pick only EPP replicas that report serving, and a stopping replica leaves rotation before it stops answering. | `router.proxy.healthCheck*`, `--drain-timeout` |
| [Fail-open](#fail-open-when-no-replica-answers) | With no EPP replica reachable, requests go to a model server without a scheduling decision. | `router.proxy.failOpen`, `router.inferencePool.failureMode` |
| [Disruption budgets and rollout strategy](#survive-disruptions-and-rollouts) | One pod per tier down at a time, and a new pod Ready before an old one stops. | `podDisruptionBudget`, `deploymentStrategy` |
| [Autoscaling](#autoscale-the-router) | A HorizontalPodAutoscaler for the EPP in all-active mode, and for the proxies. | `router.epp.autoscaling`, `router.proxy.autoscaling` |

## Choose an HA Mode

The router runs more than one EPP replica in four ways. They differ in which replicas serve:

| | All-active | Priority routing | GKE preferred backends | Leader election |
| --- | --- | --- | --- | --- |
| Replicas that serve | All | The primaries; standbys when a primary fails | The preferred tier; the default tier on failure or over capacity | The lease holder |
| A replica that is not serving | None | Ready and synced | Ready and synced | Not Ready until it holds the lease |
| When a serving replica fails | The other replicas keep serving | Standbys take over in under 1 s | The default tier takes over in about 3 s | A standby serves after 10 to 30 s; requests fail open meanwhile |
| Routing throughput with more replicas | 2.0x at 2 replicas, 2.7x at 3, 3.5x at 4 | Unchanged | Unchanged | Unchanged |
| EPP workload | Deployment | StatefulSet | StatefulSet | Deployment |
| Autoscaling the EPP | Yes | No | No | No |
| Where it runs | Standalone or gateway mode | Standalone with `router.proxy.mode: service` | Gateway mode on GKE | Standalone or gateway mode |

The failover times and scaling factors come from the router's [operations guide](https://github.com/llm-d/llm-d-router/blob/main/docs/operations.md#4-high-availability-ha).

**All-active** has no failover step, and it is the only mode where more replicas add routing capacity. Choose it when one EPP cannot carry the request rate, or when losing a replica must not change how requests are routed. It gives the decisions of a single router only when every replica sees the same state; see [Check What the Scheduling Profile Holds](#check-what-the-scheduling-profile-holds).

```yaml
router:
  epp:
    replicas: 2
    haMode: all-active
```

**Priority routing** keeps one set of replicas serving and the rest warm. The proxies address each EPP pod by name and place it in an Envoy priority level; a failed connection to a primary moves requests to the standbys. Choose it when the profile holds state that replicas cannot share, such as flow-control queues, and one EPP has enough capacity.

```yaml
router:
  proxy:
    mode: service
    priorityRouting:
      enabled: true
      primaryReplicas: 1
      standbyReplicas: 1
```

**GKE preferred backends** is the same layout in gateway mode on GKE, where the load balancer's health checks do the failover. See [Preferred Backends](../../infrastructure/gateway/gke.md#option-b-high-availability-with-preferred-backends).

**Leader election** is what the chart selects for a fixed `router.epp.replicas` above 1 when no other mode is set. The replicas contend for a `coordination.k8s.io/Lease`, and only the holder passes readiness. Failover waits for the lease to expire (`--ha-lease-duration`, 15 s by default), the standby to become Ready, and the Service to pick it up. Prefer one of the warm-standby modes where it is available.

```yaml
router:
  epp:
    replicas: 2
    haMode: leader-elected
```

## Check What the Scheduling Profile Holds

An all-active router makes the same decision on every replica only when each replica sees the same state. Where a plugin's state comes from decides whether that holds:

| State | Plugins | Across all-active replicas |
| --- | --- | --- |
| None | `random-picker`, `session-affinity-filter` with `encoded_endpoint_header` | Nothing to share. |
| Model server endpoints | Every profile | Every replica watches the Kubernetes API. |
| Model server metrics | `queue-scorer`, `kv-cache-utilization-scorer` | Every replica scrapes every model server. |
| In-flight load per endpoint | `inflight-load-producer`, read by `token-load-scorer`, `active-request-scorer` and `prefix-cache-affinity-filter` | Shared through a syncer. Without one, a replica counts only the requests it scheduled. |
| Approximate prefix index | `approx-prefix-cache-producer` | A recent window of prefix hashes (`maxSyncedTokens`) is shared through a syncer. Without one, a replica learns prefixes only from the requests it routed, and hit rates drop. |
| Precise prefix index | `precise-prefix-cache-producer` | With `kvEventsConfig.discoverPods: true`, every replica subscribes to every model server pod and builds its own copy. No syncer is involved. |
| Session bindings | `session-affinity-filter` with `session_id` | Per replica, not shared. |
| Flow-control queues and fairness | [Flow control](../../architecture/router/flow-control.md) | Per replica, not shared. See [Flow Control with Several Replicas](#flow-control-with-several-replicas). |
| The rollout revision of a request | `disaggregatedset-rollout-screener` | Needs [request-level coordination](#request-level-coordination). |

A precise prefix index built by a new replica covers only what the model servers' replay buffers hold, so prefix-cache hit rates dip after a router rollout or a scale-up. See [Index recovery](../../../guides/precise-prefix-cache-routing/README.md#index-recovery).

## Share State Between Replicas

A producer plugin that shares state (`syncCrossReplicaState`, `true` by default) hands its per-endpoint value to the syncer named in `dataLayer.crossReplica.syncerPluginRef`. A publisher sends the values every `syncInterval`, and on every read a replica adds its peers' values to its own live value. With no syncer configured, the same plugins run on local state.

The router has two syncers:

| | `p2p-syncer` | `redis-syncer` |
| --- | --- | --- |
| Transport | One gRPC stream from each replica to each peer | A Redis 7.4+ server that you provision |
| What it needs | Peer discovery, and a peer port that only EPP pods can reach | A Redis address, and optionally a password Secret |
| `syncInterval` | Short intervals such as 20 ms; a tick sends the values that changed, and an unchanged value at least every `refreshInterval` (100 ms by default) | 200 ms by default |
| A replica that stops | Its values count for `stateTTL` (2 s by default) after its last message | Its values expire `stateTTL` (2 s by default) after its last write |
| The transport is down | Each side counts local state for the replicas it cannot reach, after `stateTTL` | A replica keeps the last peer state it read until Redis is reachable again |
| Request-level coordination | No | Yes |
| Transport security | No TLS, no authentication; isolate the port with a NetworkPolicy | No TLS, optional password |
| Peer limit | 64 replicas | None |

Sharing is eventually consistent with either syncer. Two replicas can each place a request on the same endpoint before either has seen the other's request; with the `p2p-syncer` that window is one `syncInterval` plus a network hop. Shared load is a scheduling signal and does not act as a cluster-wide admission quota.

### Redis syncer

The chart wires the `redis-syncer` from values. `crossReplica.enabled` selects all-active mode and adds the syncer to the plugin config:

```yaml
router:
  epp:
    replicas: 2
    crossReplica:
      enabled: true
      redis:
        address: redis.example:6379
```

The chart does not deploy Redis. During a Redis outage the EPP keeps scheduling with the last peer state it read. See the [`redis-syncer` README](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/framework/plugins/datalayer/cross_plugin/redis/README.md) for authentication and timing.

### Peer-to-peer syncer

The `p2p-syncer` needs no store. It is set in the EPP plugin config together with a peer discovery plugin, and the peer port is added to the EPP pods:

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

[`k8s-peer-discovery`](https://github.com/llm-d/llm-d-router/blob/main/docs/peer-discovery.md) watches the Pods in the router's namespace and keeps the ones that match `selector`, are Ready, and are not this pod (by `POD_IP`). Its `namespace` must be the namespace the router runs in; the EPP fails at startup otherwise. A new replica joins the peer set once it is Ready. A draining replica is unready, so its peers stop sending to it, while it keeps sending its own values until it exits.

The peer port has no TLS and no authentication. Restrict it to the EPP pods with a NetworkPolicy. The [`p2p-syncer` README](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/framework/plugins/datalayer/cross_plugin/p2p/README.md) describes connection limits and behavior during a network partition.

### Request-level coordination

Some decisions must be the same on every replica for one request, whichever replica handles it. A syncer with `GetOrSet` stores the first value written for a request identifier, and every replica reads that value. The `disaggregatedset-rollout-screener` uses it to keep the stages of a request on one revision during a rollout; see [Safe Rollouts](../disaggregation/safe-rollouts.md).

The `redis-syncer` supports it. The `p2p-syncer` does not, and the EPP fails at startup when a configured plugin requires it. With the `p2p-syncer`, the screener needs `revisionGating.disableCoordination: true`, which is right only for sequential P/D.

## Keep Unready Replicas Out of Rotation

The EPP serves gRPC health on its own port (`router.epp.grpcHealthPort`, 9003). It reports serving once it has synced the InferencePool and every notification source has processed its initial events, so a new replica takes requests only with a complete endpoint list. It reports `NOT_SERVING` as soon as it starts draining. The Kubernetes readiness probe reads the same port.

In all-active service mode the proxies resolve the headless `<release>-epp-discovery` Service, which lists the Ready EPP pods, and load-balance `ext_proc` streams across them. Each proxy also checks each EPP pod's health port itself:

| Setting | Default | Effect |
| --- | --- | --- |
| `router.proxy.healthCheckInterval` | `10s` | Time between checks of one EPP pod. |
| `router.proxy.healthCheckTimeout` | `2s` | Time one check may take. |
| `router.proxy.healthCheckUnhealthyThreshold` | `3` | Failed checks before a proxy stops picking the pod. |
| `router.proxy.healthCheckHealthyThreshold` | `1` | Passing checks before a proxy picks it again. |

**A replica that is deleted** sleeps 5 s (`preStop`), then starts draining on `SIGTERM`: readiness fails, the proxies' health checks stop picking it within 30 s, and it keeps answering `ext_proc` for `--drain-timeout`. The chart sets `--drain-timeout=45s` wherever the proxies check the health port, so the drain outlasts the health checks; raise it with them. Requests the replica had queued in flow control are rejected with a retryable `503`. See [Graceful Shutdown & Draining](../lifecycle/graceful-shutdown.md).

**A replica that crashes** stays in rotation until its health checks fail, up to 30 s with the defaults. Requests sent to it in that window can fail. Lower `healthCheckInterval` or `healthCheckUnhealthyThreshold` to shorten the window.

## Fail Open When No Replica Answers

With `router.proxy.failOpen: true`, the chart default, a request that the EPP did not schedule goes to a fallback cluster over the model server pods. Envoy fails open with the full request body once its health checks mark every EPP replica unhealthy. Before that, a request whose `ext_proc` stream fails after Envoy sent the body fails with `500`. In gateway mode the InferencePool's [`failureMode`](../../architecture/router/inferencepool.md) (`FailOpen` or `FailClose`) sets the same behavior.

A request that fails open gets no prefix-cache affinity, no load-aware placement and no flow control. With all-active replicas, fail-open covers the case where every replica is gone. With leader election it also carries every request during a failover. Set `failOpen: false` when clients retry and an error costs less than a request placed without a decision.

## Flow Control with Several Replicas

Each serving replica runs its own flow controller. Queues, fairness accounting and the queue capacity limits are per replica, so priority and fairness hold within each replica's share of the traffic, and N replicas can together queue up to N times each limit.

How much the replicas dispatch together depends on the saturation detector:

- `utilization-detector` reads model server metrics, which count the requests of every replica and lag by the scrape interval.
- `concurrency-detector` reads an `inflight-load-producer`. With a syncer, that load includes the other replicas' requests, behind by about two `syncInterval`s. Without a syncer, each replica dispatches up to the full pool capacity.
- A fixed share per replica keeps total dispatch within the pool capacity whatever the syncer does: point `concurrency-detector` at a producer with `syncCrossReplicaState: false` and divide `maxConcurrency` by the number of replicas.

`flowControl.crossReplica` publishes each replica's queued requests and bytes per priority band to its peers through any syncer. The published values do not change dispatch on their own. The router's [flow control README](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/flowcontrol/README.md#multiple-active-replicas) has the configuration. When priority and fairness must hold across all traffic, run one serving replica with priority routing.

## Survive Disruptions and Rollouts

Run the proxies in their own Deployment (`router.proxy.mode: service`) so that proxy and EPP pods scale, roll and fail independently. In the default sidecar mode each EPP pod carries its own Envoy, and losing the pod loses both.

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

- **PodDisruptionBudgets** are off by default. With `minAvailable: 1`, a node drain evicts one pod of a tier and waits for its replacement. The chart rejects `minAvailable` with fewer than two replicas, which would block every drain.
- **Rollout strategy.** In all-active mode and under autoscaling the chart rolls the EPP Deployment with `maxUnavailable: 0` and `maxSurge: 1`, so a new replica is Ready before an old one starts draining. A leader-elected Deployment defaults to `Recreate`. `router.epp.minReadySeconds` holds each new replica for a while before the rollout moves on.
- **Placement.** Set `topologySpreadConstraints` on both tiers so that a node or zone failure takes one replica of each.
- **Proxy shutdown.** A deleted proxy pod leaves the Service's endpoints, and the `preStop` sleep (5 s by default, `router.proxy.lifecycle`) keeps it serving meanwhile. A request that is still running when Envoy exits is cut, so size the sleep, and `terminationGracePeriodSeconds` with it, to the longest request that should survive a rollout.

## Autoscale the Router

The chart creates a HorizontalPodAutoscaler for the EPP only in all-active mode: standbys in the other modes are either not Ready or addressed by fixed StatefulSet names. `router.epp.replicas` is then ignored. A separate HorizontalPodAutoscaler scales the proxies in service mode.

```yaml
router:
  epp:
    haMode: all-active
    autoscaling:
      enabled: true
      minReplicas: 2
      maxReplicas: 6
      targetCPUUtilizationPercentage: 80
  proxy:
    mode: service
    autoscaling:
      enabled: true
      minReplicas: 2
      maxReplicas: 6
```

A replica added by a scale-up is discovered by its peers once it is Ready. Every replica keeps its own prefix index and a subscriber per model server pod, so index memory and event processing are paid per replica. A replica removed by a scale-down drains like any deleted pod. See [Router Operations](router.md) for target utilization and sizing.

## Monitor State Sharing

Each EPP replica reports what it publishes to its peers. The series exist only while a syncer is configured:

| Metric | Use |
| --- | --- |
| `llm_d_epp_cross_replica_publishes_total{outcome}` | Values handed to the syncer, as `success`, `error` or `timeout`. |
| `llm_d_epp_cross_replica_last_publish_timestamp_seconds` | Time of the last publish cycle with no failure. Its age bounds how stale this replica's load can look to its peers. |
| `llm_d_epp_cross_replica_publish_cycle_duration_seconds` | Time one publish cycle takes. A cycle longer than `syncInterval` delays the next one. |

A syncer that is failing for a replica shows as:

```promql
sum by (pod, state_key) (rate(llm_d_epp_cross_replica_publishes_total{outcome=~"error|timeout"}[5m])) > 0
```

The metrics cover the publish side. `llm_d_epp_request_total` per pod shows how the proxies spread requests over the replicas. See [Router (EPP) Metrics](../observability/router-metrics.md).

## Additional Resources

- [Router Operations](router.md)
- [Graceful Shutdown & Draining](../lifecycle/graceful-shutdown.md)
- [Readiness Probes](../lifecycle/readiness-probes.md)
- [Proxy](../../architecture/router/proxy.md) and [Endpoint Picker (EPP)](../../architecture/router/epp.md)
- [`llm-d-router` operations guide](https://github.com/llm-d/llm-d-router/blob/main/docs/operations.md)
