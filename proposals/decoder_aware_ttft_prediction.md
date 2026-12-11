# Pair-conditioned TTFT prediction and optional joint P/D routing

Tracking discussion: [llm-d-router #4790](https://github.com/llm-d/llm-d-router/issues/4790).

## Summary

In prefill/decode (P/D) disaggregated serving, time to first token (TTFT)
can depend on the destination decode endpoint as well as the prefill
endpoint. This proposal defines decoder-aware TTFT prediction and an optional joint
P/D endpoint selection policy for requests whose split execution path has
already been selected. It separates the feature contract and selected-pair
shadow evaluation from the subsequent, explicitly enabled routing policy,
so existing deployments retain their prediction, scheduling and admission
behavior by default.

## Motivation

In the tested llm-d-router v1.0.0 and llm-d-latency-predictor v0.9.0
implementations, the native streaming TTFT label measures the interval from
EPP dispatch until the first nonterminal response body callback. For a P/D
request, the label is associated with the prefill endpoint, whose load and
cache features are used for TTFT prediction. It is not a measurement of
prefill computation alone. The same relationship is present on the
reviewed [Router main revision](https://github.com/llm-d/llm-d-router/blob/3d81f830cbfce467add911fd0e5ab9345c0765bf/pkg/epp/framework/plugins/requesthandling/dataproducer/predictedlatency/requestcontrol_hooks.go#L252-L279)
and its [training entry construction](https://github.com/llm-d/llm-d-router/blob/3d81f830cbfce467add911fd0e5ab9345c0765bf/pkg/epp/framework/plugins/requesthandling/dataproducer/predictedlatency/training.go#L133-L142).

Decode scheduling and remote KV loading may delay that first response.
The existing prefill-only feature vector cannot describe the destination
decode endpoint's state directly. This is distinct from the pair-dependent
KV transfer characteristics investigated in
[latency-predictor issue #30](https://github.com/llm-d/llm-d-latency-predictor/issues/30).
If predicted TTFT depends on both endpoints, ranking prefill endpoints
independently of the decode destination can miss a useful pair. Joint
endpoint selection can use that information, but only if prediction is
reliable and the added prediction cost fits the routing budget.

### Experimental evidence

The accelerator experiments used Qwen3-32B BF16, TP2, a two-node 4P4D
configuration (16 Ascend 910B2 accelerators), vLLM-Ascend v0.32.0rc1 and
Mooncake. These measurements are specific to the tested backend and
configuration; they are not claims of general production performance.

#### Mechanism and same-request feature ablation

In a direct P/D sidecar probe bypassing EPP, median client TTFT for a
512-token input and four-token output increased from 381 ms (idle decode)
to 1,162 ms (one background decode request). Five repeats were run for each
condition. Measured KV transfer was about 16 ms. Much of the observed extra
time was in the D-side scheduler and worker path.

An offline experiment trained mean-objective XGBoost 3.2.0 models (200
trees, max depth 6, seed 42) on the same chronological training rows and
evaluated them on identical native TTFT labels, with and without three
predispatch D features: waiting requests, in-flight requests, and KV-cache
utilization. Neither fit used its held-out test labels.

| Train -> test | Labels (train/test) | P-only MAPE | P+D MAPE | P-only / P+D MAE |
| --- | ---: | ---: | ---: | ---: |
| RR round 1 -> RR round 2 | 7,961 / 7,863 | 132.95% | 48.89% | 4,289 / 2,408 ms |
| Both warmups -> formal | 15,824 / 6,120 | 80.55% | 13.28% | 1,566 / 431 ms |

The two round-robin (RR) warmups use the same source trace window and
distinct executions. Formal traffic uses a different source window, with
offered rates of 1.2, 1.8 and 2.6 requests/s. The formal comparison is
conditional on the 6,120 admitted and completed requests with valid native
labels; 344 client-disconnect labels out of 6,464 completed requests were
excluded. The fraction within 20% relative error increases from 6.31% to
82.27%.

Using the p90 quantile objective on the same formal split reduces pinball
loss from 526.59 to 212.63 ms, but empirical coverage changes from 98.07%
to 75.21% (nominal 90%). In the RR split, pinball loss reduces from 1,605.20
to 763.80 ms and coverage from 88.58% to 86.57%.

A separate p90 validation uses 7,035 verified training request pairs
(2,521 matched TTFT fit rows and 6,920 TPOT fit rows after the existing
bucket cap), 2,169 independent calibration pairs, and 2,181 held-out test
pairs. The two variants (P13 and PD16) have the same TTFT fit/test rows,
native labels and shared TPOT model; test labels are used neither for
fitting nor calibration.

| Post-hoc adjusted p90 TTFT on identical test rows | P13 | PD16 |
| --- | ---: | ---: |
| Pinball loss (ms) | 1,922.22 | 1,591.27 |
| MAE (ms) | 4,629.62 | 2,985.56 |
| Empirical coverage (nominal 90%) | 81.89% | 82.62% |

PD16 reduces pinball loss by 17.22% and MAE by 35.51%. Both variants
under-cover on the independent test, particularly at the highest offered
load. These same-request comparisons support the feature contract; they do
not establish calibrated p90 predictions or actual missing-telemetry
behavior.

#### Exploratory online endpoint-selection comparison

Four policies were exercised in separate completed deployments of the same
4P4D configuration, using the same offered trace, fixed reference SLO,
frozen models and priority-zero requests. Each policy received 13,440
formal requests (40 minutes at each of 1.2, 1.8 and 2.6 requests/s); pilot
traffic is excluded. No policy hard-rejected requests based on predicted
SLO. The native reference retains native P-side loose affinity/TTFT and
D-side TPOT scoring and picking under a non-sheddable profile adjusted for
this experimental admission setting; it is not an unmodified deployment of
upstream main. The experimental independent control uses the same decode
selection and prefill ranking objective as D-first, but with P-only TTFT.
D-first and exhaustive use the same frozen P+D and TPOT models but
different search policies.

| Policy | Completed | Workload timeouts | Other failures | SLO attainment | Goodput (req/s) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Native reference | 12,831 | 609 | 0 | 30.86% | 0.435 |
| Independent (P13) | 13,163 | 277 | 0 | 23.33% | 0.338 |
| D-first (PD16) | 13,246 | 194 | 0 | 26.18% | 0.371 |
| Exhaustive (PD16) | 13,308 | 131 | 1 | 32.43% | 0.483 |

SLO attainment counts successful requests meeting both applicable TTFT and
TPOT targets over all offered requests; timeouts and failures remain in the
denominator. Goodput uses the measured wall-clock interval including
request drainage. At 2.6 requests/s, exhaustive's attainment is 19.54%
versus 16.06% for the native reference; completed-request client TTFT p90
is 299.38 s versus 532.20 s. All policies experience overload effects.
Exhaustive has the highest observed goodput in this deployment but D-first
does not outperform the native reference on that metric. Online native
TTFT-label p90 coverage is 73.01%, 56.34%, 63.42% and 62.12% in
table order, conditional on available native labels; all are below the
nominal 90% target.

These are single matched workload executions per policy, not independent
repetitions. Policy and feature differences change realized endpoint
states and completed-request cohorts; completed-only latency excludes
timeouts. The online comparison motivates optional pair selection, but
cannot isolate the feature effect or establish statistical significance,
calibration, or better performance on other backends.

#### Prediction search cost

A CPU-only benchmark executed the Go EPP producer/admission/scheduler path
with a real HTTP predictor, serial synthetic all-eligible endpoints, frozen
models and coalescing disabled. It contains three independent runs per
pool size and mode (36 cases, 57,333 calls). The following numbers are
pooled per-call wall-clock p50/p95 in milliseconds, not accelerator serving
latencies or concurrent production capacity measurements.

| Pool size | Native | Joint, chunks of at most 100 rows | Joint, single TTFT batch |
| --- | ---: | ---: | ---: |
| 4P4D | 19.86 / 20.20 | 47.28 / 50.97 | 46.69 / 48.00 |
| 8P8D | 20.27 / 20.65 | 49.82 / 50.28 | 49.71 / 50.28 |
| 16P16D | 21.22 / 22.17 | 102.57 / 104.10 | 55.75 / 56.43 |
| 32P32D | 23.10 / 23.89 | 314.13 / 317.20 | 80.10 / 81.05 |

At 32P32D the single TTFT batch reduces predictor RPCs from 12 to 2 and
pooled mean wall latency from 315.21 to 80.61 ms, versus 23.25 ms for
native. Joint modes evaluate 1,056 rows (32 D TPOT plus 1,024 pair TTFT),
compared with 64 rows for native. The larger batch is enabled by a
test-only row cap, not a change to the production limit. Batching reduces
round-trip overhead, not the number of pairs; larger pools still require
an explicit search and latency budget.

### Goals

- Define a pair-conditioned TTFT feature contract and validate its
  incremental predictive utility on real, held-out observations.
- Capture dispatch-time D state for the actual P/D pair, with
  selected-pair shadow evaluation before changing routing decisions.
- Design separately enabled D-first and budget-bounded joint endpoint
  selection within an existing split execution path.
- Quantify prediction quality, calibration, SLO goodput, terminal outcomes,
  and the cost of pair search while preserving existing compatibility,
  eligibility and admission semantics.
- Coordinate the shared feature contract with
  [Router RFC #4218](https://github.com/llm-d/llm-d-router/issues/4218).

### Non-Goals

- Change default P/D routing, SLO admission, priority or shedding behavior.
- Choose between whole-request and split execution in heterogeneous pools;
  see [Router #4735](https://github.com/llm-d/llm-d-router/issues/4735)
  and [#4736](https://github.com/llm-d/llm-d-router/pull/4736).
- Change TPOT features, model objectives or engine scheduling defaults.
- Add network topology or KV-transfer estimates.
- Require an unbounded Cartesian search, an additional always-on service,
  or claim support for untested serving configurations.

## Proposal

Provide an optional pair-conditioned TTFT estimator for dedicated streaming
P and D endpoints and use it for a separately enabled joint selection
policy. The design has two independently reviewable implementation phases:

1. **Feature contract and selected-pair shadow:** define capture, model
   compatibility and evaluation with no routing change.
2. **Opt-in pair selection:** after the existing execution-path logic selects
   split serving, rank legal P/D candidates using the estimator; use
   D-first as a linear-cost option and bounded pair search as a second
   option. Exhaustive search is an evaluation reference or small-pool
   option subject to the budget, not a requirement for every deployment.

The feature contract can be reviewed and implemented independently of the
policy. Phase two requires separate implementation review of eligibility,
fallback, calibration and cost; the default route does not depend on
its availability. No new heterogeneous-pool path handler is proposed.

## Design Details

### Phase 1: Feature contract and capture

The optional feature group describes the destination D endpoint:

| Signal | Definition |
| --- | --- |
| Waiting requests | Latest decode waiting-request metric at capture |
| In-flight requests | Router's dispatched request count for that endpoint |
| KV-cache utilization | Latest decode KV-cache fraction at capture |

The in-flight count is a router observation, not necessarily the active
execution batch. Naming, ownership and encoding of the group will be
reviewed with the shared feature schema maintainers. Capture each signal's
availability and observation time or freshness at the defined predispatch
point. A fresh observed zero is valid; unavailable, stale, or invalid
values are distinct states. Require finite, nonnegative values and a valid
KV-cache fraction. Do not fabricate joint inputs from missing or partial
metrics. The freshness criterion is part of the agreed capture contract.

Retain the request and endpoint snapshot and identities through scheduling
and response processing. For a request using an actual split path, use the
same selected-pair snapshot for shadow prediction and the native streaming
TTFT training label; do not reread D load when a label arrives. Requests
that bypass prefill, use unsupported roles or lack a valid snapshot retain
the ordinary prediction path. No D-state feature is added to TPOT.

For valid snapshots, compare P-only and pair-conditioned predictions on
the same request and label without changing its route. For unavailable,
stale or invalid snapshots, preserve P-only fallback, skip the joint
estimate and record the fallback reason.

For the runtime slice, define the eligible selected-pair cohort at the
predispatch capture point, independently of D-signal availability and
terminal outcome. Count each eligible request once, including failed,
timed-out, cancelled and no-first-token requests. The fallback rate is the
number of these requests taking the P-only fallback divided by the full
eligible cohort size. Report native TTFT label availability (valid label
count divided by request count) overall and separately for fallback and
non-fallback requests. For each slice, compute prediction error and
quantile coverage only on requests with a corresponding valid prediction
and valid native TTFT label, and report the evaluated sample counts.

On the fully observed test cohort, controlled masking should separately
evaluate fallback sensitivity on an identical request mix. It is not evidence
of actual runtime missingness. The archived experiments contain numeric D
features but not per-signal freshness provenance, so this validation remains
open.

### Phase 2: Joint P/D endpoint selection

The selection policy operates only after the existing handler selects a
supported split path. Let `P` and `D` be the legal dedicated prefill and
decode candidates under existing profiles, filters, endpoint eligibility,
health, model and applicable affinity constraints. Restrict them to pairs
compatible with the selected execution path; D candidates have at least
one compatible P endpoint. Capture their predispatch states once and
retain the selected pair as request-scoped state across both profiles. The prototype enumerates dedicated-role
endpoints in a homogeneous split pool; integration with the full existing
filter and path machinery is an implementation requirement.

#### Decode preference

Predict TPOT for D candidates in one logical bulk operation with the
unchanged TPOT estimator. For a positive finite prediction `t(d)`, let
`L(d)` be the stricter of the positive request TPOT target and the
reported positive minimum tracked TPOT target on that endpoint, if
available, and `b` the configured TPOT SLO buffer (1 in the prototype).
When a positive limit applies, define headroom `h(d) = b * L(d) - t(d)`;
otherwise treat the D endpoint as unconstrained and set `h(d) = -t(d)`. Prefer the set of D candidates with
valid predictions and nonnegative headroom, or with no positive limit.

For a non-sheddable request, if the preferred set is empty but valid D
predictions exist, the prototype retains the largest-headroom D endpoint
as a best-effort choice. Let `D_search` be the preferred set or this
single best-effort candidate. A best-effort choice is not a guarantee
that a target is met. Existing policy, rather than this score, remains
authoritative for admission and shedding.

#### Pair-conditioned TTFT ranking

Let `f(p,d)` be the TTFT predicted from request, P and D state for a legal
pair. Use positive finite predictions only.

- **D-first:** select the D endpoint with greatest headroom in the
  `D_search` set, then evaluate `f(p,d)` for legal P candidates conditioned
  on that D in a second logical bulk operation and select the minimum.
  The experimental independent control uses the same D selection but
  evaluates P-only TTFT.
- **Exhaustive reference:** evaluate `f(p,d)` for all legal pairs across
  `D_search` in the second logical bulk operation and select the
  minimum predicted TTFT. For equal TTFT, prefer greater D headroom;
  the prototype retains the first encountered pair on remaining ties.
  Production integration should define deterministic candidate ordering.

This objective is per-request greedy endpoint ranking, not a global
capacity optimization. TTFT and TPOT targets provide preferences; for a
non-sheddable request a predicted SLO miss alone must not be a hard
rejection. The prototype tracks TTFT feasibility against the request
TTFT target without the TPOT buffer; the ranking objective remains
minimum predicted TTFT. A finite but predicted-infeasible pair is
different from an unavailable estimate or a genuinely empty legal
candidate set.

If joint data, model support or predictions are unavailable, or the search
exceeds its budget, preserve the existing ordinary routing path with its
filters and admission semantics, and record the fallback reason. Do not
interpret a predictor error as proof of infeasibility. The experimental
prototype reports prediction unavailable on missing selection state and
rejects an empty selection; the production fallback and mixed-profile
integration are requirements to validate, rather than properties
established by the prototype.

#### Bounded prediction cost

D-first evaluates at most `|D| + |P|` rows, versus up to
`|D| + |P| * |D_search|` for exhaustive search. The worst case is
quadratic for equal-sized pools. Each uses two logical bulk predictions,
although actual wire calls depend on the row cap and coalescing. A 4P4D
exhaustive request evaluates at most four D rows and sixteen pair rows in the two
operations.

The enabled policy must respect predictor-supported row limits, a candidate
budget and a request-time budget. For larger pools, one candidate reduction
option is to retain the highest-headroom D candidates up to a budgeted
limit, then evaluate legal pairs for that subset. Choose the limit within
the agreed total row/time budget; if it cannot be satisfied, use D-first
or the ordinary routing fallback. Chunking can satisfy a per-RPC row cap
but does not itself bound the total candidate rows or time. Evaluate
pruning and budget selection against the exhaustive reference for quality
as well as cost. The CPU benchmark does not justify increasing the
production batch limit or imposing the joint cost on default routes.

### Compatibility and rollout

Use independently named `experimental` options, off by default, for the
feature and the selection policy. The feature can be enabled for shadow
capture alone; selection requires compatible feature and model support.
Agree on the existing schema/artifact version mechanisms with maintainers
rather than adding a second protocol. An old model or missing D features
must not be interpreted as a valid joint model. Training, holdout,
inference and reload use matching ordered features and preprocessing.

Older clients, predictors and model artifacts remain supported on the
ordinary path. Keep the compatible P-only predictor available for shadow
comparison and fallback. With the flags disabled, preserve routing, non-P/D
and TPOT behavior. With shadow enabled but selection disabled, preserve
routing and admission decisions. Rollback, missing telemetry and predictor
failure must not introduce an additional admission rule or require a new service.

### Evaluation and acceptance

#### Feature and shadow phase

- Reproduce same-row chronological prediction comparisons; report eligibility,
  counts, MAE, MAPE, error distributions, pinball loss and coverage on an
  independent holdout by request length, load and D state. Evaluate applicable
  default p90 model/ensemble modes and calibration separately.
- Test fresh zero versus absent, stale or invalid fields, runtime fallback
  and native TTFT label availability accounting, and controlled masking on
  identical observed rows. Confirm snapshot identity and selected-pair/label
  consistency, including cancelled requests, model reload and rollback.
- Test default-off and shadow-only routing equivalence, old and new service
  and artifact combinations, mixed endpoint roles and unchanged TPOT and
  non-P/D preprocessing. Measure shadow overhead and resource use.

#### Selection phase

- Test legal-pair filtering, no-prefill and unsupported paths, affinity,
  pair identity, ties, priority/admission semantics, no-SLO requests,
  no-candidate outcomes, failed prediction, fallback and budget exhaustion.
- Compare D-first, bounded search, the small-pool exhaustive reference and
  existing routing under matched workloads and checkpoints, with repeated
  runs where feasible. Report all offered terminal outcomes (including
  timeouts/rejections), per-load SLO attainment and goodput, completed
  latency distributions, and prediction accuracy/coverage with sample counts.
  Separate same-row feature evidence from online policy effects.
- Agree on acceptance budgets with maintainers before policy enablement.
  Measure prediction rows, actual RPCs, producer and complete routing
  latency percentiles, resource use, fallback rate, and quality relative
  to the exhaustive reference across scales and concurrent load.
- Validate on independent serving backends, including GPU/NIXL, before
  considering promotion beyond an experimental configuration. The feature
  phase does not require enabling or completing the selection phase.

## Alternatives

- Continue conditioning TTFT on the P endpoint only. This preserves the
  current predictor but omits a measurable source of delay in the tested
  P/D deployment.
- Use pair-conditioned prediction only in shadow mode. This is the first
  phase and a supported endpoint for deployments that do not enable joint
  selection; it leaves the possible routing benefit untested in those
  deployments.
- Always search all P x D pairs. This avoids an explicit candidate budget
  but incurs quadratic prediction rows and potentially excessive routing
  latency. Bounded search and D-first provide alternatives.
- Split TTFT into P computation, transfer and D first-response models.
  This requires independently measured stage labels and accounting for
  overlapping stages. It is not necessary to test the D-state features on
  the existing native TTFT label.
- Add a pair-dependent transfer feature or change asynchronous engine
  scheduling. These address different factors or backend-specific behavior
  rather than the predictive dependence on D state evaluated here.

## Release Notes

Proposal only; no user-facing change. The implementation phases would
document the experimental options, feature/model compatibility, evaluation
scope, candidate budgets and fallback behavior. Existing defaults remain
unchanged.
