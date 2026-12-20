# EndpointPickerConfig (EPP Configuration)

`EndpointPickerConfig` defines the internal configuration for the **Endpoint Picker (EPP)**. Unlike Kubernetes resources (like `InferencePool`), this is a configuration schema used to initialize the EPP binary, typically provided via a ConfigMap or a local file.

**Group:** `llm-d.ai`
**Version:** `v1`

> [!NOTE]
> `llm-d.ai/v1alpha1` is still accepted but deprecated; the EPP converts it to `v1` at startup and logs a deprecation warning. See [Configuration](../architecture/router/configuration.md) for the field migration.

---

**Required** marks fields the EPP rejects a configuration without. The Go API types also annotate `plugins` and `schedulingProfiles` as required, but the loader accepts a configuration without them and supplies defaults.

## EndpointPickerConfig

| Field | Description |
| --- | --- |
| `featureGates` | `[]string` <br/> Feature gates to enable or disable, as `name`, `name=true` or `name=false`. Gates not listed keep their default: `flowControl` is disabled and `haPopulateNonLeaderDatastore` is enabled. |
| `plugins` | [][PluginSpec](#pluginspec) <br/> List of plugins to be instantiated (e.g., scorers, adapters, reporters). A plugin must be listed here to be referenced from a profile. Default plugins (picker, profile handler, parsers, saturation detector) are injected when absent. |
| `schedulingProfiles` | [][SchedulingProfile](#schedulingprofile) <br/> Named profiles that group plugins into routing slots. If omitted, a single `default` profile is created with all listed filters, scorers, and pickers. |
| `dataLayer` | [DataLayerConfig](#datalayerconfig) <br/> Configures the DataLayer for metadata extraction and processing. |
| `flowControl` | [FlowControlConfig](#flowcontrolconfig) <br/> Configures global and per-priority admission control. Most fields are respected only if the `flowControl` feature gate is enabled; `saturationDetector` is honored regardless. |
| `requestHandler` | [RequestHandlerConfig](#requesthandlerconfig) <br/> Specifies the handling logic used by the EPP to process incoming requests. |
| `metrics` | [MetricsConfig](#metricsconfig) <br/> Configures the EPP's own metric collectors. They are built once at startup, so they are configured here rather than on a plugin. |

## PluginSpec

Defines a plugin instance and its parameters.

| Field | Description |
| --- | --- |
| `name` | `string` <br/> Unique name for this plugin instance. If omitted, `type` is used. |
| `type` | `string` <br/> **Required** <br/> The plugin type to instantiate (e.g., `max-score-picker`, `openai-parser`). |
| `parameters` | `json.RawMessage` <br/> Arbitrary parameters passed to the plugin's factory function. |

## SchedulingProfile

Groups plugins to define specific routing behavior.

| Field | Description |
| --- | --- |
| `name` | `string` <br/> **Required** <br/> Name of the profile. |
| `plugins` | [][SchedulingPlugin](#schedulingplugin) <br/> List of plugins associated with this profile. A `max-score-picker` is appended if the profile has no picker. |

## SchedulingPlugin

| Field | Description |
| --- | --- |
| `pluginRef` | `string` <br/> **Required** <br/> Reference to a named plugin in the top-level `plugins` list. |
| `weight` | `float64` <br/> Weight used if the plugin is a Scorer. |

## FlowControlConfig

Configures admission control and queuing.

| Field | Description |
| --- | --- |
| `maxBytes` | `resource.Quantity` <br/> Global maximum aggregate byte size of all active requests. |
| `maxRequests` | `resource.Quantity` <br/> Global maximum number of concurrent requests. |
| `defaultRequestTTL` | `duration` <br/> Queue-wait timeout while the candidate pool has endpoints. Defaults to `60s`; `"0s"` disables it. |
| `noEndpointRequestTTL` | `duration` <br/> Queue-wait timeout while the candidate pool has no endpoints. If omitted, follows `defaultRequestTTL`. |
| `defaultPriorityBand` | [PriorityBandConfig](#prioritybandconfig) <br/> Template for priority levels not explicitly configured. |
| `defaultNegativePriorityBand` | [PriorityBandConfig](#prioritybandconfig) <br/> Template for priority levels below zero. If omitted, negative priorities use `defaultPriorityBand`. |
| `priorityBands` | [][PriorityBandConfig](#prioritybandconfig) <br/> Explicit policies for specific priority levels. |
| `usageLimitPolicyPluginRef` | `string` <br/> Reference to a `UsageLimitPolicy` plugin for adaptive capacity management. |
| `bandSelectionPolicyPluginRef` | `string` <br/> Reference to a `BandSelectionPolicy` plugin that orders priority bands during dispatch. |
| `saturationDetector` | [SaturationDetectorConfig](#saturationdetectorconfig) <br/> Specifies which saturation detector plugin to use. Defaults to `utilization-detector`. |
| `enableEviction` | `bool` <br/> Enables eviction of in-flight negative-priority requests to reclaim capacity when higher-priority requests are blocked. Defaults to `false`. |
| `crossReplica` | [CrossReplicaConfig](#crossreplicaconfig) <br/> Publishes this replica's queued request count and bytes per priority band to other EPP replicas. Independent of `dataLayer.crossReplica`. If `syncerPluginRef` is unset, nothing is published. |

## PriorityBandConfig

| Field | Description |
| --- | --- |
| `priority` | `int` <br/> Integer priority level. Higher is more critical. |
| `maxBytes` | `resource.Quantity` <br/> Max bytes allowed for this priority band. |
| `maxRequests` | `resource.Quantity` <br/> Max concurrent requests allowed for this band. |
| `defaultRequestTTL` | `duration` <br/> Queue-wait timeout for this band while the candidate pool has endpoints. If omitted, uses the global `defaultRequestTTL`. |
| `maxBytesPerFlow` | `resource.Quantity` <br/> Max queued bytes for each flow in this band. Omitted or `0` disables the limit. |
| `maxRequestsPerFlow` | `resource.Quantity` <br/> Max queued requests for each flow in this band. Omitted or `0` disables the limit. |
| `fairnessPolicyRef` | `string` <br/> Policy governing flow selection (default: `global-strict-fairness-policy`). |
| `orderingPolicyRef` | `string` <br/> Policy governing request selection within a flow (default: `fcfs-ordering-policy`). |

## RequestHandlerConfig

Configures request handling behavior.

| Field | Description |
| --- | --- |
| `parsers` | [][ParserConfig](#parserconfig) <br/> List of parsing plugins used to process protocol messages. If unspecified, `openai-parser`, `anthropic-parser`, and `vllmhttp-parser` are configured by default. |
| `propagatePriority` | `bool` <br/> Injects the resolved request priority into the outbound request body for backend-native priority scheduling. Defaults to `false`. |
| `composeFairnessIDs` | `bool` <br/> Combines the fairness-ID header (the tenant) with the agent-identity attribute (the session) into one `<tenant>/<session>` flow key. `%` and `/` in the header are percent-encoded. Defaults to `false`: the fairness-ID header alone keys the flow. |
| `requestStreamUsage` | `bool` <br/> Adds `stream_options.include_usage` to a streamed OpenAI chat completions or completions request that does not ask for usage, so the model server reports the token usage that the EPP's token metrics and usage-reading plugins depend on. The EPP removes the added usage-only frame before the response reaches the client. Defaults to `false`. |
| `forwardInputControlHeaders` | `bool` <br/> Forwards the client's input-control headers (objective, fairness ID, TTL, and so on) to the chosen endpoint instead of stripping them. Set it only on a multi-cluster hub, whose endpoints are cluster EPPs that apply those headers. Defaults to `false`. |
| `bodyFieldsSanitizationPolicy` | `string` <br/> How the EPP handles caller-supplied router-owned body fields (`prompt_token_ids`, `prompt_render_fingerprint`, `render_fingerprint`, `kv_transfer_params`, `ec_transfer_params`, `input_ids`, `bootstrap_host`, `bootstrap_port`, `bootstrap_room`). One of: <br/> `strip` (default): removes those fields on external text routes, and removes `kv_transfer_params`, `ec_transfer_params`, `bootstrap_host`, `bootstrap_port` and `bootstrap_room` on non-render routes. <br/> `reject`: rejects external text-route requests carrying any of those fields with 400 Bad Request, and strips transfer fields on other non-render routes. <br/> `trustCaller`: preserves caller-supplied fields. Use it only when a trusted ingress component such as the Coordinator sanitizes external client requests in front of the EPP. |
| `trustedCallerAuth` | [TrustedCallerAuthConfig](#trustedcallerauthconfig) <br/> Shared-secret HMAC verification for trusted internal callers such as the Coordinator. A request carrying router-owned body fields and a valid `x-llm-d-trusted-caller-auth` signature keeps those fields, while requests from other callers are still sanitized. Cannot be combined with `bodyFieldsSanitizationPolicy: trustCaller`. |
| `httpAllowedPaths` | `[]string` <br/> Exact client HTTP paths to allow in addition to the supported API paths and the paths claimed by active parsers. |
| `grpcAllowedMethods` | `[]string` <br/> Full gRPC method names a client may call in addition to the methods claimed by a parser and the health checks (`/grpc.health.v1.Health/Check`, `/grpc.health.v1.Health/Watch`, `/sglang.api.v1.SglangService/HealthCheck`, `/vllm.grpc.engine.VllmEngine/HealthCheck`), for example `/vllm.Control/GetModelInfo`. The EPP answers any other gRPC method with `PERMISSION_DENIED`, because a model server serves admin RPCs on its generation port. |
| `dataProducers` | [][DataProducerConfig](#dataproducerconfig) <br/> Data producers that run during request handling, on the located endpoints before screeners, so screeners can consume their data. A producer not listed also runs there when a screener or a listed producer consumes its data. Every other producer runs after screeners. See [Data Producer Phases](../architecture/router/configuration.md#data-producer-phases). |

## MetricsConfig

Bucket edges, in seconds, for the EPP's streaming latency histograms. A list that is omitted keeps the built-in edges. A list that is set must hold 1 to 64 edges that are finite, positive and strictly increasing; the `+Inf` bucket is implicit. Otherwise the EPP fails to load the configuration. Each edge adds one time series per label combination.

| Field | Description |
| --- | --- |
| `requestTPOTBuckets` | `[]float64` <br/> Bucket edges of `llm_d_epp_request_streaming_tpot_seconds`. |
| `requestITLBuckets` | `[]float64` <br/> Bucket edges of `llm_d_epp_request_streaming_itl_seconds`. |

## DataLayerConfig

| Field | Description |
| --- | --- |
| `injectDefaults` | `bool` <br/> Controls automatic injection of the default metrics source and extractor. Defaults to `true`. Set to `false` to disable all default source injection. |
| `sources` | [][DataLayerSource](#datalayersource) <br/> List of metadata sources. |
| `discovery` | [DiscoveryConfig](#discoveryconfig) <br/> Endpoint and peer discovery plugins. If omitted, the EPP uses Kubernetes-based endpoint discovery and disables peer discovery. |
| `crossReplica` | [CrossReplicaConfig](#crossreplicaconfig) <br/> Publishes local per-endpoint state to other EPP replicas and reads theirs back. If omitted, no cross-replica syncer is used and plugins fall back to local data. |

## DiscoveryConfig

| Field | Description |
| --- | --- |
| `endpoints` | [EndpointDiscoveryConfig](#endpointdiscoveryconfig) <br/> The EndpointDiscovery plugin used to populate the endpoint datastore. When set, the EPP bypasses the Kubernetes reconcilers and relies on the plugin to enumerate endpoints, enabling operation without a Kubernetes cluster. |
| `peers` | [PeerDiscoveryConfig](#peerdiscoveryconfig) <br/> The PeerDiscovery plugin used to discover peer EPP replicas. If omitted, peer discovery is disabled. |

## EndpointDiscoveryConfig

| Field | Description |
| --- | --- |
| `pluginRef` | `string` <br/> **Required** <br/> Reference to a plugin instance that implements EndpointDiscovery. |

## PeerDiscoveryConfig

| Field | Description |
| --- | --- |
| `pluginRef` | `string` <br/> **Required** <br/> Reference to a plugin instance that implements PeerDiscovery. |

## CrossReplicaConfig

| Field | Description |
| --- | --- |
| `syncerPluginRef` | `string` <br/> Reference to the plugin instance used as the cross-replica syncer. |
| `syncInterval` | `duration` <br/> Cadence at which each replica publishes its local per-endpoint state, independent of the datalayer polling interval. A default is used if omitted. |
| `publishTimeout` | `duration` <br/> Bound on one endpoint publish, including all concurrent contributor writes, or on one batch chunk per contributor when the syncer supports batching. A default is used if omitted. |

## DataLayerSource

| Field | Description |
| --- | --- |
| `pluginRef` | `string` <br/> **Required** <br/> Reference to a plugin providing the data source. |
| `extractors` | [][DataLayerExtractor](#datalayerextractor) <br/> **Required** <br/> Plugins that extract specific attributes from the source. |

## DataLayerExtractor

| Field | Description |
| --- | --- |
| `pluginRef` | `string` <br/> **Required** <br/> Reference to a plugin that extracts attributes from the source. |

## SaturationDetectorConfig

| Field | Description |
| --- | --- |
| `pluginRef` | `string` <br/> Reference to a plugin instance for saturation detection. |

## ParserConfig

| Field | Description |
| --- | --- |
| `pluginRef` | `string` <br/> **Required** <br/> Reference to a parser plugin instance. |

## DataProducerConfig

| Field | Description |
| --- | --- |
| `pluginRef` | `string` <br/> **Required** <br/> Reference to a plugin instance that implements `DataProducer`. Each producer may be listed once. |

## TrustedCallerAuthConfig

Configures HMAC-SHA256 caller authentication, so the EPP can preserve router-owned body fields from a trusted caller such as the Coordinator while still sanitizing requests from other callers. Set exactly one of `secretEnv` and `secretFile`. The secret may hold several newline-separated keys, each at least 32 bytes, to support key rotation.

| Field | Description |
| --- | --- |
| `secretEnv` | `string` <br/> Name of the environment variable that holds the shared HMAC secret. Mutually exclusive with `secretFile`. |
| `secretFile` | `string` <br/> Path to a file that holds the shared HMAC secret, such as a mounted Kubernetes Secret. Mutually exclusive with `secretEnv`. |
| `maxClockSkew` | `duration` <br/> Largest allowed difference between the signing caller's timestamp and the EPP's clock. Defaults to `60s`. Must be at least `1s`. |
