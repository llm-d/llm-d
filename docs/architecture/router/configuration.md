# Configuration

The `EndpointPickerConfig` is the central configuration for the Endpoint Picker (EPP), defining the graph of plugins and parameters that drive request handling, flow control, and scheduling decisions.

The configuration text has the following form:

```yaml
apiVersion: llm-d.ai/v1
kind: EndpointPickerConfig
plugins:
- ....
- ....
featureGates:
  ...
requestHandler:
  ...
flowControl:
  ...
schedulingProfiles:
- ....
- ....
dataLayer:
  ...
metrics:
  ...
```

> [!IMPORTANT]
> While the configuration syntax looks like a Kubernetes Custom Resource, it is **not** a Kubernetes CRD. The configuration is not reconciled by a controller and is only read on startup. Updating the configuration requires a restart of the EPP.

Use `apiVersion: llm-d.ai/v1` for new configurations. The router still accepts `llm-d.ai/v1alpha1`, but reports it as deprecated at startup and plans to remove support in a later release. When migrating, move `dataLayer.discovery.pluginRef` to `dataLayer.discovery.endpoints.pluginRef`. Rename `dataLayer.crossReplicaSyncerPluginRef` to `dataLayer.crossReplica.syncerPluginRef`, `dataLayer.crossReplicaSyncInterval` to `dataLayer.crossReplica.syncInterval`, and `dataLayer.crossReplicaPublishTimeout` to `dataLayer.crossReplica.publishTimeout`.

- **Metadata**: The first two lines of the configuration are constant (`apiVersion` and `kind`) and must appear as is.
- **Plugins**: Defines the set of plugins that will be instantiated and their parameters.
- **Feature Gates**: Enables or disables specific experimental or optional features (such as Flow Control).
- **Request Handling**: Manages the full lifecycle of requests around the scheduling phase, spanning protocol parsing, state preparation via data producers, and final admission decisions.
- **Flow Control**: Manages pool defense and multi-tenancy by queuing requests at the gateway to enforce priority and fairness, while evaluating pool saturation to prevent overload (configured via the `flowControl` field, including its nested `saturationDetector`).
- **Scheduling**: Defines the profiles and plugins used to select the optimal model server candidate for each request (via Filter -> Score -> Pick lifecycle).
- **Data Layer**: Configures the backend sources and metrics collection used for smart scheduling decisions and observability.
- **Metrics**: Configures the bucket edges of the EPP's own streaming latency histograms.

## Configuration Mental Model: Plugins and Wiring

The `EndpointPickerConfig` forms a configuration **graph** that defines how the EPP operates across three layers:

- **Plugins (The Nodes)**: In the `plugins` section, you instantiate specific implementations (e.g., a custom scorer or a fairness policy) and provide their parameters.
- **Wiring (The Edges)**: In structural sections like `schedulingProfiles` or `flowControl`, you link these plugins by name to specific architectural roles (e.g., telling a profile to use a specific scorer).
- **Static Runtime Configuration**: Alongside the graph, flat configuration parameters (like `maxBytes` or `defaultRequestTTL`) set static operational limits and defaults for the runtime.

This design allows you to define a plugin once and reuse it across multiple profiles or priority bands without duplicating its parameters.

> [!NOTE]
> **Auto-Wiring**: Some subsystems support automatic binding. If a plugin is declared in the top-level `plugins` list and implements a specific Go interface (like `Admitter`, `DataProducer`, or advanced hooks like `PreRequest`, `ResponseHeaderProcessor`, and `ResponseBodyProcessor`), the system will automatically discover and bind it to its role without requiring an explicit edge in the structural configuration.

To ensure the integrity of this graph, the following **validation rules** apply across all layers:

- **Valid References**: Any field that references a plugin (e.g., `pluginRef` in `schedulingProfiles` or `flowControl.saturationDetector`) must reference a valid name defined in the top-level `plugins` section.
- **Unique Names**: All instances within lists that require naming (like `schedulingProfiles`) must have unique, non-empty names.
- **Data Dependencies**: The system validates that metrics extractors form a Directed Acyclic Graph (DAG) without circular dependencies, ensuring correct execution order.

## Using the `EndpointPickerConfig`

Use the `--config-file` command-line argument to specify the path to the configuration file. For example:

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ${EPP_NAME}
  ...
spec:
  ...
  template:
    ...
    spec:
      ...
      containers:
      - name: epp
        args:
        - --pool-name
        - "${POOL_NAME}"
        ...
        - --config-file
        - "/etc/epp/epp-config.yaml" # Typically mounted from a ConfigMap
```

If the configuration is passed as inline text, use the `--config-text` command-line argument. For example:

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ${EPP_NAME}
  ...
spec:
  ...
  template:
    ...
    spec:
      ...
      containers:
      - name: epp
        args:
        - --pool-name
        - "${POOL_NAME}"
        ...
        - --config-text
        - |
          apiVersion: llm-d.ai/v1
          kind: EndpointPickerConfig
          plugins:
          - type: prefix-cache-scorer
          - type: approx-prefix-cache-producer
            parameters:
              blockSizeTokens: 64
              maxPrefixTokensToMatch: 1280
              lruCapacityPerServer: 31250
          schedulingProfiles:
          - name: default
            plugins:
            - pluginRef: prefix-cache-scorer
              weight: 1 # Default
```

## Configuration Guide

### `plugins`

This section declares the set of plugins to be instantiated along with their parameters.

Each plugin can also be given a name, enabling the same plugin type to be instantiated multiple times, if needed (such as when configuring multiple scheduling profiles). Each entry in this section has the following form:

```yaml
- name: aName
  type: a-type
  parameters:
    param1: val1
    param2: val2
```

The fields in a plugin entry are:

- `name` which is optional, provides a name by which the plugin instance can be referenced. If this field is omitted, the plugin's type will be used as its name.
- `type` specifies the type of the plugin to be instantiated.
- `parameters` which is optional, defines the set of parameters used to configure the plugin in question. The actual set of parameters varies from plugin to plugin.

### `featureGates`

The `featureGates` section enables or disables optional or experimental features in the EPP. Each entry is a gate name, which enables the gate, or `name=true` / `name=false`. Gates that are not listed keep their default. An unknown gate name, or a value that is not a boolean, fails configuration loading.

```yaml
featureGates:
- flowControl
```

**Supported Feature Gates:**

- `flowControl`: Enables the Admission and Flow Control layer. This must be enabled to use the `flowControl` configuration section. Disabled by default.
- `haPopulateNonLeaderDatastore`: Runs the datastore reconcilers on non-leader replicas, so a request that reaches a standby replica is routed instead of being rejected with HTTP 503. Non-leaders still report not ready. Enabled by default; disable it with `haPopulateNonLeaderDatastore=false`.

#### Removing a Feature Gate

To ensure backward compatibility, a feature gate should usually be removed over two releases:

1. **First Release:** Mark the feature as stable and enable it by default, but keep the feature gate in the configuration as a deprecated, still-functional gate so existing configurations remain valid and operators retain a temporary rollback mechanism by disabling the feature if needed. During this phase, inform users (e.g., via release notes) that the feature gate is deprecated and will be removed in the next release.
2. **Second Release:** Completely remove the feature gate from the configuration and code.

### Request Handling

This section covers components that process requests and responses before they reach the scheduling phase, or after a backend has been selected.

> For full architectural details and a list of available parsers, admitters, and data producers, see the [Request Handling reference](request-handling.md).

The `requestHandler` section configures the parsers and the data producers that run before screeners, described below. Its other fields control what the EPP changes on a request: priority propagation, fairness-ID composition, stream usage reporting, input-control header forwarding, router-owned body field sanitization and trusted-caller authentication, and the allowed HTTP paths and gRPC methods. See [RequestHandlerConfig](../../api-reference/endpointpickerconfig.md#requesthandlerconfig) for each field and its default.

#### Parsers

The `requestHandler.parsers` section configures how the EPP understands protocol messages (e.g., OpenAI or vLLM payloads). By default, when `requestHandler.parsers` is unspecified, the EPP configures three built-in parsers, `openai-parser`, `anthropic-parser`, and `vllmhttp-parser`, instantiated automatically without `plugins` entries. A request is handled by the first configured parser that claims its path (for example `/v1/chat/completions` by `openai-parser`, `/v1/messages` by `anthropic-parser`, `/inference/v1/generate` by `vllmhttp-parser`).

Setting `parsers` replaces this default list. To use a non-default parser, you must first instantiate it in the `plugins` section and then reference its name in an entry of the `parsers` list:

```yaml
plugins:
- name: myParser
  type: vllmgrpc-parser
# ...
requestHandler:
  parsers:
  - pluginRef: myParser
```

#### Admitters & Data Producers

Admitters and Data Producers are specialized plugins that execute during the initial request processing phase:

- **Admitters** perform early checks to accept or reject requests before they enter the queue.
- **Data Producers** gather per request contextual information (like predicted latency or prefix cache status) required by downstream components.

As introduced in the [Mental Model](#configuration-mental-model-plugins-and-wiring), these plugins support automatic interface-based binding. This reduces boilerplate configuration that would otherwise be needed to wire them explicitly.

If an admitter or data producer plugin is declared in the top-level `plugins` list, the system automatically recognizes it by its capabilities at startup and binds it to the appropriate lifecycle hook:

- **Admitters**: Automatically bound if they implement the Go interface for admitting or rejecting requests early.
- **Data Producers**: Automatically bound if they implement the Go interface for gathering per-request data (like latency predictions) needed by other components.

To enable these plugins, simply list them in the `plugins` section:

```yaml
plugins:
- name: latency-admitter
  type: latency-slo-admitter
  parameters: ...
# Add the predicted latency data producer which does the computation of predicted latency. The predicted latency is consumed by the latency-slo-admitter.
- name: latency-producer
  type: predicted-latency-producer
  parameters: ...
```

They are automatically active and do not need to be referenced elsewhere in the configuration.

#### Data Producer Phases

Request control runs once per request, before any scheduling profile:

```text
Locate endpoints -> Data producers (request handling) -> Screeners -> Data producers (remaining) -> Admitters -> Scheduling profiles
```

Each data producer runs in exactly one of the two phases:

- **Request handling**: on every located endpoint, before screeners, so screeners can consume the data.
- **Remaining** (default): on the endpoints that survive screening, before admitters and scheduling profiles.

`requestHandler.dataProducers` lists the producers that run during request handling. Instantiate the producer in `plugins`, then reference it by name:

```yaml
plugins:
- name: tokenizer
  type: token-producer
# ...
requestHandler:
  dataProducers:
  - pluginRef: tokenizer
```

- A producer that is not listed also runs during request handling when a screener or a listed producer consumes its data, Required or Optional, directly or through other producers. This includes producers created automatically. For example, a screener that requires `PrefixCacheMatchInfo` moves `approx-prefix-cache-producer`, and the `token-producer` it consumes, to request handling without a `dataProducers` entry.
- A producer runs once per request. Data produced during request handling stays visible to screeners, the remaining producers, admitters, and scheduling profiles.
- The EPP fails to start when a `pluginRef` is undefined, listed twice, or not a data producer.
- Producers that run during request handling see every located endpoint, so their per-endpoint work grows with the endpoints the screeners remove. They also run for requests that screeners reject.
- At startup, the EPP logs `DataProducer runs before screeners` for each producer that runs during request handling. Their latency is recorded in `llm_d_epp_plugin_duration_seconds` with `extension_point="RequestHandlingDataProducer"`; the remaining producers use `extension_point="DataProducer"`.

---

### Flow Control

See [Flow Control](flow-control.md) for more architectural details on how the EPP's flow control layer works internally.

The `flowControl` section configures the EPP's Flow Control layer, which acts as a pool defense mechanism by buffering requests before they reach backend model servers. Flow Control implements a 3-tier dispatch hierarchy: **Priority → Fairness → Ordering**. For a visual breakdown of how this looks in practice, see the [Queuing Topology diagram in the Flow Control reference](flow-control.md#queuing-topology--the-3-tier-dispatch).

When flow control is enabled (via the `flowControl` feature gate), incoming requests are queued in memory and dispatched according to configured priority bands, fairness policies, and ordering policies. When the pool is saturated (as determined by the [saturation detector](#saturation-detector)), requests are held in the queue until capacity frees up.

The following example demonstrates a complete `EndpointPickerConfig` with flow control enabled, showing how to configure the `featureGates`, `plugins`, and `flowControl` sections (including the nested `saturationDetector`) to work together.

```yaml
apiVersion: llm-d.ai/v1
kind: EndpointPickerConfig

featureGates:
- flowControl

plugins:
- type: round-robin-fairness-policy
- type: fcfs-ordering-policy
- type: global-strict-fairness-policy
- type: utilization-detector
# ... other plugins ...

flowControl:
  maxBytes: 0 # Default: unlimited
  maxRequests: 0 # Default: unlimited
  defaultRequestTTL: "60s" # Default: 60s. "0s" disables the queue-wait bound
  noEndpointRequestTTL: "60s" # Default: follows defaultRequestTTL, or 60s if neither is set
  enableEviction: false # Default: in-flight eviction disabled

  saturationDetector:
    pluginRef: utilization-detector # Default

  defaultPriorityBand:
    maxBytes: "1G" # Default
    maxRequests: 5000 # Default
    orderingPolicyRef: fcfs-ordering-policy # Default
    fairnessPolicyRef: global-strict-fairness-policy # Default

  priorityBands: # Only showing overrides; fields not specified inherit from defaults
  - priority: 100
    maxBytes: "5Gi"
    maxRequests: 500
    fairnessPolicyRef: round-robin-fairness-policy

  - priority: 50
    maxBytes: "2Gi"
    maxRequests: 200

# ... other sections (schedulingProfiles, dataLayer, etc.) ...
```

#### Global Fields

- `maxBytes`: Global capacity limit across all priority levels. Supports Kubernetes resource quantity format (e.g., `10Gi`, `512Mi`) or plain integers (bytes). If `0` or omitted, no global limit is enforced (unlimited).
- `maxRequests`: Optional global maximum request count limit. If `0` or omitted, no global limit is enforced (unlimited).
- `defaultRequestTTL`: Queue-wait budget while the candidate pool has endpoints. A request still queued after this long is rejected with HTTP 429 (`rejected-ttl-expired`) instead of being served late. If omitted, it defaults to `60s`. A client or gateway deadline that fires sooner removes the request first. An explicit `"0s"` disables this bound, so queued requests wait until the client disconnects or the EPP shuts down; unless `noEndpointRequestTTL` is set, this also applies while the pool has no endpoints.
- `noEndpointRequestTTL`: Queue-wait budget while the candidate pool has no endpoints (for example, scaled to zero or still starting), replacing `defaultRequestTTL` for as long as the pool is empty. A request that exhausts it is rejected with HTTP 503 (`rejected-no-endpoints`). If omitted, it follows `defaultRequestTTL`, and defaults to `60s` when neither is set. An explicit `"0s"` disables this bound while the pool is empty.
- `enableEviction`: When `true`, already-dispatched **negative-priority** (`priority < 0`) requests can be evicted to reclaim capacity when higher-priority requests are blocked by pool saturation. Pacing and sizing self-configure from the selected saturation detector. Disabled by default. See [In-Flight Eviction](flow-control.md#in-flight-eviction) for the lifecycle and response mapping.
- `defaultPriorityBand`: A template used to dynamically provision priority bands that are not explicitly configured in `priorityBands`.
- `defaultNegativePriorityBand`: A template used instead of `defaultPriorityBand` for negative priority levels (`priority < 0`) that are not explicitly configured in `priorityBands`. If omitted, negative priorities use `defaultPriorityBand`. As in any band, a `maxBytes` or `maxRequests` of `0` is treated as unset and receives the default, not zero capacity.
- `priorityBands`: A list of explicit configurations for specific priority levels.
- `usageLimitPolicyPluginRef`: References a `UsageLimitPolicy` plugin instance in the `plugins` section, used for adaptive capacity management. If omitted, `static-usage-limit-policy` is used with a threshold of `1.0`, which applies no gating.
- `bandSelectionPolicyPluginRef`: References a `BandSelectionPolicy` plugin instance in the `plugins` section that sets the order in which priority bands are offered a dispatch opportunity. If omitted, `strict-band-selection-policy` is used: bands are offered in order from highest to lowest priority, so a lower band dispatches only when no higher band can.
- `crossReplica`: Publishes this replica's queued request count and bytes per priority band to other EPP replicas. It is independent of `dataLayer.crossReplica`.
  - `syncerPluginRef`: References the cross-replica syncer plugin instance in the `plugins` section. If unset, nothing is published.
  - `syncInterval`: Publish cadence. If omitted or not positive, it defaults to `200ms`.
  - `publishTimeout`: Bound on one band publish, or on one batch chunk when the syncer supports batching. Must be positive.

#### Priority Band Fields

These fields apply to both `defaultPriorityBand` and entries in `priorityBands`:

- `priority`: (Required for `priorityBands` entries) Integer priority level; higher values mean higher priority.
- `maxBytes`: Aggregate byte limit for the band. Default: `1G` (1,000,000,000 bytes). A value of `0` is treated as unset and receives the default.
- `maxRequests`: Queued request limit for the band. Default: `5000`. A value of `0` is treated as unset and receives the default.
- `defaultRequestTTL`: Replaces the global `defaultRequestTTL` for this band while the pool has endpoints. If omitted, the global value is used; `"0s"` disables the bound for this band. `noEndpointRequestTTL` is not band-scoped.
- `maxBytesPerFlow`: Limit on the total queued bytes of each flow in this band. Omitted or `0` disables the limit, unlike `maxBytes`, where `0` receives the default.
- `maxRequestsPerFlow`: Limit on the queued request count of each flow in this band. Omitted or `0` disables the limit, unlike `maxRequests`, where `0` receives the default.
- `orderingPolicyRef`: References a plugin name for request ordering within the band. Default: `fcfs-ordering-policy`.
- `fairnessPolicyRef`: References a plugin name for fairness policy within the band. Default: `global-strict-fairness-policy`.

For a full list of available Fairness and Ordering policies, see the [Flow Control reference](flow-control.md#concrete-plugins).

#### Saturation Detector

The `saturationDetector` section configures the mechanism that evaluates whether the backend InferencePool is overloaded. It is nested under `flowControl` and has the following form:

```yaml
flowControl:
  saturationDetector:
    pluginRef: utilization-detector # Default
```

##### Fields

- `pluginRef`: References a plugin instance defined in the global `plugins` section. Defaults to `utilization-detector` if omitted or empty. *Note: If a `utilization-detector` is not explicitly defined in your `plugins` array, the gateway will automatically instantiate one under the hood using standard default parameters.*

For a full list of available Saturation Detector plugins, see the [Flow Control reference](flow-control.md#concrete-plugins).

---

### Scheduling Profiles

The `schedulingProfiles` section configures the EPP's Scheduling component. For full architectural details and a list of available filters, scorers, and pickers, see the [Scheduling reference](scheduling.md).

Incoming requests are routed to candidate model servers by executing a pipeline of filters, scorers, and a final picker defined in these profiles.

The following example demonstrates how to configure a scheduling profile with concrete values that are recommended for a typical production setup:

```yaml
schedulingProfiles:
- name: default
  plugins:
  - pluginRef: label-selector-filter # Optional: not in default profile
  - pluginRef: prefix-cache-scorer # Recommended: not in default profile
    weight: 3.0
  - pluginRef: kv-cache-utilization-scorer # Recommended: not in default profile
    weight: 2.0
  - pluginRef: queue-scorer # Recommended: not in default profile
    weight: 2.0
  - pluginRef: max-score-picker # Default picker (auto-injected if omitted)
```

> [!NOTE]
> To use **precise** prefix-cache routing (exact, KV-event-driven) instead of the approximate default, declare a `precise-prefix-cache-producer` in the top-level `plugins` section and set `prefixMatchInfoProducerName: precise-prefix-cache-producer` on the `prefix-cache-scorer`; otherwise the scorer falls back to the approximate producer. See the [Precise Prefix Cache Routing guide](../../../guides/precise-prefix-cache-routing/README.md).

#### Scheduling Profile Fields

- `name`: The unique name of the scheduling profile.
- `plugins`: A list of plugins that make up the scheduling pipeline for this profile.

#### Profile Plugin Fields

- `pluginRef`: References a plugin by its name (or type if name was omitted) defined in the top-level `plugins` section.
- `weight`: Optional float weight applied if the referenced plugin is a Scorer. If omitted for a scorer, it defaults to `1.0`.

> [!CAUTION]
> If you define multiple pickers in the top-level `plugins` section and omit `schedulingProfiles`, the auto-generated `default` profile will include references to **all** of them, which will cause an error during initialization (see Multiple Pickers below).

<details>
<summary>Defaulting Behaviors</summary>

The system applies a multi-tiered defaulting logic for scheduling profiles:

- **Tier 1: Omitted `schedulingProfiles`**: If the `schedulingProfiles` section is entirely omitted, a profile named `default` is automatically created. This profile will reference **all Filter, Scorer, and Picker plugins** defined in the top-level `plugins` section.
- **Tier 2: Empty `plugins` in a profile**: If you define a profile but leave the `plugins` list empty, it is valid but only gets the auto-injected picker (see Tier 3).
- **Tier 3: Missing Picker in a profile**: If a profile does not reference a picker plugin, the system automatically injects `max-score-picker` with its default `maxNumOfEndpoints: 1`. To use a different value or picker, declare it explicitly and reference it in the profile.

</details>

#### Profile Execution Rules

While the YAML configuration presents a flat list of plugins within a profile, the framework processes them with specific rules:

- **Interface Roles**: Internally, the framework categorizes referenced plugins by their role (Filter, Scorer, or Picker) based on the interfaces they implement.
- **Execution Order**: Plugins are executed in this order: Filters first, then Scorers, and finally the Picker.
- **Multiple Pickers**: A scheduling profile **cannot** have more than one picker. Referencing more than one picker in a profile's `plugins` list will cause a runtime error during profile initialization.
- **Scorer Weights**: If the `weight` field is omitted for a scorer, it defaults to `1.0`. Scores from multiple scorers are accumulated after multiplying by their respective weights.

#### Profile Handlers and Use Cases

- **Multiple Profiles**: While a single profile is sufficient for simple serving, advanced use cases like **disaggregated prefill** require two or more profiles to handle different types of requests differently.
- **Profile Handler**: When multiple profiles are defined, you must instantiate and configure a **Profile Handler** plugin in the top-level `plugins` section. The Profile Handler determines which `SchedulingProfile` to use for each incoming request.
- **Single Profile Default**: If only one profile is defined, the system implicitly uses a `SingleProfileHandler` to route all requests to that profile, so no explicit handler configuration is required.

For a popular plugin like `prefix-cache-scorer`, you configure it in the top-level `plugins` section and reference it in a profile:

```yaml
plugins:
- type: prefix-cache-scorer
# Also add the approx-prefix-cache-producer (data producer) when passing parameters to the prefix cache scorer.
- type: approx-prefix-cache-producer
  parameters:
    blockSizeTokens: 64
    maxPrefixTokensToMatch: 16384 # 256 blocks * 64 tokens/block
    lruCapacityPerServer: 31250 # Default

# ...

schedulingProfiles:
- name: default
  plugins:
  - pluginRef: prefix-cache-scorer
    weight: 3.0
```

<details>
<summary><b>Advanced Example: Multiple Profiles and Profile Handler</b></summary>

For advanced use cases requiring multiple profiles, you must configure a custom Profile Handler in the top-level `plugins` list. The system auto-detects it by checking which plugin implements the `ProfileHandler` interface.

```yaml
plugins:
- name: my-custom-profile-handler
  type: custom-profile-handler # Must implement framework.ProfileHandler
  parameters:
    # ... handler specific configuration ...
- name: filter-a
  type: some-filter
- name: filter-b
  type: another-filter
- name: scorer-1
  type: some-scorer

schedulingProfiles:
- name: profile-a
  plugins:
  - pluginRef: filter-a
  - pluginRef: scorer-1
- name: profile-b
  plugins:
  - pluginRef: filter-b
  - pluginRef: scorer-1
```

**Important:** Only one profile handler plugin is allowed in the configuration. If multiple profiles are defined, you must provide a handler that supports them (the default `single-profile-handler` does not support multiple profiles).

</details>

### `dataLayer`

The `dataLayer` section configures the backend sources and metrics collection used for smart scheduling decisions and observability. It defines a list of data sources and the extractors that pull data from them.

> For full details and a list of available data sources and extractors, see the [Data Layer](datalayer.md) reference.

```yaml
dataLayer:
  sources:
  - pluginRef: metrics-data-source # References a plugin in the 'plugins' section
    extractors:
    - pluginRef: core-metrics-extractor # References a plugin in the 'plugins' section
```

#### Fields

- `injectDefaults`: Whether the EPP injects the default metrics source and extractor. Defaults to `true`; see the note below.
- `sources`: A list of data sources to be polled or monitored.
  - `pluginRef`: References a plugin instance defined in the global `plugins` section that implements the `DataSource` interface.
  - `extractors`: A list of extractors associated with this data source.
    - `pluginRef`: References a plugin instance defined in the global `plugins` section that implements the `Extractor` interface.
- `discovery`: The discovery plugins. If omitted, the EPP uses Kubernetes-based endpoint discovery and disables peer discovery.
  - `endpoints.pluginRef`: References a plugin that implements `EndpointDiscovery`. When set, the EPP bypasses the Kubernetes reconcilers and relies on the plugin to enumerate endpoints, so the EPP can run without a Kubernetes cluster.
  - `peers.pluginRef`: References a plugin that implements `PeerDiscovery`, used to discover peer EPP replicas.
- `crossReplica`: Publishes local per-endpoint state to other EPP replicas and reads theirs back. If omitted, no cross-replica syncer is used and plugins that read cross-replica state fall back to local data. Independent of `flowControl.crossReplica`.
  - `syncerPluginRef`: References the plugin instance used as the cross-replica syncer.
  - `syncInterval`: How often each replica publishes its local per-endpoint state, independent of the data layer polling interval. A default is used if omitted.
  - `publishTimeout`: Bound on one endpoint publish, or on one batch chunk per contributor when the syncer supports batching. A default is used if omitted.

> [!NOTE]
> The `metrics-data-source` and `core-metrics-extractor` are injected **by default**, so standard metrics collection works without configuring `dataLayer` at all. Injection is additive: even when you supply your own `dataLayer`, the default metrics source is appended unless you set `injectDefaults: false` or `dataLayer.sources` already contains a `metrics-data-source` source.

### `metrics`

The `metrics` section configures the EPP's own metric collectors. They are built once at startup, so they are configured here rather than on a plugin. It sets the bucket edges, in seconds, of the two streaming latency histograms:

```yaml
metrics:
  requestTPOTBuckets: [0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1]
  requestITLBuckets: [0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1]
```

- `requestTPOTBuckets`: Bucket edges of `llm_d_epp_request_streaming_tpot_seconds`.
- `requestITLBuckets`: Bucket edges of `llm_d_epp_request_streaming_itl_seconds`.

A list that is omitted keeps the built-in edges. A list that is set must hold 1 to 64 edges that are finite, positive and strictly increasing; otherwise the EPP fails to load the configuration. Each edge adds one time series per label combination.

## High Availability

To deploy the EndpointPicker in a high-availability (HA) active-passive configuration, set `replicas` to be greater than one. In such a setup, only one "leader" replica will be active and ready to process traffic at any given time. If the leader pod fails, another pod will be elected as the new leader, ensuring service continuity.

To enable HA, ensure that the number of replicas in the EPP Deployment is greater than 1.

## Monitoring

The EPP exposes a Prometheus-compatible metrics endpoint on **port 9090** at `/metrics`. These metrics provide visibility into request processing, scheduling decisions, flow control behavior, and backend pool health.

> For full upstream documentation, see the [Gateway API Inference Extension Metrics & Observability Guide](https://gateway-api-inference-extension.sigs.k8s.io/guides/metrics-and-observability/).

### EPP Metrics by Subsystem

Metrics are organized by the subsystem that owns the logic. For detailed tables of metrics available in each subsystem, see:

- **[Request Handling Metrics](request-handling.md#metrics--observability)**: Request volume, latency, token usage, and success rates.
- **[Flow Control Metrics](flow-control.md#metrics--observability)**: Queue sizes, dispatch cycles, and pool saturation.
- **[Routing Metrics](scheduling.md#metrics--observability)**: Router performance and pool health state.

### Monitoring Stack

The recommended monitoring stack is **Prometheus + Grafana**. A pre-built Grafana dashboard is available at [`tools/dashboards/inference_gateway.json`](https://github.com/kubernetes-sigs/gateway-api-inference-extension/blob/main/tools/dashboards/inference_gateway.json) in the upstream repository.

Pre-configured alert rules are also available upstream, covering:

- **High P99 latency** — triggers when P99 request latency exceeds 10 seconds
- **High error rate** — triggers when the error rate exceeds 5%
- **High queue size** — triggers when model server queue depth exceeds 50 requests
- **High KV cache utilization** — triggers when KV cache utilization exceeds 90%
