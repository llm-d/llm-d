# Write a Custom Scorer

A scorer is an EPP plugin that gives each candidate endpoint a score between `0.0` and `1.0`. The scheduler combines the scores of all scorers in a profile and the picker selects an endpoint from the result. See [Request Scheduler](scheduling.md) for the filter, score and pick lifecycle, profile weights, and the list of built-in scorers.

This page shows how to write a scorer in Go, register it, reference it from the [EPP configuration](configuration.md), and run it in a custom EPP image. It uses [`queue-scorer`](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/framework/plugins/scheduling/scorer/queuedepth/queue.go) as the worked example. Check the built-in scorers first: one of them may already cover the need.

The code lives in the [`llm-d-router`](https://github.com/llm-d/llm-d-router) repository. Writing a filter follows the same steps and is described in the router's [`create_new_filter.md`](https://github.com/llm-d/llm-d-router/blob/main/docs/create_new_filter.md).

## What a scorer receives and returns

A scorer implements `scheduling.Scorer`:

```go
type Scorer interface {
    plugin.Plugin
    Category() ScorerCategory
    Score(ctx context.Context, request *InferenceRequest, pods []Endpoint) map[Endpoint]float64
}
```

`plugin.Plugin` requires a single method, `TypedName()`, which returns the plugin type and instance name.

`Score` receives the request and the endpoints that remain after filtering, and returns one score per endpoint:

- The scheduler clamps each score to `[0.0, 1.0]` before applying the weight.
- A score of `0.0` does not exclude an endpoint. Only filters remove endpoints from the candidate list.
- An endpoint missing from the returned map contributes `0.0` from this scorer.
- The scorer can normalize across the endpoints it receives, as `queue-scorer` does, or return absolute values.
- Endpoints with equal final scores are ordered by the picker. `max-score-picker` breaks ties randomly.

`Category` declares the preference the scorer applies:

- `Affinity`: prefers endpoints with existing locality, such as KV cache or session state, and tends to give higher scores to the same endpoints.
- `Distribution`: spreads requests evenly across candidates to avoid hotspots.
- `Balance`: sits between the two.

## Worked example: `queue-scorer`

`queue-scorer` prefers endpoints with a shorter waiting queue. The full source is in [`queue.go`](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/framework/plugins/scheduling/scorer/queuedepth/queue.go). The compile-time assertions fail the build if the type stops satisfying an interface:

```go
const QueueScorerType = "queue-scorer"

var (
    _ fwksched.Scorer          = &QueueScorer{}
    _ fwkplugin.ConsumerPlugin = &QueueScorer{}
)
```

### Factory

The EPP creates plugin instances from a factory. It passes the instance name, a `*json.Decoder` over the plugin `parameters` (`nil` when the configuration has none), and a `plugin.Handle`. `queue-scorer` has no parameters:

```go
func QueueScorerFactory(name string, _ *json.Decoder, _ fwkplugin.Handle) (fwkplugin.Plugin, error) {
    return NewQueueScorer().WithName(name), nil
}
```

A scorer with parameters decodes them into a struct in the factory and returns an error for invalid values, so a bad configuration fails at startup. See [`create_new_filter.md`](https://github.com/llm-d/llm-d-router/blob/main/docs/create_new_filter.md) for a factory that decodes parameters.

### Category and data dependencies

```go
func (s *QueueScorer) Category() fwksched.ScorerCategory {
    return fwksched.Distribution
}

func (s *QueueScorer) Consumes() fwkplugin.DataDependencies {
    return fwkplugin.DataDependencies{
        Required: map[fwkplugin.DataKey]any{
            attrmetrics.ScalarMetricDataKey(metrics.WaitingQueueSizeKey): attrmetrics.ScalarMetricValue(0),
        },
    }
}
```

`Consumes` is part of `fwkplugin.ConsumerPlugin`. It declares the endpoint attributes the scorer reads, so the EPP can validate at startup that a plugin produces them. A scorer that reads only core metrics, such as the waiting queue size, reads them from `endpoint.GetMetrics()`. The `metrics-data-source` and `core-metrics-extractor` plugins that populate these metrics are injected by default. See [Data Layer](datalayer.md) and the [data layer defaults](configuration.md).

### Score

```go
func (s *QueueScorer) Score(_ context.Context, _ *fwksched.InferenceRequest, endpoints []fwksched.Endpoint) map[fwksched.Endpoint]float64 {
    queues := make(map[fwksched.Endpoint]int, len(endpoints))
    minQueueSize := math.MaxInt
    maxQueueSize := math.MinInt

    for _, endpoint := range endpoints {
        podMetrics := endpoint.GetMetrics()
        if !podMetrics.Updated() {
            continue
        }
        queueSize := podMetrics.WaitingQueueSize
        queues[endpoint] = queueSize
        if queueSize < minQueueSize {
            minQueueSize = queueSize
        }
        if queueSize > maxQueueSize {
            maxQueueSize = queueSize
        }
    }

    scores := make(map[fwksched.Endpoint]float64, len(queues))
    for endpoint, queueSize := range queues {
        if maxQueueSize == minQueueSize {
            scores[endpoint] = 1.0
            continue
        }
        scores[endpoint] = float64(maxQueueSize-queueSize) / float64(maxQueueSize-minQueueSize)
    }
    return scores
}
```

The shortest queue scores `1.0` and the longest `0.0`. Equal queues all score `1.0`. Endpoints whose metrics were never written are skipped.

Normalizing across candidates makes the score depend on the other endpoints. A score such as `1 / (1 + queue)` depends only on the endpoint itself and keeps its value when candidates are filtered out.

## Register the plugin

Register the factory in `registerInTreePlugins` in [`cmd/epp/runner/runner.go`](https://github.com/llm-d/llm-d-router/blob/main/cmd/epp/runner/runner.go):

```go
fwkplugin.Register(queuedepth.QueueScorerType, fwkplugin.StabilityBeta, queuedepth.QueueScorerFactory)
```

Register a new plugin with `fwkplugin.StabilityAlpha` unless it is meant to be enabled by default. The EPP refuses to start with an Alpha plugin configured unless it runs with `--allow-experimental-plugins=true`.

## Reference the scorer in the configuration

Declare the plugin instance in `plugins`, then reference it from a scheduling profile. The `weight` applies to scorers:

```yaml
apiVersion: llm-d.ai/v1
kind: EndpointPickerConfig
plugins:
- name: my-queue-scorer
  type: queue-scorer
- type: max-score-picker
schedulingProfiles:
- name: default
  plugins:
  - pluginRef: my-queue-scorer
    weight: 1
  - pluginRef: max-score-picker
```

Parameters, when the factory accepts them, go under `parameters` on the plugin entry. The EPP reads the configuration at startup, so a change requires a restart.

## Test the scorer

Place the test next to the scorer and cover the cases the scorer branches on: endpoints with equal metrics, a single endpoint, endpoints without metrics, and scores at the `0.0` and `1.0` bounds. Run the package tests with `go test` on the scorer package.

## Build and deploy a custom EPP image

The router `Makefile` builds and pushes the EPP image as `$(IMAGE_REGISTRY)/llm-d-router-endpoint-picker:$(EPP_TAG)`:

```bash
make image-build-epp IMAGE_REGISTRY=<registry>/<project> EPP_TAG=<tag>
make image-push-epp IMAGE_REGISTRY=<registry>/<project> EPP_TAG=<tag>
```

Point the router Helm values at the image. Alpha plugins also need the flag. Configuration for the chart goes in `pluginsCustomConfig`, selected by `pluginsConfigFile`, as in the [coordinator disaggregation guide values](../../../guides/coord-disaggregation/router/coord-disaggregation.values.yaml):

```yaml
router:
  epp:
    image:
      registry: <registry>/<project>
      repository: llm-d-router-endpoint-picker
      tag: <tag>
    flags:
      allow-experimental-plugins: true
    pluginsConfigFile: "my-plugins.yaml"
    pluginsCustomConfig:
      my-plugins.yaml: |
        apiVersion: llm-d.ai/v1
        kind: EndpointPickerConfig
        plugins:
        - name: my-queue-scorer
          type: queue-scorer
        - type: max-score-picker
        schedulingProfiles:
        - name: default
          plugins:
          - pluginRef: my-queue-scorer
            weight: 1
          - pluginRef: max-score-picker
```

## Observe the scores

At verbosity 4 the EPP logs one `Calculated score` line per scorer, endpoint and request, with the `plugin`, `endpoint` and `score` fields. Set the level with the `v` flag:

```yaml
router:
  epp:
    flags:
      v: "4"
```

Verbosity 4 produces many log lines per request. Use it for short debugging sessions.

A group of requests that arrive within the metrics refresh interval is scored against the same endpoint metrics. A scorer that depends on queue depth or load can then favor the same endpoint for the whole group.
