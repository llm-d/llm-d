# Request Handler

## Functionality

The Request Handler manages the lifecycle of an inference request before and after the request scheduling phase within the EPP. It handles parsing the request payload, preparing and managing state for the [Request Scheduler](scheduling.md), interacting with [Flow Control](flow-control.md) and processing the response from the model server.

## Design

### Architecture Overview

```mermaid
flowchart TD
    %% Style Definitions
    classDef highlight fill:#e1f5fe,stroke:#01579b,stroke-width:2px;
    classDef accent fill:#fff8e1,stroke:#ffb300,stroke-width:2px;
    classDef danger fill:#ffebee,stroke:#c62828,stroke-width:2px;
    classDef flowcontrol fill:#fff3e0,stroke:#ff9800,color:#000

    %% Nodes
    Req([Incoming Request])
    Client([Return to Client])
    Reject[Reject Request]:::danger



    subgraph EPP ["EPP Request Handling"]
        direction TB
        Parse[Parser]:::highlight
        PrepRH["DataProducer (request handling)"]:::highlight
        Screen[Screener]:::highlight
        Prep[DataProducer]:::highlight
        FC[FlowControl]:::flowcontrol
        Admit[Admitter]:::highlight
    end

    Scheduler[Scheduler]:::accent

    %% Connections
    Req --> Parse
    Parse -->|InferenceRequest| FC
    FC --> PrepRH
    FC -->|"Rejected"| Reject
    PrepRH --> Screen
    Screen --> Prep
    Screen -->|"No endpoints"| Reject
    Prep --> Admit
    Admit -->|"Admit"| Scheduler
    Admit -->|"Deny"| Reject
    Scheduler --> Endpoint[Selected Endpoint]
    Endpoint --> Client
```

#### Core Components

* **Parser**: Responsible for parsing the incoming request to a structured internal representation consumable by the request scheduler, and parsing the response to extract usage data if reported by the model server.
* **DataProducer**: A pluggable extension that allows customizing request pre-processing and producing per-request state needed for scheduling, such as tokenization, prefix-cache matches, predicted processing latency etc. Each producer runs in one of two phases: during request handling, on every located endpoint before screeners, or after screeners, on the screened endpoints (the default). Producers whose data a screener consumes run during request handling; see [Data Producer Phases](configuration.md#data-producer-phases).
* **Screener**: Removes located endpoints before every scheduling profile, for mandatory constraints such as pinning a request to one rollout revision. Screeners can consume data from producers that run during request handling. A request with no endpoint left is rejected with HTTP 503.
* **Admitter**: Decides whether to admit a request based on criteria like latency SLOs. Runs after dataProducer but before request scheduling. Requests failing admission are rejected, while admitted requests proceed to the request scheduling phase.

#### Advanced Hooks

The framework also supports advanced, auto-resolved hooks in the request control layer. If a plugin implements these interfaces, it is automatically wired into the execution flow:

* **`PreRequest`**: Executes before the request is processed (e.g., for incrementing in-flight counts).
* **`ResponseHeaderProcessor`**: Executes when response headers are received from the backend.
* **`ResponseBodyProcessor`**: Executes during response streaming (e.g., for usage tracking on completion).

 > [!NOTE]
 > In practice, these interfaces are often implemented by Data Producers to maintain state or track metrics across the request lifecycle. For example, the `predicted-latency-producer` implements these hooks to track request latency.

---

### Concrete Plugins

#### Parsers

Parser plugins understand the payloads of requests and responses. This is key for features like prefix-cache aware scheduling and response usage tracking.

* **[`openai-parser`](https://github.com/llm-d/llm-d-router/tree/main/pkg/epp/framework/plugins/requesthandling/parsers/openai)**: The default parser supporting the OpenAI API. Supported endpoints: `/conversations`, `/responses`, `/chat/completions`, `/completions`, `/embeddings`.
* **[`vllmgrpc-parser`](https://github.com/llm-d/llm-d-router/tree/main/pkg/epp/framework/plugins/requesthandling/parsers/vllmgrpc)**: Handles requests for the vLLM gRPC API. Supported methods: `Generate`, `Embed`.
* **[`passthrough-parser`](https://github.com/llm-d/llm-d-router/tree/main/pkg/epp/framework/plugins/requesthandling/parsers/passthrough)**: Model-agnostic parser that passes content through without interpretation. Note that payload-related scheduling (e.g., `prefix-cache-scorer`) is not supported with this parser.

#### Admitter Plugins

* **[`latency-slo-admitter`](https://github.com/llm-d/llm-d-router/tree/main/pkg/epp/framework/plugins/requesthandling/admitter/latencyslo/README.md)**: Rejects sheddable requests (priority < 0) when no endpoint can meet latency SLO constraints.

#### Data Producers

* **[`predicted-latency-producer`](https://github.com/llm-d/llm-d-router/tree/main/pkg/epp/framework/plugins/requesthandling/dataproducer/predictedlatency/README.md)**: Trains XGBoost models via a sidecar and generates per-endpoint TTFT/TPOT predictions. It calculates SLO headroom, collects training data, and tracks per-endpoint running request queues.
* **[`inflight-load-producer`](https://github.com/llm-d/llm-d-router/tree/main/pkg/epp/framework/plugins/requesthandling/dataproducer/inflightload)**: Tracks the number of in-flight requests and estimated tokens for each endpoint. It increments counts in `PreRequest` and decrements them in `ResponseBodyProcessor` on end-of-stream.
* **[`approx-prefix-cache-producer`](https://github.com/llm-d/llm-d-router/tree/main/pkg/epp/framework/plugins/requesthandling/dataproducer/approximateprefix)**: Prepares data for approximate prefix cache aware scheduling by hashing prompts in blocks and matching them against an indexer of cached prefixes on servers.

---

## Metrics & Observability

The Request Handling subsystem exposes metrics tracking request volume, success, latency, and token usage. Unless otherwise noted, request and latency metrics carry the label set `{model_name, target_model_name, fairness_id, priority}`.

### Request Volume & Success

| Metric | Type | Description | Labels |
| --- | --- | --- | --- |
| `llm_d_epp_request_total` | Counter | Total request count | `model_name`, `target_model_name`, `fairness_id`, `priority` |
| `llm_d_epp_request_error_total` | Counter | Total error count | `model_name`, `target_model_name`, `fairness_id`, `priority`, `error_code` |
| `llm_d_epp_request_running` | Gauge | Current active running requests | `model_name`, `target_model_name`, `fairness_id`, `priority` |

### Latency & SLOs

| Metric | Type | Description | Labels |
| --- | --- | --- | --- |
| `llm_d_epp_request_duration_seconds` | Histogram | End-to-end response latency | `model_name`, `target_model_name`, `fairness_id`, `priority` |
| `llm_d_epp_request_ntpot_seconds` | Histogram | Normalized Time Per Output Token (NTPOT) | `model_name`, `target_model_name`, `fairness_id`, `priority` |
| `llm_d_epp_request_ttft_seconds` | Histogram | Time to first token (TTFT) | `model_name`, `target_model_name`, `fairness_id`, `priority`, `streaming` |
| `llm_d_epp_request_streaming_tpot_seconds` | Histogram | Average time per output token (streaming) | `model_name`, `target_model_name`, `fairness_id`, `priority` |
| `llm_d_epp_request_streaming_itl_seconds` | Histogram | Inter-token latency (streaming) | `model_name`, `target_model_name`, `fairness_id`, `priority` |
| `llm_d_epp_request_predicted_ttft_seconds` | Histogram | Predicted TTFT | `plugin_name`, `plugin_type`, `model_name`, `target_model_name` |
| `llm_d_epp_request_ttft_prediction_duration_seconds` | Histogram | Time spent predicting TTFT | `plugin_name`, `plugin_type`, `model_name`, `target_model_name` |
| `llm_d_epp_request_predicted_tpot_seconds` | Histogram | Predicted TPOT | `plugin_name`, `plugin_type`, `model_name`, `target_model_name` |
| `llm_d_epp_request_tpot_prediction_duration_seconds` | Histogram | Time spent predicting TPOT | `plugin_name`, `plugin_type`, `model_name`, `target_model_name` |
| `llm_d_epp_request_slo_violation_total` | Counter | Total count of requests violating SLO | `plugin_name`, `plugin_type`, `model_name`, `target_model_name`, `type` |
| `llm_d_epp_request_slo_evaluated_total` | Counter | Latency SLO evaluations, satisfied or violated | `plugin_name`, `plugin_type`, `model_name`, `target_model_name`, `type` |

### Payload & Token Usage

| Metric | Type | Description | Labels |
| --- | --- | --- | --- |
| `llm_d_epp_request_size_bytes` | Histogram | Incoming request body size in bytes | `model_name`, `target_model_name`, `fairness_id`, `priority` |
| `llm_d_epp_response_size_bytes` | Histogram | Outgoing response body size in bytes | `model_name`, `target_model_name`, `fairness_id`, `priority` |
| `llm_d_epp_request_input_tokens` | Histogram | Input token count per request | `model_name`, `target_model_name`, `fairness_id`, `priority` |
| `llm_d_epp_request_output_tokens` | Histogram | Output token count per request | `model_name`, `target_model_name`, `fairness_id`, `priority` |
| `llm_d_epp_request_cached_tokens` | Histogram | Distribution of prompt tokens read from cache | `model_name`, `target_model_name`, `fairness_id`, `priority` |

> **Note:** Response-level metrics (response sizes, output tokens, NTPOT) require the response body to reach the EPP, which the `FULL_DUPLEX_STREAMED` body mode provides (see [Endpoint Picker](epp.md)). For vLLM streaming responses with usage data, include `stream_options: {"include_usage": true}` in the request.

### Processing Overhead, Model Rewrite & Request Gauges

| Metric | Type | Description | Labels |
| --- | --- | --- | --- |
| `llm_d_epp_request_processing_duration_seconds` | Histogram | Time from request receipt until request body has been handled | *None* |
| `llm_d_epp_response_processing_duration_seconds` | Histogram | EPP response processing latency | *None* |
| `llm_d_epp_inference_request_metric` | Gauge | Consolidated gauge for request metrics | `plugin_name`, `plugin_type`, `model_name`, `target_model_name`, `type` |
| `llm_d_epp_model_rewrite_decisions_total` | Counter | Total number of model rewrite decisions | `model_rewrite_name`, `model_name`, `target_model` |

### In-Flight Load

Emitted when an `InFlightLoadProducer` is configured:

| Metric | Type | Description | Labels |
| --- | --- | --- | --- |
| `llm_d_epp_inflight_requests` | Gauge | Requests currently in flight on each endpoint | `endpoint_name`, `namespace`, `producer_name`, `fairness_id`, `priority` |
| `llm_d_epp_inflight_tokens` | Gauge | Tokens currently in flight on each endpoint (uncached prompt tokens, optionally plus estimated output) | `endpoint_name`, `namespace`, `producer_name`, `fairness_id`, `priority` |

### ext_proc Streams

Opt-in metrics covering the ext_proc gRPC stream lifecycle (enabled via `--enable-grpc-stream-metrics`):

| Metric | Type | Description | Labels |
| --- | --- | --- | --- |
| `llm_d_epp_extproc_streams_inflight` | Gauge | Number of ext_proc gRPC streams currently open | *None* |
| `llm_d_epp_extproc_stream_duration_seconds` | Histogram | Duration an ext_proc gRPC stream stays open in seconds | *None* |
| `llm_d_epp_extproc_streams_total` | Counter | Total ext_proc gRPC streams completed by gRPC status code | `code` |
