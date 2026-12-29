# Topology-Aware P/D Colocation

Disaggregated prefill and decode (P/D) transfers KV-cache blocks from a prefill pod to a decode pod on every disaggregated request.
Transfer bandwidth drops sharply across interconnect boundaries, from NVLink inside a host or NVL72 rack down to cross-rack network hops.
By default, the router treats prefill and decode pods as flat pools and can pair endpoints across domains.

Use the router topology plugins to pair prefill and decode pods inside the same locality domain.
For prefix-cache-heavy workloads, use `prefill-first` scheduling.
The router picks the prefill pod by KV-cache locality and colocates decode in the same domain.

## Prerequisites

* **Experimental plugins enabled.** The `topology-extractor`, `topology-affinity-filter`, `topology-affinity-scorer`, and `topology-stamp-handler` plugins are **Alpha**.
  Set `router.epp.flags.allow-experimental-plugins: true` in your Helm values for the `llm-d-router-standalone` chart.
* **Pod topology labels.** The `topology-extractor` plugin reads labels from `Pod` objects instead of `Node` objects.
  When the hostname pod label is absent, `topology-extractor` uses `spec.nodeName`.
  The `rack`, `zone`, and `region` fields have no node-label fallback and require pod labels.
* **Domain placement (multi-slice deployments).** When you deploy with `DisaggregatedSet`, enable `placementPolicy` so each slice maps to one physical interconnect domain.
  See [Pinning Slices to Accelerator Domains](./disaggregatedset.md#pinning-slices-to-accelerator-domains-placement-policy) for per-platform topology keys.

## Choosing a Stage Order (Single-EPP)

In single-EPP deployments, `disagg-profile-handler` supports two values for `stageOrder`:

| Stage order | Execution flow | When to use |
| --- | --- | --- |
| `prefill-first` | Runs `prefill` first, publishes the chosen prefill pod as `peer-endpoint`, then runs `decode` with topology affinity against it. | Maximize KV-cache hit rate on prefill pods and colocate decode in the same domain for fast KV transfer. |
| `decode-first` (default) | Runs `decode` first, consults `deciders.prefill`, publishes the chosen decode pod as `peer-endpoint`, then runs `prefill` with topology affinity against it. | Allow `prefix-based-pd-decider` to skip prefill when the chosen decode pod already holds the cached prompt. |

> [!NOTE]
> `disagg-profile-handler` rejects `deciders.prefill` at startup when `stageOrder` is `prefill-first`.
> In `prefill-first` mode, the router runs the `prefill` profile on every P/D route when you configure a `prefill` profile.

## Configuring Topology Extraction

The `topology-extractor` plugin populates the `Topology` attribute on each endpoint from pod labels:

| Parameter | Default pod label | Fallback |
| --- | --- | --- |
| `hostname` | `kubernetes.io/hostname` | `spec.nodeName` |
| `rack` | `topology.kubernetes.io/rack` | None |
| `zone` | `topology.kubernetes.io/zone` | None |
| `region` | `topology.kubernetes.io/region` | None |

Match the label key to your interconnect boundary:

* **Switched 8-GPU hosts (HGX/DGX):** Leave `hostname` unset so `topology-extractor` uses `spec.nodeName`.
* **DisaggregatedSet slices:** Set `hostname: disaggregatedset.x-k8s.io/slice` so `host` affinity matches pods in the same slice.
* **Rack-scale NVLink domains (such as GB200 NVL72):** Copy the NVLink domain label onto pods.
  Map that label to `hostname` for the top `1.0` score tier, or map it to `rack` with `minAffinity: rack` on the filter.

## Choosing Filter, Scorer, or Both

Two scheduling plugins read the `Topology` attribute and compare each candidate against the peer pod from the first stage:

* **`topology-affinity-filter`:** Keeps only candidates at `minAffinity` or tighter (`host`, `rack`, `zone`, or `region`, default `host`).
  When no candidate meets `minAffinity`, or when topology data is absent, the filter fails open and returns all candidates.
* **`topology-affinity-scorer`:** Grades each candidate by KV transfer proximity: `host: 1.00`, `rack: 0.20`, `zone: 0.05`, `region: 0.02`, `none: 0.00`.
  When no peer or candidate topology exists, the scorer returns `0.00` for every candidate.

Combine both plugins on the second stage.
The filter enforces domain colocation while matching pods are available, and the scorer breaks ties if the filter fails open.

## Single-EPP Setup (`prefill-first`)

This Helm values fragment configures `llm-d-router-standalone` to pick a prefill pod by prefix-cache locality and token load, then colocate decode in the same domain:

```yaml
router:
  epp:
    # Keep a single replica when using local inflight-load and approx-prefix-cache producers.
    replicas: 1
    flags:
      allow-experimental-plugins: true
    pluginsConfigFile: "pd-topology-prefill-first.yaml"
    pluginsCustomConfig:
      pd-topology-prefill-first.yaml: |
        apiVersion: llm-d.ai/v1
        kind: EndpointPickerConfig
        plugins:
        - type: disagg-profile-handler
          parameters:
            stageOrder: prefill-first
        - type: prefill-filter
        - type: decode-filter
        - type: topology-extractor
          parameters:
            # Remove parameters to match spec.nodeName on single-host NVLink nodes.
            hostname: disaggregatedset.x-k8s.io/slice
        - type: topology-affinity-filter
          name: decode-topology-filter
          parameters:
            minAffinity: host
        - type: topology-affinity-scorer
          name: decode-topology-scorer
        - type: approx-prefix-cache-producer
          parameters:
            maxPrefixTokensToMatch: 131072
        - type: inflight-load-producer
        - type: prefix-cache-affinity-filter
        - type: token-load-scorer
        - type: active-request-scorer
        - type: max-score-picker
        schedulingProfiles:
        # Stage 1: pick the prefill pod by KV-cache locality and prefill load.
        - name: prefill
          plugins:
          - pluginRef: prefill-filter
          - pluginRef: prefix-cache-affinity-filter
          - pluginRef: token-load-scorer
          - pluginRef: max-score-picker
        # Stage 2: colocate decode in the chosen prefill pod's domain.
        - name: decode
          plugins:
          - pluginRef: decode-filter
          - pluginRef: decode-topology-filter
          - pluginRef: decode-topology-scorer
            weight: 2
          - pluginRef: active-request-scorer
            weight: 1
          - pluginRef: max-score-picker
```

To use `decode-first` instead, omit `stageOrder` and configure `deciders.prefill` on `disagg-profile-handler`.
Place `topology-affinity-filter` and `topology-affinity-scorer` in the `prefill` profile.
See the router's [sample decode-first topology config](https://github.com/llm-d/llm-d-router/blob/main/test/e2e/artifacts/config/pd-topology-epp-config.yaml).

## Coordinator Setup

When a request disaggregates through [Coordinator Disaggregation](../../../guides/coord-disaggregation/README.md), the Coordinator runs prefill before decode.
Because prefill and decode run as separate EPP calls, pass the prefill pod's topology across the wire in the `x-llm-d-peer-topology` header:

1. **Prefill EPP:** Add `topology-extractor` and `topology-stamp-handler` to write `x-llm-d-peer-topology` onto the prefill response headers.
   In a shared Coordinator EPP (`header-profile-handler`), set `profileName: prefill`.
   In a dedicated prefill EPP, omit `profileName`.
2. **Coordinator:** No extra Coordinator flag is required.
   The Coordinator strips client-supplied `x-llm-d-peer-topology` headers at ingress, forwards the prefill value to decode, and removes the header before the client response.
3. **Decode EPP:** Add `topology-extractor`.
   Set `peerTopologyHeader: x-llm-d-peer-topology` on `topology-affinity-filter` and `topology-affinity-scorer` in the decode scheduling profile.

> [!WARNING]
> Set `peerTopologyHeader: x-llm-d-peer-topology` only on a decode EPP that is reachable exclusively through the Coordinator.
> The plugin trusts the header without verifying its origin.
> Direct client access allows topology spoofing.

These fragments show a shared Coordinator EPP (`header-profile-handler`).
For separate role-scoped EPPs, omit `profileName` and `decode-filter` and attach the plugins to the `default` profile.

### Prefill EPP Fragment

```yaml
plugins:
- type: topology-extractor
  parameters:
    hostname: disaggregatedset.x-k8s.io/slice
- type: topology-stamp-handler
  name: prefill-topology-stamp
  parameters:
    profileName: prefill
```

### Decode EPP Fragment

```yaml
plugins:
- type: topology-extractor
  parameters:
    hostname: disaggregatedset.x-k8s.io/slice
- type: topology-affinity-filter
  name: decode-topology-filter
  parameters:
    minAffinity: host
    peerTopologyHeader: x-llm-d-peer-topology
- type: topology-affinity-scorer
  name: decode-topology-scorer
  parameters:
    peerTopologyHeader: x-llm-d-peer-topology
schedulingProfiles:
- name: decode
  plugins:
  - pluginRef: decode-filter
  - pluginRef: decode-topology-filter
  - pluginRef: decode-topology-scorer
    weight: 2
  - pluginRef: active-request-scorer
    weight: 1
  - pluginRef: max-score-picker
```

## Verification

1. Confirm that the target pod labels exist on both prefill and decode pods:

   ```bash
   kubectl get pods -n ${NAMESPACE} -L disaggregatedset.x-k8s.io/slice
   ```

2. Check the EPP startup logs to confirm that `topology-extractor` and the topology plugins loaded without missing-dependency warnings.
3. Confirm that `disagg-profile-handler` records `decision_type="prefill-decode"` in `llm_d_epp_disagg_decision_total`.
   To verify individual requests, inspect EPP traces or debug logs for matching topology labels on prefill and decode.

## Reference Documentation

* [Disaggregation Profile Handler (`llm-d-router`)](https://github.com/llm-d/llm-d-router/blob/main/docs/disaggregation.md#profile-handler-configuration)
* [Topology Attributes (`topology-extractor`)](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/framework/plugins/datalayer/attribute/topology/README.md)
* [Topology Affinity Filter](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/framework/plugins/scheduling/filter/topologyaffinity/README.md)
* [Topology Affinity Scorer](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/framework/plugins/scheduling/scorer/topologyaffinity/README.md)
* [Topology Stamp Handler](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/framework/plugins/requesthandling/responsereceived/topologystamp/README.md)
