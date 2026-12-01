# Decoder-aware TTFT prediction for disaggregated serving

Tracking issue: [llm-d-router #4790](https://github.com/llm-d/llm-d-router/issues/4790).

## Summary

In prefill/decode (P/D) disaggregated serving, the Time To First Token
(TTFT) observed by the router can depend on the destination decode endpoint
as well as the prefill endpoint. This proposal adds optional decode-state
features to TTFT training and prediction. The first implementation would
evaluate the features for selected pairs without changing routing decisions.
It would preserve the default prediction and scheduling contracts for
existing deployments.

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

### Experimental evidence

The experiments used Qwen3-32B BF16, TP2, a two-node 4P4D configuration (16
Ascend 910B2 accelerators), vLLM-Ascend v0.32.0rc1 and Mooncake. In a direct
P/D sidecar probe bypassing EPP, median client TTFT for a 512-token input
and four-token output increased from 381 ms (idle decode) to 1,162 ms
(one background decode request). Five repeats were run for each condition.
The measured KV transfer was about 16 ms. The scheduler and worker path on
the decode endpoint accounted for much of the observed extra time. These
probe results describe this backend and are not a claim about every engine
or transfer connector.

A separate offline experiment trained mean-objective XGBoost 3.2.0 models
(200 trees, max depth 6, seed 42) on the same chronological training rows
and evaluated them on identical native TTFT labels, with and without three
dispatch-time D features: waiting requests, in-flight requests, and KV
cache utilization. Neither fit uses its held-out test labels.

| Train -> test | Labels (train/test) | P-only MAPE | P+D MAPE | P-only / P+D MAE |
| --- | ---: | ---: | ---: | ---: |
| RR round 1 -> RR round 2 | 7,961 / 7,863 | 132.95% | 48.89% | 4,289 / 2,408 ms |
| Both warmups -> formal | 15,824 / 6,120 | 80.55% | 13.28% | 1,566 / 431 ms |

The two round-robin warmups use the same source trace window and distinct
executions. Formal traffic uses a different source window, with offered
rates of 1.2, 1.8 and 2.6 requests/s. The formal comparison is conditional
on the 6,120 admitted and completed requests with valid native labels;
344 client-disconnect labels out of 6,464 completed requests were excluded.
The fraction of formal requests within 20% relative error increases from
6.31% to 82.27%.

The same held-out feature comparison with the p90 quantile objective
reduces formal pinball loss from 526.59 to 212.63 ms, but empirical coverage
changes from 98.07% to 75.21% (nominal 90%). In the RR split, pinball loss
reduces from 1,605.20 to 763.80 ms and coverage from 88.58% to 86.57%.
The point-estimate and quantile results support evaluating these features.
They do not establish p90 calibration or generalization to other backends.

### Goals

- Collect dispatch-time decode state for the actual P/D pair and use it
  consistently for TTFT training and evaluation.
- Quantify incremental predictive utility on real, held-out observations
  using point-error and quantile-calibration metrics.
- Preserve existing HTTP compatibility, TPOT features, and non-P/D
  behavior when the experiment is disabled.
- Coordinate the feature contract with
  [Router RFC #4218](https://github.com/llm-d/llm-d-router/issues/4218).

### Non-Goals

- Change the default independent P/D scheduler or SLO admission policy.
- Choose between whole-request and split execution in heterogeneous pools;
  see [Router #4735](https://github.com/llm-d/llm-d-router/issues/4735)
  and [#4736](https://github.com/llm-d/llm-d-router/pull/4736).
- Change model objectives or engine scheduling defaults.
- Add network topology or KV-transfer estimates.
- Claim support for untested serving configurations or require an additional
  always-on service.

## Proposal

Add a default-off experimental option for dedicated streaming P and D
endpoints. The predictor can condition TTFT on the P/D pair, rather than
solely on the P endpoint, when the D snapshot is available. Capture and
evaluate the selected pair in shadow mode first. The feature option does
not change routing decisions. A separate proposal or implementation review
can consider use of pair-conditioned predictions for candidate selection
once the contract, accuracy, calibration and overhead are validated.

## Design Details

### Feature contract and capture

The proposed optional group describes the destination D endpoint:

| Signal | Definition |
| --- | --- |
| Waiting requests | Latest decode waiting-request metric at capture |
| In-flight requests | Router's dispatched request count for that endpoint |
| KV-cache utilization | Latest decode KV-cache fraction at capture |

The in-flight count is a router observation, not necessarily the active
execution batch. Naming, ownership and encoding of the group will be
reviewed with the shared feature schema maintainers. A missing signal is
distinct from an observed zero. Require finite, nonnegative values and a
valid KV-cache fraction. Do not fabricate joint inputs from missing or
partial metrics.

Capture request and endpoint features at a defined predispatch point.
Retain the snapshot and endpoint identities through scheduling and
response processing. For requests with an actual split path, use the
same snapshot for the selected-pair shadow prediction and the native
streaming TTFT training label; do not reread D load when a label arrives.
Requests that bypass prefill, use unsupported roles, or lack valid
snapshots continue on the ordinary prediction path. No D-state feature
is added to TPOT.

### Compatibility and rollout

Introduce the feature behind an explicitly named experimental flag, off
by default. Router and Predictor agree on support for the extended schema
before it is used. Older clients, predictors and model artifacts must
continue to operate when the flag is off. Use a separate compatible
feature schema/model generation for the experimental TTFT estimator;
do not interpret an older model or missing D-state fields as a valid
joint model. Ensure that training, holdout, inference and model reload
use identical feature preprocessing and ordered columns.

If the experimental prediction is unavailable or incompatible, omit its
shadow comparison and preserve the existing routing behavior. Keep the
standard prediction and admission paths intact. Agree on the existing
artifact and feature-version mechanisms with maintainers rather than
adding a second independent protocol.

### Evaluation and acceptance

- Reproduce a same-row chronological prediction comparison; report MAE,
  MAPE and prediction-versus-actual distributions, along with sample
  eligibility and counts.
- Evaluate upstream's default p90 objective and applicable model/ensemble
  modes using pinball loss and coverage, including breakdowns by request
  length and D state. Validate calibration on independent data.
- Verify no changes to non-P/D or TPOT feature preprocessing. Test the
  default-off behavior and ensure feature-on does not change routing in
  this phase.
- Test missing/zero/invalid fields, old and new service combinations,
  historical samples, model reload and rollback, cancelled requests,
  mixed endpoint roles and snapshot consistency.
- Measure shadow prediction overhead and resource use. Independent
  evaluations on other backends, including GPU/NIXL, are encouraged
  before any promotion to a general scheduling option.

The current evidence demonstrates a feature effect within one hardware
and software configuration. The validation plan does not assume these
improvements transfer unchanged to other deployments.

### Follow-up scope

Pair-conditioned routing would require evaluating only eligible endpoints
under the existing profile and filters, handling requests that do not
require a prefill, limiting prediction overhead, and defining predictor
failure behavior. The policy, candidate budget and admission semantics
are independent from the feature contract and would be reviewed separately.
This avoids imposing a new P x D search on existing deployments.

## Alternatives

- Continue conditioning TTFT on the P endpoint only. This preserves the
  current predictor but omits a measurable source of delay in the tested
  P/D deployment.
- Split TTFT into P computation, transfer and D first-response models.
  This requires independently measured stage labels and accounting for
  overlapping stages. It is not necessary to test the three D-state
  features on the existing native TTFT label.
- Add a pair-dependent transfer feature. This addresses network variability
  rather than the D scheduling contribution observed by the controlled
  probes.
- Change the engine's asynchronous scheduling setting. Such a change is
  backend-specific and does not address the predictive dependence on D state.

## Release Notes

Proposal only; no user-facing change. A subsequent implementation would
document the experimental option and its compatibility requirements.
