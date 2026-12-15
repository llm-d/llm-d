# Uncached-Concurrency Autoscaling for P/D Disaggregation

KEDA scales the prefill and decode roles of the [pd-disaggregation guide](../../pd-disaggregation/README.md) independently, each with one `ScaledObject` whose `scalingModifiers` formula combines several Prometheus series into a replica count:

- **Prefill** is sized to the offered *uncached* prompt work: the prompt tokens the router sends to prefill pods, times the share of prompt tokens those pods actually compute.
- **Decode** is sized to its concurrency (requests running or waiting on decode pods), guarded by the offered output-token demand, KV cache usage and inter-token latency (ITL).

Choose this path over [token-aware autoscaling](../keda-epp-token-aware/README.md) when prefix caching absorbs a large or changing share of prompt tokens. A raw prompt-token count then overstates prefill work by the cached share, and a backlog signal such as `llm_d_epp_inflight_tokens` also rises when decode is short.

The design and its evaluation come from [llm-d-autoscaling's `uncached-concurrency` scenario](https://github.com/llm-d/llm-d-autoscaling/blob/main/benchmark/config/scenarios/staging/pd-disaggregation/uncached-concurrency.yaml); see [References](#references). For the KEDA + EPP architecture, see [KEDA with EPP Metrics](../../../docs/architecture/autoscaling/keda-epp.md).

**Status: experimental.** The metrics, formulas and behavior blocks of the `ScaledObject`s in this guide are the scenario's, which was evaluated in simulation and on one GPU stack: DeepSeek-V2-Lite, one H100 per pod, vLLM v0.31.0, llm-d-router v1.0.0, OpenShift Custom Metrics Autoscaler 2.19.0. The decode request-rate guard uses response classifications to exclude HTTP 400/404 refusals; the GPU evaluation does not validate this signal or its response delay. The label selectors, replica bounds and `fallback.replicas` are deployment-specific. On the pd-disaggregation guide's `ocp` overlay (gpt-oss-120b on H100, the same Custom Metrics Autoscaler) every trigger resolves and each role's HPA adds a replica under load, but the constants are not recalibrated for that stack.

**Reference environment:** the [pd-disaggregation guide](../../pd-disaggregation/README.md) on NVIDIA GPUs with vLLM (gpt-oss-120b, 1 prefill pod at TP=1 and 1 decode pod at TP=4), generic Kubernetes with the bundled kube-prometheus-stack (`k8s` overlay) or OpenShift with Thanos Querier (`ocp` overlay).

## What you get

| Object | Targets | Replicas | GPUs at the maximum |
| --- | --- | --- | --- |
| `ScaledObject` `pd-disagg-vllm-prefill-uncached-concurrency` | `DisaggregatedSetRoleScaler` `pd-disagg-vllm-prefill` | 1 to 4 | 4 (TP=1) |
| `ScaledObject` `pd-disagg-vllm-decode-uncached-concurrency` | `DisaggregatedSetRoleScaler` `pd-disagg-vllm-decode` | 1 to 3 | 12 (TP=4) |
| `TriggerAuthentication` `prometheus-auth` | both | | |

At both maxima the pool holds 16 GPUs, two 8-GPU nodes. KEDA creates one HPA per `ScaledObject`.

```text
router (EPP)   ── offered, lam ───────────────────┐
prefill pods   ── comp, done ─────────────────────┼─► Prometheus ─► KEDA ─► one HPA per role ─► DisaggregatedSetRoleScaler
decode pods    ── conc, gen, ok, pods, kv, itl ───┘                                            pd-disagg-vllm-{prefill,decode}
```

## How it works

Every trigger has `threshold: "1"` and reads one raw series. KEDA evaluates each role's `formula` over the triggers by name, and `target: "1"` with `metricType: AverageValue` makes the HPA ask for `ceil(formula)` replicas. The HPA ignores a change within 10 % of the current count, so a pool of `N` pods grows only once the formula exceeds `1.1 × N`.

The worked numbers below are from the [step 1 analysis](https://github.com/llm-d/llm-d-autoscaling/blob/main/benchmark/protocol/verdicts/pd-disaggregation/uncached-concurrency.md) of the reference stack (DeepSeek-V2-Lite, one H100 per pod) and its constants. The `ISL:OSL` mixes are input:output token lengths; "the blend" draws each request from 8192:256, 2048:2048 and 256:4096 with equal weight. A pod's *knee* is the highest load at which it still meets the SLO (TTFT ≤ 2 s, TPOT ≤ 50 ms).

### Prefill

```text
desired = ceil( max(done > 0 ? offered × comp / done : offered, comp) / 37540 )
```

The pool is sized in **computed prompt tokens per second**: the uncached prompt work the router is sending, divided by 70 % of what one prefill pod computes at its knee (`37540 = 0.7 × 53,628` tokens/s). One replica per 37,540 tokens/s of uncached work keeps each pod at about 0.7 of its knee.

| Trigger | PromQL | What it counts | Unit | Role |
| --- | --- | --- | --- | --- |
| `offered` | `sum(rate(llm_d_epp_prefix_prompt_tokens_sum{…, endpoint_role="prefill"}[1m]))` | Prompt tokens of the requests the router sends to a prefill pod. The approximate prefix producer observes each request's prompt length once, after scheduling and before sending | tokens/s | driver |
| `comp` | `sum(rate(vllm:prompt_tokens_by_source_total{…, source="local_compute"}[5m]))` | Prompt tokens the prefill pods computed: prompt minus prefix-cache hits minus KV received from another pod | tokens/s | share numerator; floor |
| `done` | `sum(rate(vllm:prompt_tokens_total{…}[5m]))` | All prompt tokens of the prefills the prefill pods finished, cached or not | tokens/s | share denominator |

**Why `offered × comp / done`.** `offered` counts arrivals at the router, so it keeps rising when prefill saturates; a served signal such as `comp` cannot read above the pool's own capacity. But `offered` counts cached tokens too. `comp / done` is the uncached share, and vLLM writes both counters in the same call for the same finished prefills, so a saturated pool that finishes fewer prefills lowers both and leaves the ratio unbiased. On random prompts the share is 1; with heavy prefix reuse it can be a few percent, and the product follows it as it changes.

**Why `comp` floors it.** `max(…, comp)` keeps the ask at least at the work the pods are already computing, for when the EPP series is late or its token count runs low. Below saturation `comp` never exceeds the driver, so the floor does not decide at steady state.

**The `done > 0 ?` branch.** At idle both 5-minute rates are 0 and the share is undefined; the branch then uses `offered` alone, which is also 0, so the pool rests at `minReplicaCount`.

**Why `/ 37540`.** The divisor is 0.7 × one pod's knee, so each pod runs at about 70 % of the rate at which it starts missing the SLO. For example, 8 req/s of 8192:256 random prompts offer `8 × 8192 = 65,536` uncached tokens/s; the formula reads `65,536 / 37,540 = 1.75` and asks for 2 pods, each computing 32,768 tokens/s, 0.66 of that mix's knee (49,930 tokens/s).

> [!NOTE]
> Unless the router runs a tokenizer, `offered` counts the EPP's estimate of about 4 bytes per token, while `comp`, `done` and the divisor count engine tokens. On the reference GPU stack the estimate read 1.55 to 1.64 × the engine's count on random prompts, so prefill asked for about 1.6 × its target. Configure the router's tokenizer (`router.tokenizer` in the router chart values) so the EPP counts engine tokens, or multiply the divisor by your measured ratio.

### Decode

```text
desired = ceil( max( conc / 510,
                     (ok > 0 ? lam × gen / ok : lam × 2133) / (8.4 × 2133),
                     pods × kv / 0.8,
                     pods × itl / 0.05 ) )
```

The pool is sized in **requests in progress on decode**, at 510 per pod, and never below what the offered output tokens, the KV cache or the ITL SLO call for. Each term is a replica count; the largest wins.

| Trigger | PromQL | What it counts | Unit | Role |
| --- | --- | --- | --- | --- |
| `conc` | `sum(vllm:num_requests_running{…}) + sum(vllm:num_requests_waiting{…})` | Requests in a decode pod's batch, plus those waiting, including requests deferred for a KV transfer. A request enters when the routing sidecar sends its decode leg and leaves at its last token | requests | driver |
| `lam` | `sum(rate(llm_d_epp_scaling_request_total{…, classification=~"retained\|capacity\|unknown"}[1m])) + (sum(rate(llm_d_epp_request_error_total{…, error_code="ServiceUnavailable"}[1m])) or vector(0))` | Dispatched requests excluding confirmed HTTP 400/404 refusals, plus router `ServiceUnavailable` errors. HTTP 429/503 and unresolved dispatched requests retain demand | requests/s | offered-demand guard |
| `gen` | `sum(rate(vllm:generation_tokens_total{…}[5m])) or vector(0)` | Output tokens decode produced | tokens/s | mean output length, numerator |
| `ok` | `sum(rate(vllm:request_success_total{…}[5m])) or vector(0)` | Requests decode finished, any finish reason | requests/s | mean output length, denominator |
| `pods` | `count(count by (pod) (vllm:num_requests_running{…})) or vector(0)` | Decode pods exporting metrics | pods | multiplier for the two per-pod guards |
| `kv` | `avg(vllm:kv_cache_usage_perc{…}) or vector(0)` | Mean decode KV cache usage; idle prefix-cached blocks count as free | fraction | KV guard |
| `itl` | `(histogram_quantile(0.9, sum by (le) (rate(vllm:inter_token_latency_seconds_bucket{…}[2m]))) > 0) or vector(0)` | p90 gap between consecutive outputs of a request; `> 0` drops an idle window's NaN | seconds | ITL guard |

What each term sizes:

- **`conc / 510`** sizes decode to the requests it holds, 510 per pod. By Little's law `conc = λ × W`, where `W` is a request's decode residency, so it follows output length with no per-mix capacity constant. It sees only what prefill has passed on: while prefill is short it lags demand.
- **The offered-demand term** is the router's request rate × the mean output length (`gen / ok`), in output tokens/s, over one pod's output tokens/s at its knee (`8.4 × 2133 = 17,917`). It reads HTTP response classifications at the router. Headers for non-streaming requests can arrive after generation; unresolved dispatched requests count at stream termination. Keep the concurrency, KV and ITL guards to cover work before classification. Before the first completion in a 5-minute window, `ok > 0 ?` substitutes the prior mean length 2133.
- **`pods × kv / 0.8`** is the total KV in use over 0.8 of a pod: long contexts can fill a pod's KV cache before it holds 510 requests, and `conc` then stops rising.
- **`pods × itl / 0.05`** adds pods in proportion to the ITL p90 over the 50 ms SLO; ITL above its SLO means decode is short.

Which term wins:

- **Below the knee, the offered-demand term.** The two proportional terms were calibrated at the same operating point, so their ratio is `35.1 × W / OSL`: they are equal at a decode residency of `510 / 17,917 = 28.46` ms per output token, the knee's own. Below the knee residency is shorter and the offered term is larger.
- **Past the knee, `conc`.** With the blend at 14.0 req/s on 2 pods (1.08 × the knee per pod), `conc ≈ 1,010` reads 1.98 and the offered term `14.0 / 8.4 = 1.67`. Both are within 10 % of 2, so the HPA holds 2 pods where 3 meet the SLO.
- **On prefill-heavy mixes, the KV guard.** At 40 req/s of 8192:256, about two pods' knee, `conc ≈ 304` reads 0.60 and the offered term `40 × 256 / 17,917 = 0.57`: both drivers ask for 1 pod. Each sequence holds about 8,400 tokens, so 152 of them fill a pod's KV cache, and `kv` sizes the pool. It adds a pod once the mean passes `0.8 × 1.1 = 0.88`, which on the blend is about 7.15 req/s per pod.
- **When latency degrades, the ITL guard.** At the knee the ITL p90 read 0.029 s, so the term reads 0.58 per pod; it adds a pod once p90 passes 0.055 s. In the simulation p90 stayed below that up to 1.25 × the knee.

At idle every term is near 0 and both roles rest at `minReplicaCount`.

### Why the behavior blocks differ

| Role | Scale up | Scale down |
| --- | --- | --- |
| Prefill | after 15 min of sustained demand, 1 pod per 5 min | after 60 min, 1 pod per 10 min |
| Decode | at once, up to +4 pods or +100 % per 15 s (the Kubernetes default) | after 5 min, 1 pod per 2 min |

Each prefill scale event costs prefix recomputes: a new prefill pod starts with an empty prefix cache, and a removed one strands the prefixes it held. The 15-minute window keeps a burst that drains on its own from buying a pod. It was chosen to exceed the time two prefill pods need to absorb a fill of an agentic session working set; on the reference GPU stack every prefill scale-up came 915 to 952 s after the formula first asked for it. Decode holds each request only for its own generation, so it can follow load quickly.

### Failure semantics

`offered`, `comp`, `done`, `conc` and `lam` have no `or vector(0)` and set `ignoreNullValues: "false"`: a missing series is a scaler error, not zero demand. `fallback` (`failureThreshold: 3`, `behavior: currentReplicasIfHigher`) then holds the current replica count, or `replicas: 1` if higher. While fallback is active KEDA does not apply the formula, so a Prometheus outage or a lost EPP series freezes the pool instead of scaling it in.

The guards and the mean-length inputs (`gen`, `ok`, `pods`, `kv`, `itl`) default to 0, which removes them from the `max()` without stopping the drivers.

The router initializes all `llm_d_epp_scaling_request_total` classifications to zero. Idle and refused-only traffic therefore yield zero decode demand after two scrapes. A missing metric remains a scaler error. Verify that every selected EPP replica exports the metric: aggregation can conceal unsupported replicas during a mixed-version rollout. The prefill `llm_d_epp_prefix_prompt_tokens` series appears only with the first request after each EPP start; send one request to initialize it.

The classification excludes the demonstrated HTTP 400/404 refusals only. Other statuses retain demand conservatively, including HTTP 429 that may represent a quota. Opaque, unsupported and gRPC responses count as `unknown` at termination. Failures inside an HTTP 200 stream remain counted. Prefill failures forwarded by the sidecar retain the same status policy; this signal cannot identify which role lacks capacity. Prefill prompt-token accounting is independent.

### Open- vs closed-loop load

The worked numbers assume **open-loop** arrivals: a request rate that continues regardless of how fast the pool answers. Under **closed-loop** load, where a fixed number of clients each wait for a reply before sending again, the readings depend on the pool's own latency. `conc` settles near the number of clients whatever the decode pool size, and `offered` rises as added prefill pods shorten each request. Load with a constant request rate to reproduce the replica counts above.

## Prerequisites

1. **KEDA and a monitoring stack with Prometheus over HTTPS.** See [autoscaling prerequisites](../README.md#prerequisites) and the [Prometheus Setup Guide](../../../docs/operations/observability/setup.md). On OpenShift, the Custom Metrics Autoscaler; it must support `fallback.behavior` and `scalingModifiers` (the reference stack ran 2.19.0).

2. **The [pd-disaggregation guide](../../pd-disaggregation/README.md) deployed with `MONITORING=true`.** The EPP triggers (`offered`, `lam`) need the router's ServiceMonitor, and the vLLM triggers need the model servers' PodMonitors (`recipes/modelserver/components/monitoring-pd`); without them the drivers error and fallback holds the pool. The guide also needs:
   - **A router build exporting `llm_d_epp_scaling_request_total` with `retained`, `capacity`, `refused` and `unknown` classifications**, and `llm_d_epp_prefix_prompt_tokens` with its `endpoint_role` label. The scaling counter requires the companion router change for [issue #3249](https://github.com/llm-d/llm-d/issues/3249); do not apply this decode manifest to a release without it. Verify all selected EPP replicas before enabling scaling.
   - **`approx-prefix-cache-producer`** in the router config, which the pd-disaggregation router values register. Its `maxPrefixTokensToMatch` caps the blocks it hashes for matching, not the prompt length it records.
   - **Flow control off**, as in the pd-disaggregation router values. The classification counter covers dispatched requests, so `lam` does not include requests still queued in the router. The `ServiceUnavailable` term preserves the guide's existing pre-dispatch failure behavior; it does not identify GPU saturation exclusively.
   - **vLLM v0.31.0 or later**, the guide's image, which emits every vLLM series read here.

3. **Both DisaggregatedSet roles handed to KEDA**, which requires a single slice: Deploy step 1.

4. **Your own constants**, if your stack is not the reference one. See [Calibrate the constants](#calibrate-the-constants).

## Deploy

Set the guide environment variables:

<!-- guide:env.static start -->
```bash
export BRANCH=main
export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))
export NAMESPACE=llm-d-pd-disaggregation
export MONITORING_NAMESPACE=llm-d-monitoring
export ENV=existing # options: existing, ocp
export OVERLAY_ROOT=${REPO_ROOT}/guides/workload-autoscaling/keda-epp-uncached-concurrency/pd-disaggregation
```
<!-- guide:env.static end -->

Source the common guide environment variables:

<!-- guide:env.source start -->
```bash
source ${REPO_ROOT}/guides/env.sh
```
<!-- guide:env.source end -->

### 1. Hand both roles to KEDA

Set both roles' scaling mode to `External` and the set to a single slice; the ScaledObjects then target the auto-created `pd-disagg-vllm-prefill` and `pd-disagg-vllm-decode` `DisaggregatedSetRoleScaler`s:

<!-- guide:deploy.external_scaling start -->
```bash
kubectl get disaggregatedset pd-disagg-vllm -n ${NAMESPACE} -o json \
  | jq '.spec.slices = 1 | .spec.roles |= map(.scaling = {"mode": "External"})' \
  | kubectl replace -f -
```
<!-- guide:deploy.external_scaling end -->

### 2. Create the TriggerAuthentication Secret (generic Kubernetes only)

On OpenShift, skip this step: the `ocp` overlay provisions its own token. On generic Kubernetes, copy the bundled Prometheus ServiceAccount's token and CA into a `prometheus-token` Secret in the workload namespace:

<!-- guide:deploy.prometheus_auth start -->
```bash
# only when ENV=existing:
SERVICEACCOUNT_SECRET=$(kubectl get serviceaccount prometheus -n ${MONITORING_NAMESPACE} -o jsonpath='{.secrets[0].name}')
TOKEN=$(kubectl get secret ${SERVICEACCOUNT_SECRET} -n ${MONITORING_NAMESPACE} -o jsonpath='{.data.token}' | base64 -d)
CA_CRT=$(kubectl get secret ${SERVICEACCOUNT_SECRET} -n ${MONITORING_NAMESPACE} -o jsonpath='{.data.ca\.crt}' | base64 -d)
kubectl create secret generic prometheus-token \
  --from-literal=token="${TOKEN}" \
  --from-literal=ca.crt="${CA_CRT}" \
  --dry-run=client -o yaml | kubectl apply -f - -n ${NAMESPACE}
```
<!-- guide:deploy.prometheus_auth end -->

### 3. Edit the manifests

In [`pd-disaggregation/base/`](./pd-disaggregation/base/), edit:

- **`namespace` and `job`** in every query, if your namespace or router release name differs. The [prefill manifest](./pd-disaggregation/base/prefill-scaledobject.yaml) explains how each selector picks its role and when to add a `pod` regex. Kustomize cannot reach inside a PromQL string.
- **the constants** in both formulas: see [Calibrate the constants](#calibrate-the-constants).
- **`minReplicaCount`, `maxReplicaCount`**.
- **`serverAddress`** in every trigger, if your Prometheus is not the bundled llm-d stack.
- **On OpenShift, three values in [`pd-disaggregation/ocp/kustomization.yaml`](./pd-disaggregation/ocp/kustomization.yaml)**, if your namespace differs: `namespace`, and the ClusterRoleBinding patch's name suffix and subject namespace. `kubectl apply -n` does not override the overlay's `namespace` (the apply fails with a namespace mismatch), and the namespace transformer does not rewrite the binding's subject.

### 4. Apply the ScaledObjects and TriggerAuthentication

On generic Kubernetes, apply the `k8s` overlay:

<!-- guide:deploy.apply_k8s start -->
```bash
# only when ENV=existing:
kubectl apply -k ${OVERLAY_ROOT}/k8s -n ${NAMESPACE}
```
<!-- guide:deploy.apply_k8s end -->

On OpenShift, apply the `ocp` overlay instead:

<!-- guide:deploy.apply_ocp start -->
```bash
# only when ENV=ocp:
kubectl apply -k ${OVERLAY_ROOT}/ocp -n ${NAMESPACE}
```
<!-- guide:deploy.apply_ocp end -->

The `ocp` overlay points every trigger at Thanos Querier with `authModes: bearer` and authenticates through the shared `recipes/autoscaling/metrics-reader` component, as described for the [token-aware guide's OpenShift overlay](../keda-epp-token-aware/README.md#openshift).

## Verify

Send at least one request through the router first (the pd-disaggregation guide's Verify step): this initializes the prefill EPP series. The decode classification counter initializes independently.

Check that both ScaledObjects are ready and KEDA has created one HPA per role:

<!-- guide:verify.tests.scaledobject_hpa start -->
```bash
kubectl get scaledobject -n ${NAMESPACE}
kubectl wait --for=condition=Ready scaledobject --all -n ${NAMESPACE} --timeout=120s
kubectl get hpa -n ${NAMESPACE}
```
<!-- guide:verify.tests.scaledobject_hpa end -->

Expected output with both roles idle, trimmed to the columns that carry the result:

```text
NAME                                          SCALETARGETNAME          READY   ACTIVE   FALLBACK   TRIGGERS
pd-disagg-vllm-decode-uncached-concurrency    pd-disagg-vllm-decode    True    False    False      prometheus
pd-disagg-vllm-prefill-uncached-concurrency   pd-disagg-vllm-prefill   True    False    False      prometheus

NAME                                                   REFERENCE                                           TARGETS     REPLICAS
keda-hpa-pd-disagg-vllm-decode-uncached-concurrency    DisaggregatedSetRoleScaler/pd-disagg-vllm-decode    0/1 (avg)   1
keda-hpa-pd-disagg-vllm-prefill-uncached-concurrency   DisaggregatedSetRoleScaler/pd-disagg-vllm-prefill   0/1 (avg)   1
```

With `scalingModifiers` each HPA reads one composite metric, so `TARGETS` shows one pair: the formula's value divided by the current replica count, against `1`.

`Ready=True` only proves the scaler configuration parses. Confirm the queries resolve:

<!-- guide:verify.tests.trigger_metrics start -->
```bash
kubectl get scaledobject -n ${NAMESPACE} -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{range .status.conditions[?(@.type=="Fallback")]}{.status}{" "}{.reason}{end}{"\n"}{end}'
kubectl get hpa -n ${NAMESPACE} -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{range .status.conditions[?(@.type=="ScalingActive")]}{.status}{" "}{.reason}{end}{"\n"}{end}'
kubectl get hpa -n ${NAMESPACE}
```
<!-- guide:verify.tests.trigger_metrics end -->

Expected output of the first two commands:

```text
pd-disagg-vllm-decode-uncached-concurrency            False NoFallbackFound
pd-disagg-vllm-prefill-uncached-concurrency           False NoFallbackFound
keda-hpa-pd-disagg-vllm-decode-uncached-concurrency   True ValidMetricFound
keda-hpa-pd-disagg-vllm-prefill-uncached-concurrency  True ValidMetricFound
```

Both ScaledObjects define `fallback`, so a trigger that fails three evaluations in a row does not show as `<unknown>` in the HPA's `TARGETS`: KEDA sets `Fallback` to `True` and serves a value that holds the current replica count. The events of `kubectl describe scaledobject -n ${NAMESPACE}` carry the scaler error.

## Cleanup

<!-- guide:cleanup start -->
```bash
# only when ENV=existing:
kubectl delete -k ${OVERLAY_ROOT}/k8s -n ${NAMESPACE} --ignore-not-found=true

# only when ENV=ocp:
kubectl delete -k ${OVERLAY_ROOT}/ocp -n ${NAMESPACE} --ignore-not-found=true

# only when ENV=existing:
kubectl delete secret prometheus-token -n ${NAMESPACE} --ignore-not-found=true

kubectl get disaggregatedset pd-disagg-vllm -n ${NAMESPACE} -o json \
  | jq '.spec.roles |= map(del(.scaling))' \
  | kubectl replace -f -
```
<!-- guide:cleanup end -->

## Troubleshooting

- **A ScaledObject stays in fallback with an idle router.** The prefill EPP series appears with the first request; decode requires the classification metric on every router replica. See [Failure semantics](#failure-semantics).
- **A vLLM trigger fails to resolve.** Check that the PodMonitors exist (`kubectl get podmonitor -n ${NAMESPACE}`) and that each role's series carries the `job` the query pins: `count by (job) (vllm:num_requests_running{namespace="llm-d-pd-disaggregation"})` should return `llm-d-pd-disaggregation/prefill` and `llm-d-pd-disaggregation/decode`, one each.
- **`offered` fails to resolve with traffic flowing.** Check the EPP job and producer: `count by (job, plugin_name, endpoint_role) (llm_d_epp_prefix_prompt_tokens_count{namespace="llm-d-pd-disaggregation"})` should return one series with `endpoint_role="prefill"`.

## Calibrate the constants

The shipped constants were calibrated for DeepSeek-V2-Lite on one H100 per pod; the pd-disaggregation guide serves gpt-oss-120b on 1 prefill pod at TP=1 and 1 decode pod at TP=4, so recompute them from your own knees before relying on them. Measure each role's knee with the other role pinned high enough not to bind, on the request mix you expect. The rules are those of the reference evaluation's [step 3 calibration](https://github.com/llm-d/llm-d-autoscaling/blob/main/benchmark/protocol/verdicts/pd-disaggregation/uncached-concurrency-step3.md#calibration-of-the-glm-53-constants):

| Constant | Reference value | Rule |
| --- | --- | --- |
| prefill divisor | `37540` | 0.7 × the computed prompt tokens/s one prefill pod sustains at its knee (53,628 on the reference blend). Measure it under load with decode not binding, not on an idle stack |
| decode concurrency per pod | `510` | 1.3 × the requests (running + waiting) one decode pod holds at its knee (392) |
| decode completions per pod | `8.4` | 1.3 × the requests/s one decode pod completes at its knee (6.461) |
| mean output length | `2133` (both places) | the mean output length of your mix; the reference blend's is `(256 + 2048 + 4096) / 3` |
| ITL SLO | `0.05` | your ITL (TPOT) SLO, in seconds |
| KV guard | `0.8` | the mean decode KV usage to act at; not a capacity constant |

The 1.3 factor targets past the knee: on the reference GPU stack decode held one pod fewer than needed at 0.7 × the pool's capacity, and at each decode knee the `kv` and `itl` guards, not the drivers, were the first terms past the HPA's tolerance. For headroom, use 0.7 × the knee for decode as for prefill (`conc / 274` and `8.4 → 4.52` on the reference stack); the two proportional terms then still hand over at the same residency.

### Replica bounds

`minReplicaCount: 1` on both roles matches the pd-disaggregation guide's footprint of 1 prefill and 1 decode pod. The reference evaluation used 2 for both, so that pods remain for warm requests while cold sessions compute their first prompts. Size each floor to your base load; never 0, since a role with no pod fails every request.

The maxima (4 prefill, 3 decode) bound the pool at 16 GPUs. Raise them to your GPU budget: peak GPUs = prefill max × prefill TP + decode max × decode TP.

### Prefill scale-up window

The 900 s window must exceed the time the prefill floor needs to absorb a fill of the shared session working set: working set × copies ÷ (floor × the knee). Without a shared working set, for example on random prompts, the step 1 analysis suggests 120 to 300 s, so that prefill follows load within one cold start.

## References

- The scenario: [`uncached-concurrency.yaml`](https://github.com/llm-d/llm-d-autoscaling/blob/main/benchmark/config/scenarios/staging/pd-disaggregation/uncached-concurrency.yaml) in llm-d-autoscaling.
- Its evaluation: [step 1, static signal analysis](https://github.com/llm-d/llm-d-autoscaling/blob/main/benchmark/protocol/verdicts/pd-disaggregation/uncached-concurrency.md) (per-trigger semantics, source citations, failure cases); [step 3, simulation](https://github.com/llm-d/llm-d-autoscaling/blob/main/benchmark/protocol/verdicts/pd-disaggregation/uncached-concurrency-step3.md) (calibration); [step 5, GPU run](https://github.com/llm-d/llm-d-autoscaling/blob/main/benchmark/protocol/verdicts/pd-disaggregation/uncached-concurrency-step5.md).
- Metrics: [Router (EPP) Metrics](../../../docs/operations/observability/router-metrics.md), [Model Server Metrics](../../../docs/operations/observability/model-server-metrics.md), and vLLM's [`loggers.py` at v0.31.0](https://github.com/vllm-project/vllm/blob/v0.31.0/vllm/v1/metrics/loggers.py) for `vllm:prompt_tokens_by_source_total` and `vllm:request_success_total`.
- [Autoscaling DisaggregatedSet roles](../../../docs/operations/disaggregation/disaggregatedset.md#autoscaling-roles).

## Prometheus regression tests

Run the CPU-only query tests with Prometheus `promtool` on PATH:

<!-- llm-d-cicd:skip -->
```bash
python3 guides/workload-autoscaling/keda-epp-uncached-concurrency/tests/test_decode_demand.py
```

The tests read the manifest's `lam` query and check refusal, capacity, delayed-response, reset and missing-telemetry cases. They evaluate the decode demand term with the other guards set to zero.
