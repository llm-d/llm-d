# Coordinator Disaggregation (Encode / Prefill / Decode)

## Overview

This guide deploys the **Coordinator**, a standalone, stateless service in front of the
Encode / Prefill / Decode (EPD) disaggregation topology. It replaces the per-decode-pod
[Routing Sidecar](https://github.com/llm-d/llm-d-router/tree/main/pkg/sidecar) which dispatches a fixed
prefill→decode sequence.
In both designs, pod selection still runs through the EPP over the
[Endpoint Picker protocol](https://github.com/kubernetes-sigs/gateway-api-inference-extension/tree/main/docs/proposals/004-endpoint-picker-protocol)
(`ext_proc`), but orchestration shifts from a single upfront EPP cycle, which picks every
pod before decode is even contacted, to one EPP call per phase, made right before that
phase runs.

Each request runs through a configurable pipeline of steps:

```text
replace-media-urls → render → conditional-decode → encode → prefill → decode
```

| Step | What it does | EPP call |
| --- | --- | --- |
| `replace-media-urls` | Fetches the request's media URLs concurrently, optionally through a caching proxy ([step 4](#4-optional-deploy-the-multimedia-downloader-caching-proxy)) | None |
| `render` | Tokenizes and normalizes the prompt once, through the [render Service](render/service.yaml) | None |
| `conditional-decode` | Asks decode to serve the request directly (`Prefer: if-available`); the pipeline stops here on a hit and continues on `412` | `decode` profile |
| `encode` | One call per multimodal entry, issued in parallel | `encode` profile, per entry |
| `prefill` | Remote prefill; hands the KV-transfer parameters on to decode | `prefill` profile |
| `decode` | Proxies to the client's original path and streams the response back | `decode` profile |

Each phase call goes back out through the proxy that fronts the EPP and carries an `x-llm-d-epp-profile` header, which
selects the EPP scheduling profile for that phase.

**Conditional decode.** `conditional-decode` tries decode first, before running encode
or prefill at all. It sends the request to the decode profile with an
[RFC 7240](https://www.rfc-editor.org/rfc/rfc7240) `Prefer: if-available` header: serve
this now if you can, or tell me you can't. If the chosen decode pod already holds the
prompt's KV cache, or the prompt is short enough that remote prefill would cost more than
it saves, the pod serves the request and the rest of the pipeline never runs. Otherwise
the EPP answers `412 Precondition Failed`, and the Coordinator treats that as a signal
rather than an error and runs the full `encode → prefill → decode` cascade. The EPP only
answers the probe when a gate plugin is configured to claim the header. Without one it
default-denies with `412`, so every request takes the full cascade. This guide's router
configures the gate (`prefix-based-pd-decider`) and the decode-side prefix index it reads
from. See [Deploy the llm-d Router](#1-deploy-the-llm-d-router).

The Coordinator replaces the per-decode-pod
[Routing Sidecar](https://github.com/llm-d/llm-d-router/tree/main/pkg/sidecar). It changes three things
about how requests are orchestrated:

* **Composable pipeline.** The pipeline is a plain list of named steps in the
  Coordinator's `ConfigMap` ([`coordinator/base/configmap.yaml`](coordinator/base/configmap.yaml)).
  You add, remove, or reorder steps by editing that list, without code changes or a new
  image. The [PD-only note](#installation-instructions) below is a worked example:
  dropping `replace-media-urls`, `render`, and `encode` turns this into a text-only P/D
  deployment. The sidecar only dispatches a fixed cascade, so each new orchestration
  concern there needs a new header contract between the EPP and the sidecar.
* **Deferred, per-phase selection.** The sidecar's EPP picks the encode, prefill, *and*
  decode pods in one scheduling cycle, before the request has reached encode or prefill.
  The Coordinator calls the EPP for a phase only when that phase is about to run, so the
  decode pod is picked after encode and prefill have finished, on the pool's state at
  that moment. This pays off only in specific regimes. See
  [When to use the Coordinator](#when-to-use-the-coordinator).
* **No sidecar.** Nothing extra runs on the decode pod, so there is no sidecar image to
  build, version, and upgrade in lockstep with vLLM. The Coordinator keeps all
  per-request state on the request itself, so it runs as a plain Deployment behind a
  Service: any replica serves any request, with no leader election or sticky routing.

See the [Coordinator architecture doc](https://github.com/llm-d/llm-d-router/blob/main/docs/coordinator_architecture.md)
for the full request-flow sequence diagram, the step-authoring guide, and the design
rationale.

The three roles run as one [`DisaggregatedSet`](https://lws.sigs.k8s.io/docs/concepts/disaggregatedset/)
(`pd-disagg-coord`) with an `encode`, a `prefill` and a `decode` role in a single slice,
the same orchestration the [P/D Disaggregation](../pd-disaggregation/README.md) guide
uses. The set rolls all three roles out as one version and can replicate the whole
pipeline into independent copies (`slices`). It requires the LeaderWorkerSet controller
(see [Prerequisites](#prerequisites)) and is covered in
[Operating the DisaggregatedSet](#operating-the-disaggregatedset).

In [Installation Instructions](#installation-instructions) you make two independent
choices: which **EPP topology** to run, and whether to run the full **EPD** pipeline or
drop the `encode` role for a **PD-only** deployment (see the PD-only note there). Either
EPP topology works with either pipeline scope:

* **Either 1 Endpoint Picker (EPP)** covering all three roles, with **1 InferencePool**
  spanning them. The EPP runs one scheduling profile per call (`encode`, `prefill`, or
  `decode`), selected by the Coordinator's `x-llm-d-epp-profile` header through the
  [header-profile-handler](https://github.com/llm-d/llm-d-router/blob/main/pkg/epp/framework/plugins/scheduling/profilehandler/headerprofile/README.md)
  plugin. Each profile filters the shared pool down to its own role.
* **Or 3 EPPs**, one per role, each with its own **InferencePool** scoped to that role's
  pods through `modelServers.matchLabels`. Each EPP runs a single `default` profile,
  picked by the chart's `single-profile-handler`, so it needs no profile-selection plugin
  or custom image. Each role still configures its own scorers, which pick an endpoint
  within the role. The Gateway's `HTTPRoute`, not the EPP, sends each
  `x-llm-d-epp-profile` value to the right role's InferencePool.

### When to use the Coordinator

Calling the EPP once per phase cuts both ways. The extra Gateway/EPP round trip is a
cost paid on every request, and the later decode pick it enables is a benefit only in
some regimes. The [Benchmark](#benchmark) section measures each in isolation against
the [P/D Disaggregation](../pd-disaggregation/README.md) sidecar; this is what the
results come down to.

**The overhead is a few milliseconds of TTFT, and nothing else.** Across every run
the extra per-phase hop shows up only in time to first token, as a single-digit
millisecond gap, and never in time per output token or end-to-end request latency.
Under concurrent load it disappears entirely:

| Setting                                                                              | TTFT (Coordinator vs. sidecar)                | E2E latency / ITL        |
| ------------------------------------------------------------------------------------ | --------------------------------------------- | ------------------------ |
| Single request, text (`gpt-oss-120b`, 1–1,000 input or 100–2,500 output tokens)      | median 1.6–4.9% higher                        | within ±1.5% / ±0.7%     |
| Concurrent spikes, text (`DeepSeek-V2`, 50–500 concurrent)                           | 10–12% *lower* at ≤100 concurrent, tied above | tied, no consistent edge |
| Prefill-bound multimodal (`Qwen3-VL-235B`, 1P/3D)                                    | 4–8% higher                                   | tied                     |
| Decode-contended multimodal, closed loop (`Qwen3-VL-235B`, 2P/2D, 50–300 concurrent) | p99 within 1–4%                               | within ~2%               |

**The benefit is real but conditional.** When heavy-tailed multimodal requests arrive in
bursts against KV-saturated decode pods, the Coordinator delivers 4–10% higher throughput
and 5–10% lower mean E2E latency at every burst size. At the heaviest burst it also cuts
p99 TTFT by 15% and mean TPOT by 12%. Its later decode pick keeps the decode pods
balanced, where the sidecar's up-front placement lets them drift apart. Under uniform or
steady load, or when prefill is the bottleneck, the two architectures tie.

All of these runs disable `conditional-decode` so that both arms prefill every request.
They measure the Coordinator's worst case, not its shipped configuration. See
[What the numbers don't cover](#what-the-numbers-dont-cover).

**Use the Coordinator when:**

* **You need the pipeline.** Encode / Prefill / Decode topologies, multimodal inputs
  with a separate encode stage, or any deployment where you want to add, drop, or
  reorder phases from a `ConfigMap`. The sidecar dispatches a fixed prefill → decode
  sequence only. This is the primary reason to pick it, and it is independent of the
  numbers above.
* **Decode is the contended stage, per-request load is heterogeneous, and arrivals
  are bursty.** Deferred decoding needs all three to pay off (see
  [When to expect an advantage from deferred decoding](#deferred-decoding-under-heavy-multimodal-load-qwen3-vl-235b-h200)).
  Expect single- to low-double-digit gains in throughput and tail latency, which more
  than cover the few milliseconds of TTFT the extra hop costs.
* **Your EPP scores decode on scraped vLLM metrics** (`queue-scorer`,
  `kv-cache-utilization-scorer`). Those signals lag and omit requests still in
  prefill, so the sidecar's early pick is working from staler data than in these
  benchmarks, and the Coordinator's gap will be larger than measured here.

**Stay with the routing sidecar when:**

* **It is text-only P/D and prefill is the bottleneck, or load is uniform and
  steady.** The decode choice doesn't matter in that regime, so deferred decoding has
  nothing to improve, and the Coordinator is a small net cost (a few percent of TTFT).
* **Single-request TTFT is budgeted to the millisecond.** The overhead is small but
  consistent, and that is the only place it shows up.

## Default Configuration

| Parameter          | Value                                                                             |
| ------------------ | --------------------------------------------------------------------------------- |
| Model              | [Qwen/Qwen3-VL-32B-Instruct](https://huggingface.co/Qwen/Qwen3-VL-32B-Instruct)   |
| Roles              | encode, prefill, decode (one `DisaggregatedSet`, `slices: 1`)                     |
| Replicas per role  | encode: 2, prefill: 4, decode: 4, per slice (encode: 0 in the PD-only deployment) |
| Tensor Parallelism | 2                                                                                 |
| GPUs per replica   | 2                                                                                 |
| Total GPUs         | 20                                                                                |

### Supported Hardware Backends

| Backend           | Directory               | Notes                                                                   |
| ----------------- | ----------------------- | ----------------------------------------------------------------------- |
| NVIDIA GPU (vLLM) | `modelserver/gpu/vllm/` | Default configuration (`base`, `coreweave`, `gke`, and `ocp` providers) |

> [!NOTE]
> Encoder-cache transfer between instances (the P2P NIXL mode of `--ec-transfer-config`,
> [vllm-project/vllm#47941](https://github.com/vllm-project/vllm/pull/47941)) and the
> `--enable-scale-out` flag
> ([vllm-project/vllm#55176](https://github.com/vllm-project/vllm/pull/55176)) require
> vLLM `v0.30.0` or later, so the model server manifests use the upstream vLLM `v0.30.0`
> image (`docker.io/vllm/vllm-openai:v0.30.0`), the same one the E/PD and E/P/D profiles
> of the [Encode Disaggregation guide](../multimodal-serving/e-disaggregation/README.md)
> use. The encode and prefill model servers set `VLLM_USE_V2_MODEL_RUNNER=1`,
> which the
> [CPU EC connector](https://docs.vllm.ai/en/v0.30.0/features/ec_cpu_connector/)
> requires, and use its P2P NIXL mode (`ec_enable_nixl`, `ec_cpu_bytes`).
>
> vLLM `v0.29.0` and earlier releases accept `"ec_enable_nixl": true` but do not read it:
> the pods start and requests succeed, but no encoder output is transferred and the
> prefill model server encodes the media again. No error is reported. To confirm that the
> transfer occurs, follow
> [Confirm the EC Transfer](../multimodal-serving/e-disaggregation/README.md#3-confirm-the-ec-transfer-vllm-profiles)
> with `EC_CONSUMER_ROLE=prefill`.

## Prerequisites

* Have the [proper client tools installed on your local system](../../helpers/client-setup/README.md) to use this guide.
* Checkout llm-d repo:

  ```bash
  export branch="main" # branch, tag, or commit hash
  git clone https://github.com/llm-d/llm-d.git && cd llm-d && git checkout ${branch}
  ```

* Set the following environment variables:

  ```bash
  export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))
  source ${REPO_ROOT}/guides/env.sh
  export GUIDE_NAME="coord-disaggregation"
  export NAMESPACE="llm-d-coord-disaggregation"
  export MODEL_NAME="Qwen/Qwen3-VL-32B-Instruct"
  ```

* Install the Gateway API Inference Extension CRDs:

  ```bash
  # GAIE_URL is automatically calculated from GAIE_VERSION at ${REPO_ROOT}/guides/env.sh
  kubectl apply -f https://github.com/kubernetes-sigs/gateway-api-inference-extension/${GAIE_URL}/v1-manifests.yaml
  ```

* Install the [LeaderWorkerSet controller](https://lws.sigs.k8s.io/docs/installation/)
  `v0.11.1` or newer with the `DisaggregatedSet` API enabled, which the model servers in
  step 2 run as. Skip if your cluster already runs it with `enableDisaggregatedSet=true`:
<!-- llm-d-cicd:skip start -->
  ```bash
  # helm upgrade never updates CRDs, so apply the chart's CRDs first (see LWS
  # "Upgrade by Helm"); this upgrades them on clusters that run an older LWS.
  helm pull oci://registry.k8s.io/lws/charts/lws --version=${LWS_VERSION} --untar
  kubectl apply --server-side --force-conflicts -f lws/crds
  helm upgrade --install lws oci://registry.k8s.io/lws/charts/lws \
    --version=${LWS_VERSION} \
    --namespace lws-system --create-namespace \
    --set enableDisaggregatedSet=true \
    --wait --timeout 300s
  ```
<!-- llm-d-cicd:skip end -->

* Create a target namespace for the installation:

  ```bash
  kubectl create namespace ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -
  ```

* [Create the `llm-d-hf-token` secret in your target namespace with the key `HF_TOKEN` matching a valid HuggingFace token](../../helpers/hf-token.md) to pull models.
<!-- llm-d-cicd:skip start -->
  ```bash
  export HF_TOKEN=<your HuggingFace token>
  kubectl create secret generic llm-d-hf-token \
    --from-literal="HF_TOKEN=${HF_TOKEN}" \
    --namespace "${NAMESPACE}" \
    --dry-run=client -o yaml | kubectl apply -f -
  ```
<!-- llm-d-cicd:skip end -->

* For the `ocp` model-server overlay, provide eight Multus SR-IOV
  `NetworkAttachmentDefinition`s named `compute-p1v0` through `compute-p8v0` in
  `default`, with matching `openshift.io/p1_sriov_nodepolicy` through
  `openshift.io/p8_sriov_nodepolicy` resources on the nodes and a device plugin
  exposing `rdma/roce_gdr`. In `${NAMESPACE}`, provide the
  `llm-d-benchmark-preprocesses` ConfigMap with
  `set_llmdbench_environment.py` from llm-d-benchmark. The pod's security context
  must permit `IPC_LOCK`, `SYS_RAWIO`, `NET_ADMIN`, and `NET_RAW`. These names and
  resources match the [P/D OpenShift overlay](../pd-disaggregation/modelserver/gpu/vllm/ocp/kustomization.yaml);
  adapt them if your cluster uses different names.

  The [llm-d-benchmark `v1.0.0` standup](https://github.com/llm-d/llm-d-benchmark/tree/v1.0.0)
  creates this ConfigMap when its model-namespace preparation step runs. If you
  deploy this guide without that step, create it from the same release's
  preprocess directory before applying the `ocp` overlay:

<!-- llm-d-cicd:skip start -->
  ```bash
  git clone --depth 1 --branch v1.0.0 \
    https://github.com/llm-d/llm-d-benchmark.git "${REPO_ROOT}/../llm-d-benchmark"
  kubectl create configmap llm-d-benchmark-preprocesses \
    --from-file="${REPO_ROOT}/../llm-d-benchmark/llmdbenchmark/standup/preprocess" \
    -n ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -
  kubectl get configmap llm-d-benchmark-preprocesses -n ${NAMESPACE} -o json |
    jq -e '.data | has("set_llmdbench_environment.py")'
  ```
<!-- llm-d-cicd:skip end -->

## Installation Instructions

> [!NOTE]
> The steps below deploy the full **EPD** topology. For a **PD-only** deployment (no
> `encode` role), this is where the modularity described in the [Overview](#overview)
> pays off:
>
> * Step 1: drop `encode` from the rollout screener's `revisionGating.requiredRoles`
>   (`[prefill, decode]`) in
>   [`router/coord-disaggregation.values.yaml`](router/coord-disaggregation.values.yaml), or in
>   the prefill and decode files for the 3-EPP topology (the encode release is not needed).
>   The screener only offers a revision that has a Ready pod of every required role, so
>   with `encode` listed and no encode pods it drops every endpoint and the EPP answers
>   `503` on each request. The `encode` scheduling profile itself needs no change: with no
>   `encode`-labeled pods behind it, it is simply never called, since the Coordinator's
>   pipeline (step 3) is what decides whether an `encode` phase call happens at all.
> * Step 2: set the `encode` role's `replicas` to 0 in
>   [`modelserver/gpu/vllm/base/patch-encode.yaml`](modelserver/gpu/vllm/base/patch-encode.yaml)
>   before applying the overlay, or afterwards on the live set:
>
>   ```bash
>   kubectl patch disaggregatedset pd-disagg-coord -n ${NAMESPACE} --type=json \
>       -p '[{"op":"replace","path":"/spec/roles/0/spec/replicas","value":0}]' # roles/0 is encode
>   ```
>
> * Step 3: after deploying the Coordinator (either overlay — this patch is
>   provider-independent), apply
>   [`coordinator/base/patch-pd-only.yaml`](coordinator/base/patch-pd-only.yaml) to drop
>   the `replace-media-urls`, `render`, and `encode` steps from `pipeline.steps` (keeping
>   only `conditional-decode`, `prefill`, and `decode`), then restart the coordinator
>   Deployment:
>
>   ```bash
>   kubectl patch configmap llm-d-coordinator-config -n ${NAMESPACE} --type=strategic \
>       --patch="$(envsubst < ${REPO_ROOT}/guides/${GUIDE_NAME}/coordinator/base/patch-pd-only.yaml)"
>   kubectl rollout restart deployment/llm-d-coordinator -n ${NAMESPACE}
>   ```
>
> * Step 4: skip entirely — the multimedia downloader is only used by the `replace-media-urls` pipeline step.

### 1. Deploy the llm-d Router

Pick **one** of the two topologies from the [Overview](#overview) — single EPP
(default below) or 3 separate EPPs (in the collapsed section further down). Don't do
both; they install into the same namespace and would conflict.

Both topologies default to routing the Coordinator's own ingress
(`coordinator/base/httproute.yaml`) and its outbound `gateway.address`
([`coordinator/base/configmap.yaml`](coordinator/base/configmap.yaml)) through a real
Kubernetes Gateway. Deploy one first if your cluster doesn't already have one:

> [!NOTE]
> The llm-d Router's Standalone Mode (no Kubernetes Gateway, just the router's own
> Envoy sidecar and Service) is **not supported by this guide** — only the Gateway
> Mode wiring is documented and maintained.
> Use Gateway Mode for both EPP topologies.

1. *Deploy a Kubernetes Gateway*. Follow [the gateway guides](../../docs/infrastructure/gateway) for step by step deployment for a Gateway named `llm-d-inference-gateway`. You only need to create one Gateway for your cluster.

#### Single EPP (default)

One llm-d Router release, EPP, and InferencePool cover all three roles.

[`router/coord-disaggregation.values.yaml`](router/coord-disaggregation.values.yaml)
configures that EPP. Beyond the role filters and the `header-profile-handler` that
selects a profile per phase, four plugins are what make the Coordinator's pipeline work
as documented; the file's comments explain each one:

| Plugin | Why the pipeline needs it |
| --- | --- |
| `prefix-based-pd-decider` | Claims the `Prefer: if-available` header of the `conditional-decode` step. Without a gate plugin the EPP default-denies with `412`, so the fast path never runs and every request pays the full cascade. |
| `approx-prefix-cache-producer` (`decode-prefix-producer`) + `prefix-cache-scorer` | A decode-scoped prefix index, and the scorer that lands the probe on the decode pod holding the prefix instead of merely the least-busy one. |
| `token-producer` | Real engine token IDs, rendered on the prefill pods. Without it the framework auto-creates a tokenizer-free `estimate` backend whose block hashes do not line up with the engine's, weakening every prefix signal. |
| `disaggregatedset-rollout-screener` | Pins all phases of a request to one `DisaggregatedSet` revision during a rollout. See [Rolling out a change](#rolling-out-a-change). |

1. *Deploy the llm-d Router*:

```bash
export PROVIDER_NAME=istio # other: gke, na, agentgateway
export ROUTER_RELEASES=${GUIDE_NAME} # Helm release name(s), for Cleanup
export ROUTER_HTTPROUTE_OVERLAY=router/httproute/base # router/httproute/gke for PROVIDER_NAME=gke; used below and for Cleanup
helm install ${GUIDE_NAME} \
    ${ROUTER_GATEWAY_CHART} \
    -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
    -f ${REPO_ROOT}/guides/recipes/router/features/httproute-flags.yaml \
    -f ${REPO_ROOT}/guides/${GUIDE_NAME}/router/${GUIDE_NAME}.values.yaml \
    --set router.proxy=null \
    --set provider.name=${PROVIDER_NAME} \
    -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
```

1. *Deploy the Router's HTTPRoute*. The chart's own auto-created HTTPRoute is disabled
   (`httpRoute.create: false` in [`router/coord-disaggregation.values.yaml`](router/coord-disaggregation.values.yaml))
   because it would be an unconditional catch-all on `/`, colliding with the
   Coordinator's own route on the same Gateway. Instead, the two hand-authored
   HTTPRoutes on this Gateway (`coordinator/base/httproute.yaml` and
   [`router/httproute/base/httproute.yaml`](router/httproute/base/httproute.yaml))
   split traffic three ways:
   * `/v1/completions`, `/v1/chat/completions`, `/v1/responses`, `/v1/messages`,
     `/inference/v1/generate` **without** `x-llm-d-epp-profile` → the Coordinator
     (client-facing inference calls). These are the five inference paths the
     Coordinator itself serves, so `/v1/responses` and `/v1/messages` run the same
     pipeline instead of passing straight through to a decode pod.
   * The same five paths **with** `x-llm-d-epp-profile` → this router's EPP (the
     Coordinator's own internal per-phase calls reuse those same paths — the `decode`
     step proxies to the client's original path — so both HTTPRoutes match
     them at the same exact-path specificity; the header match then breaks the tie in
     the router's favor — see the comments in both files for why path specificity
     must match for this to work).
   * Everything else without `x-llm-d-epp-profile` (e.g. `/v1/models`, `/health`) → this
     router's EPP too, which already falls back to its `decode` scheduling profile
     when the header is absent.

> [!WARNING]
> `x-llm-d-epp-profile` is a plain client-controllable HTTP header, not a trust boundary. A
> client that forges it on its own request bypasses the Coordinator's pipeline
> entirely, matching the router's HTTPRoute directly instead. There is no portable
> Gateway API mechanism to strip or verify it before routing decisions are made —
> route filters like `RequestHeaderModifier` only apply *after* a rule has already
> matched, so they can't close this. Acceptable for this guide's experimental,
> small-scale scope; don't expose this Gateway to untrusted clients without adding
> network-level isolation (mTLS peer identity, `NetworkPolicy`) or a provider-specific
> ingress-level header strip (e.g. an Istio `EnvoyFilter`) first.

```bash
kustomize build ${REPO_ROOT}/guides/${GUIDE_NAME}/${ROUTER_HTTPROUTE_OVERLAY}/ | envsubst | kubectl apply -n ${NAMESPACE} -f -
```

> [!NOTE]
> The two overlays differ the same way as the Coordinator's (step 3):
>
> * `base` — the plain HTTPRoute, with a 300s `timeouts.request`.
> * `gke` — drops the HTTPRoute's `timeouts` field (GKE Gateway does not implement
>   it) and instead adds a
>   [`GCPBackendPolicy`](router/httproute/gke/gcpbackendpolicy.yaml) on the shared
>   InferencePool carrying the same 300s timeout, which is where GKE takes it from.

<details>
<summary><b>3 separate EPPs (one per role)</b></summary>

Three independent llm-d Router releases — one per role — each with its own EPP and
InferencePool scoped to that role's pods. No profile-selection plugin needed: each
EPP only ever sees one role, so the chart's default `single-profile-handler` picks its
one configured profile automatically (see the [Overview](#overview)).

`router/coord-disaggregation-prefill.values.yaml` and
`router/coord-disaggregation-decode.values.yaml` configure the same scorers as the
`prefill`/`decode` profiles in
[`guides/pd-disaggregation/router/pd-disaggregation.values.yaml`](../pd-disaggregation/router/pd-disaggregation.values.yaml):
`prefix-cache-affinity-filter` + `token-load-scorer` for prefill (stay on cache-warm
pods, then pick by queued token load), `active-request-scorer` for decode (pick the
least-busy endpoint) — minus the `prefill-filter`/`decode-filter`/`disagg-*` plugins
that guide needs to split one shared pool, which this guide's `modelServers.matchLabels`
already does per-release. `router/coord-disaggregation-encode.values.yaml` has no
`prefill`/`decode` profile to borrow from in pd-disaggregation, so it reuses
`active-request-scorer` too (pick the least-busy encode pod) — encode has no
prefix-cache affinity to speak of, just queue/load balancing.

All three carry the rollout screener, for the same reason as the single-EPP table
above. Two carry more: the **decode** EPP is the one the `conditional-decode` step
probes, so it needs `prefix-based-pd-decider` plus the decode-scoped prefix producer
and scorer, and it renders through the guide's render Service (`vllm.url`) rather than
endpoint discovery, because its own pool holds only decode pods. The **prefill** EPP
needs a `token-producer` so its `prefix-cache-affinity-filter` hashes real engine
tokens. All three set `allow-experimental-plugins` and take the `main` EPP image,
since the screener and the decider are Alpha.

1. *Deploy the llm-d Routers*:

<!-- llm-d-cicd:skip start -->
```bash
export PROVIDER_NAME=istio # other: gke, na, agentgateway
export ROUTER_RELEASES="${GUIDE_NAME}-encode ${GUIDE_NAME}-prefill ${GUIDE_NAME}-decode" # for Cleanup
export ROUTER_HTTPROUTE_OVERLAY=router/httproute-3-epp/base # router/httproute-3-epp/gke for PROVIDER_NAME=gke; used below and for Cleanup
for ROLE in encode prefill decode; do
  helm install ${GUIDE_NAME}-${ROLE} \
      ${ROUTER_GATEWAY_CHART} \
      -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
      -f ${REPO_ROOT}/guides/recipes/router/features/httproute-flags.yaml \
      -f ${REPO_ROOT}/guides/${GUIDE_NAME}/router/${GUIDE_NAME}-${ROLE}.values.yaml \
      --set router.proxy=null \
      --set provider.name=${PROVIDER_NAME} \
      -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
done
```
<!-- llm-d-cicd:skip end -->

1. *Deploy the shared HTTPRoute*. Same reasoning as the single-EPP variant's
   `httpRoute.create: false` (each release disables its own auto-created HTTPRoute for
   the same specificity-tie reason — see the comment in
   [`router/httproute-3-epp/base/httproute.yaml`](router/httproute-3-epp/base/httproute.yaml)),
   but instead of one shared backend, that HTTPRoute routes each `x-llm-d-epp-profile` value
   to its own role's InferencePool (`${GUIDE_NAME}-encode`, `${GUIDE_NAME}-prefill`,
   `${GUIDE_NAME}-decode` — the InferencePool name matches the Helm release name). The
   same [!WARNING] about `x-llm-d-epp-profile` not being a trust boundary applies here too.

<!-- llm-d-cicd:skip start -->
```bash
kustomize build ${REPO_ROOT}/guides/${GUIDE_NAME}/${ROUTER_HTTPROUTE_OVERLAY}/ | envsubst | kubectl apply -n ${NAMESPACE} -f -
```
<!-- llm-d-cicd:skip end -->

> [!NOTE]
> Same `base`/`gke` overlay split as the single-EPP variant's HTTPRoute, except the
> `gke` overlay adds one
> [`GCPBackendPolicy`](router/httproute-3-epp/gke/gcpbackendpolicy.yaml) per role
> InferencePool (three in total) rather than a single shared one.

</details>

### 2. Deploy the Model Servers

Apply the Kustomize overlay for your infrastructure provider. One overlay deploys all
three roles of a single `DisaggregatedSet` named `pd-disagg-coord` (encode: 2 replicas,
prefill: 4 replicas, decode: 4 replicas, per slice), each role's pods labeled with its
`llm-d.ai/role`. See [Operating the DisaggregatedSet](#operating-the-disaggregatedset)
for scaling and rollouts:

```bash
export INFRA_PROVIDER=base # base | coreweave | gke | ocp
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/gpu/vllm/${INFRA_PROVIDER}/
```

The `ocp` overlay keeps the base model download behavior. Its `preprocess` init
container discovers the RDMA adapters behind each pod's Multus interfaces and
writes `UCX_NET_DEVICES` to a shared environment file. Each model server sources
that file before starting vLLM with its base role arguments.

Then deploy the render Service. The Coordinator's `render` step (step 3) sends its
requests to this Service. The Service owns no pods: it fronts the prefill model
servers, which serve vLLM's `/v1/*/render` endpoints, so render capacity grows with
the prefill replicas. See [`render/service.yaml`](render/service.yaml) for why it
selects the prefill pods.

```bash
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/render/
```

> [!NOTE]
> Each model server pod pulls
> its own copy of the model from the HuggingFace Hub independently — there's no shared
> model cache between them, matching the default convention used by other guides in
> this repo (e.g. [P/D Disaggregation](../pd-disaggregation/README.md)). Expect the
> first cold start to take a while on every pod, not just one; if that's a problem in
> your cluster (slow/metered egress, many replicas), add an RWX-backed
> `PersistentVolumeClaim` mounted at a shared `HF_HOME` path across these manifests
> instead.

### 3. Deploy the Coordinator

Drives the `replace-media-urls → render → conditional-decode → encode → prefill →
decode` pipeline.

First point the Coordinator at the Gateway. Every per-phase call it makes goes back
out through that same Gateway, so `${GATEWAY_ADDRESS}` — referenced by
[`coordinator/base/configmap.yaml`](coordinator/base/configmap.yaml) — has to be an
address reachable from *inside* the cluster, and how you get one differs per
provider. This is set here rather than in step 1 because on GKE the address doesn't
exist until the Gateway has been reconciled (wait for `PROGRAMMED=True`, see
[the GKE gateway guide](../../docs/infrastructure/gateway/gke.md#step-3-verify-the-gateway)):

```bash
case "${PROVIDER_NAME}" in
  # GKE's Gateway is a Google Cloud load balancer -- there is no in-cluster
  # Service to target, so use the address the controller published on the
  # Gateway's status (reachable from in-cluster for both GKE gateway classes).
  gke)
    export COORDINATOR_OVERLAY=gke
    export GATEWAY_ADDRESS="http://$(kubectl get gateway llm-d-inference-gateway -n ${NAMESPACE} -o jsonpath='{.status.addresses[0].value}'):80"
    ;;
  # agentgateway's generated Service takes the Gateway's own name, with no
  # -<provider> suffix (unlike istio/na) -- https://agentgateway.dev/docs/kubernetes/latest/setup/gateway/
  agentgateway)
    export COORDINATOR_OVERLAY=base
    export GATEWAY_ADDRESS="http://llm-d-inference-gateway.${NAMESPACE}.svc:80"
    ;;
  *)
    export COORDINATOR_OVERLAY=base
    export GATEWAY_ADDRESS="http://llm-d-inference-gateway-${PROVIDER_NAME}.${NAMESPACE}.svc:80"
    ;;
esac
echo "GATEWAY_ADDRESS=${GATEWAY_ADDRESS}" # must be non-empty
```

Then build the overlay for your Gateway provider with `kustomize` and pipe it
through `envsubst` before applying:

```bash
kustomize build ${REPO_ROOT}/guides/${GUIDE_NAME}/coordinator/${COORDINATOR_OVERLAY}/ | envsubst | kubectl apply -n ${NAMESPACE} -f -
```

> [!NOTE]
> The two overlays differ only in what the Gateway provider needs on the
> Coordinator's own Service and HTTPRoute:
>
> * `base` — the plain manifests, with a 300s `timeouts.request` on
>   [`coordinator/base/httproute.yaml`](coordinator/base/httproute.yaml).
> * `gke` — adds a [`HealthCheckPolicy`](coordinator/gke/healthcheckpolicy.yaml)
>   (GKE Gateway does not derive health checks from the pod's readiness/liveness
>   probes; without it the load balancer probes `/`, gets a 404, marks the
>   Coordinator unhealthy, and every request returns 503) and a
>   [`GCPBackendPolicy`](coordinator/gke/gcpbackendpolicy.yaml) carrying the 300s
>   timeout, which GKE takes there instead of from the HTTPRoute's unsupported
>   `timeouts` field (dropped by the overlay).

### 4. (Optional) Deploy the multimedia downloader (caching proxy)

The Coordinator's `replace-media-urls` step can route outbound media fetches through
an in-cluster forward proxy (e.g. Squid) that caches origin images/video, eliminating
redundant fetches across requests. Caching HTTPS origins requires the proxy to
terminate TLS and re-sign responses with its own CA (SSL-Bump), which means the
Coordinator needs to trust that CA.

Deploy a caching proxy for your cluster (e.g. an SSL-Bump-configured Squid; the
[multimedia downloader helper](../../helpers/multimedia-downloader/README.md) is one option
that also creates the CA secrets), then trust its CA in the Coordinator with
[`multimedia-downloader/patch-coordinator-ca.yaml`](multimedia-downloader/patch-coordinator-ca.yaml).
This requires the Coordinator from step 3 to already be deployed:

<!-- llm-d-cicd:skip start -->
```bash
kubectl patch deployment llm-d-coordinator -n ${NAMESPACE} \
    --type=strategic --patch-file ${REPO_ROOT}/guides/${GUIDE_NAME}/multimedia-downloader/patch-coordinator-ca.yaml
kubectl rollout restart deployment/llm-d-coordinator -n ${NAMESPACE}
```
<!-- llm-d-cicd:skip end -->

Without this step, `replace-media-urls` still works — it just fetches media directly
instead of through a cache.

### 5. (Optional) Enable monitoring

* Install the [Monitoring stack](../../docs/operations/observability/setup.md).
* To enable Prometheus monitoring on the llm-d router, add `-f ${REPO_ROOT}/guides/recipes/router/features/monitoring.values.yaml` during the [router installation step](#1-deploy-the-llm-d-router).
* To scrape the Coordinator's own metrics (`llm_d_coordinator_*`, listed under
  [Coordinator Metrics](../../docs/operations/observability/router-metrics.md#coordinator-metrics)),
  apply the scrape resource for your monitoring stack once the Coordinator from step 3 is running.
  With the OSS stack or OpenShift, which read Prometheus Operator resources, apply the `PodMonitor`:

  ```bash
  kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/coordinator/monitoring
  ```

  On GKE, Managed Prometheus reads its own `PodMonitoring` kind instead:

  ```bash
  kubectl apply -n ${NAMESPACE} -f ${REPO_ROOT}/guides/${GUIDE_NAME}/coordinator/monitoring/gmp-podmonitoring.yaml
  ```

* To scrape the vLLM model servers' metrics (`vllm:*`), apply one `PodMonitor` per role
  (encode, prefill, decode), built from
  [`modelserver/monitoring`](modelserver/monitoring/kustomization.yaml). They read Prometheus
  Operator resources, so they apply to the OSS stack and OpenShift; this guide does not ship
  Managed Prometheus `PodMonitoring` resources for the model servers.

  ```bash
  kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/monitoring
  ```

## Verification

### 1. Get the IP of the Entrypoint

```bash
export IP=$(kubectl get gateway llm-d-inference-gateway -n ${NAMESPACE} -o jsonpath='{.status.addresses[0].value}')
export PORT=80
```

### 2. Send Test Requests

**Open a temporary interactive shell inside the cluster:**

```bash
kubectl run curl-debug --rm -it \
    --image=${CURL_TEST_IMAGE} \
    --namespace="$NAMESPACE" \
    --env="IP=$IP" \
    --env="PORT=$PORT" \
    --env="NAMESPACE=$NAMESPACE" \
    -- /bin/bash
```

**Send a completion request:**

```bash
curl -X POST http://${IP}:${PORT}/v1/completions \
    -H 'Content-Type: application/json' \
    -d '{
        "model": "Qwen/Qwen3-VL-32B-Instruct",
        "prompt": "How are you today?"
    }' | jq
```

This short text-only prompt takes the fast path described in [Deferred decoding](#overview):
`conditional-decode` serves it on the chosen decode pod and `encode` and `prefill` never
run. With the shipped `nonCachedTokens: 8192`, the gate serves any prompt shorter than
8192 tokens directly, cached or not, so sending it twice shows no change. Check which path
a request took in the Coordinator's own log:

```bash
kubectl logs -n ${NAMESPACE} deploy/llm-d-coordinator | grep -E "cache hit|cache miss"
```

`cache hit, response forwarded` means decode served the request directly (its `pipeline
step timings` line ends at `conditional-decode`); `cache miss (412), continuing pipeline`
means decode declined the probe and the cascade ran. To see a cascade on a text prompt,
send one whose uncached suffix on the selected decode pod is at least 8192 tokens.
Lowering `nonCachedTokens` is the other way to route short prompts through prefill; see the
note on that dial in [`router/coord-disaggregation.values.yaml`](router/coord-disaggregation.values.yaml).

**Send a multimodal completion request** to exercise the full `encode → prefill →
decode` pipeline:

```bash
curl -X POST http://${IP}:${PORT}/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -d '{
        "model": "Qwen/Qwen3-VL-32B-Instruct",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "https://images.dog.ceo/breeds/retriever-golden/n02099601_3004.jpg"
                        }
                    },
                    {
                        "type": "text",
                        "text": "What is in this image?"
                    }
                ]
            }
        ],
        "max_tokens": 128
    }' | jq
```

### 3. Check OpenShift RDMA transfers

For `INFRA_PROVIDER=ocp`, confirm each model server pod has Multus `net1` through
`net8` interfaces and a nonempty `UCX_NET_DEVICES` value in
`/shared-config/llmdbench_env.sh`. Check the UCX data lane as described in
[Verify the Selected UCX Transport](../../docs/infrastructure/rdma/README.md#verify-the-selected-ucx-transport):
the KV payload should use an RDMA lane such as `rc_mlx5`, not a TCP lane.

Send a request that actually runs prefill and decode. Test with those pods on
different racks as well as within one rack. With [model-server monitoring](#5-optional-enable-monitoring)
enabled, use the decode pod's `vllm:nixl_bytes_transferred` and
`vllm:nixl_xfer_time_seconds` histograms to estimate transfer bandwidth. Use a
quiet, one-minute window with one prefill/decode pair and check that each
histogram's `_count` increases by one observation. Then divide the byte increase
by the transfer-time increase:

```promql
sum(increase(vllm:nixl_bytes_transferred_sum{pod="<decode-pod>"}[1m]))
/
sum(increase(vllm:nixl_xfer_time_seconds_sum{pod="<decode-pod>"}[1m]))
/ 1000000000
```

The result is GB/s for one transfer only when both counts show one observation
in the window; otherwise it is an average across transfers. Histogram metrics
cannot pair the bytes and time of separate individual transfers. Compare the
cross-rack result with the same-rack result, and inspect transfer-time tail
latency alongside bandwidth. See the [NIXL PromQL examples](../../docs/operations/observability/promql.md)
for the underlying metrics.

## Operating the DisaggregatedSet

The overlays run encode, prefill and decode as the three roles of one [DisaggregatedSet](https://lws.sigs.k8s.io/docs/concepts/disaggregatedset/) (`pd-disagg-coord`) with `groupIdentity: Hash`.
This guide ships `slices: 1` with the replicas from [Default Configuration](#default-configuration); each role of each slice runs as its own LeaderWorkerSet (of size 1 here, so every pod is a leader), named `pd-disagg-coord-<slice>-<revision>-<role>`.
Raise a role's `replicas` to rebalance the pipeline (for example more encode for image-heavy traffic), or `slices` to add complete, independently rolled copies of all three roles.
Scaling, rollouts, placement policy, router slice affinity, and per-role autoscaling are covered in [Disaggregated Serving: Operations (DisaggregatedSet)](../../docs/operations/disaggregation/disaggregatedset.md).

Two things to know that are specific to this guide:

* **The render Service follows the set.** [`render/service.yaml`](render/service.yaml) selects on `llm-d.ai/role: prefill`, which the set copies onto every prefill pod of every slice, so render capacity tracks the prefill role across rollouts and slice changes without any change to the Service.
* **A template change rolls all three roles**, since one revision covers the whole set. The Coordinator's pipeline calls each phase through the EPP, which only ever picks Ready pods, so a rollout degrades capacity rather than correctness. See [Rolling out a change](#rolling-out-a-change) below, and [Safe Rollouts with DisaggregatedSet](../../docs/operations/disaggregation/safe-rollouts.md) for canaries and keeping a request's phases on one revision.

### Rolling out a change

A rollout is an ordinary `kubectl apply` of the overlay: edit a role's patch (engine flags, image, resources) and re-apply. The controller creates a new revision, generates a fresh LeaderWorkerSet per role, and retires the old groups within each role's `rolloutStrategy`.

```bash
# 1. Edit the role you want to change, e.g. modelserver/gpu/vllm/base/patch-prefill.yaml
# 2. Re-apply the same overlay you deployed in step 2
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/gpu/vllm/${INFRA_PROVIDER}/

# Watch the revisions swap: one LeaderWorkerSet per role per revision
kubectl get leaderworkerset -n ${NAMESPACE} -l disaggregatedset.x-k8s.io/name=pd-disagg-coord

# Follow pods by revision; the rollout is done when only one revision remains
kubectl get pods -n ${NAMESPACE} \
    -L disaggregatedset.x-k8s.io/revision,disaggregatedset.x-k8s.io/role
```

What to expect, measured on the `coreweave` overlay (1 slice, encode 2 / prefill 4 / decode 4, `TP=2`):

| Role | `maxSurge` / `maxUnavailable` | Ready replicas during the roll |
| --- | --- | --- |
| encode | `0` / `1` | 1 of 2 |
| prefill | `0` / `1` | 3 of 4 |
| decode | `1` / `0` | 4 of 4 (surges to 5) |

* **Every role restarts, but each keeps its own template.** Changing only `patch-prefill.yaml` still creates new encode and decode pods at the new revision; their pod specs are unchanged. One revision covers the whole set.
* **Budget about 6 spare accelerators** (3 pods at `TP=2`) above the steady-state 20. The controller rolls one new group per role concurrently, so the transient peak is higher than decode's `maxSurge` alone suggests. On a cluster with no headroom the new pods stay `Pending` and the rollout stalls -- see the [known issue](../../docs/operations/disaggregation/disaggregatedset.md#known-issue-rolling-updates-can-stall-on-fully-allocated-clusters). Scale `slices` down by one first, or set decode to `maxSurge: 0` / `maxUnavailable: 1`.
* **Each new pod reloads the model.** With no shared model cache (see the note in [step 2](#2-deploy-the-model-servers)) a full 10-pod roll of `Qwen3-VL-32B-Instruct` takes roughly 20 minutes, dominated by weight loading rather than by the controller.
* **Graceful drain is already configured** on all three roles (`terminationGracePeriodSeconds: 75`, `preStop sleep 15`, `--shutdown-timeout=45`), so a retiring pod finishes its in-flight requests and the encoder-cache and KV pulls that depend on it. Raising `--shutdown-timeout` means raising `terminationGracePeriodSeconds` to match.
* **The render Service keeps serving**: it selects prefill pods by label, so it tracks whichever revision is Ready and never empties while at least one prefill pod is up.

> [!NOTE]
> Across a rollout, pairing an `encode` or `prefill` pod of one revision with a `decode` pod of another risks a failed encoder-cache or KV transfer between mismatched engine versions.
> The single-EPP topology pins every phase of a request to one revision: the Coordinator tags each phase call with `x-llm-d-disagg-revision` and gives an image's parallel encode subrequests a shared `x-llm-d-revision-decision-id`, and the `disaggregatedset-rollout-screener` in [`router/coord-disaggregation.values.yaml`](router/coord-disaggregation.values.yaml) acts on them (scoped to the shared `llm-d.ai/guide` label, so it sees all three roles;
> `disableCoordination` left unset so the encode fan-out resolves to one revision).
>
> The 3-EPP topology carries the screener in all three per-role values files.
> The screener does not read the InferencePool: it watches Pods through the manager cache and keeps the ones matching its own `scope.labelSelector`, so a role-scoped EPP still sees every role of the set, and its local coordination covers the encode fan-out.
> One case differs from the single EPP: a request that cascades after a `412` from the conditional-decode probe carries no `x-llm-d-disagg-revision` (the EPP stamps it only once an upstream endpoint responds).
> The single EPP reuses the revision it stored under the Coordinator's per-request `x-llm-d-revision-decision-id`; three EPP processes do not share that memory.
> So all three screeners key the revision choice on the same `x-session-id` header, which resolves one session to one revision on every EPP while they see the same eligible revisions and shares (each EPP derives the shares from its own Pod events, so two can briefly disagree during a rollout step; [llm-d-router#3931](https://github.com/llm-d/llm-d-router/issues/3931) carries the probe's revision across the 412 instead).
> A request without the header draws at random on encode or prefill.
> Later phases follow the stamped revision either way.
> See [Safe Rollouts with DisaggregatedSet](../../docs/operations/disaggregation/safe-rollouts.md#step-1-keep-pd-pairs-inside-one-revision).

## Benchmark

The benchmarks in this section answer two separate questions about the Coordinator.
[When to use the Coordinator](#when-to-use-the-coordinator) in the Overview condenses
the results into guidance. The sections below give the full setups and numbers.

1. **What does the Coordinator cost?** Every pipeline phase is its own round trip
   through the Proxy and EPP, while the sidecar's decode pod calls prefill directly
   in one hop. [Overhead of the extra per-phase hop](#overhead-of-the-extra-per-phase-hop)
   measures that cost in isolation: both arms were forced down the same
   prefill → decode path on every request, so the only difference left was the number
   of hops.
2. **What does the Coordinator buy?** It picks the decode pod only after prefill has
   finished, on the pool's state at that moment. The sidecar commits to prefill and
   decode together before prefill starts.
   [Deferred decoding under heavy multimodal load](#deferred-decoding-under-heavy-multimodal-load-qwen3-vl-235b-h200)
   measures that benefit under a workload chosen to make the later pick matter.

### Overhead of the extra per-phase hop

The Coordinator adds a real architectural cost per request: every pipeline phase
(`encode`, `prefill`, `decode`) is its own round trip through the Proxy and EPP
(`conditional-decode` → `encode` → `prefill` → `decode`, each a separate `ext_proc`
scheduling decision), versus the sidecar's decode pod calling prefill directly in one hop. That's close to double the
local network hops for a P/D-only request.

To isolate the hop count, both arms were forced down the full prefill → decode path on
every request. Otherwise the comparison would mix in two different decisions about
*whether* to disaggregate. The sidecar ran with `always-disagg-pd-decider`, which always
dispatches a separate prefill call. The Coordinator ran a `prefill → decode` pipeline:
the [PD-only pipeline](#installation-instructions) with its `conditional-decode` step
removed, so the decode-first fast path never fired. With prefill guaranteed on both
sides, the Coordinator's extra Gateway/EPP round trip per phase is the only remaining
architectural difference.

Both single-request sweeps below share the same deployment: `openai/gpt-oss-120b` on
H200 GPUs, decode at 1 replica × TP4 (4 GPUs), prefill at 1 replica × TP1 (1 GPU), 5
GPUs total, identical on both architectures. Prefill and decode were pinned to the same
nodes on both arms to keep node variance out of the comparison.

* **[Varying input prompt length](https://github.com/dmitripikus/coordinator-performance/tree/main/pd-comparison-analysis/inconcurrent_var_prompt_always_disaggr_pinned)**
  (1, 10, 100, 1,000 prompt tokens; fixed 20-token output; prefill/decode pinned to
  identical nodes on both architectures to isolate architecture from node variance):

  <p float="left">
    <img alt="ttft distribution" src="benchmark-results/inconcurrent_var_prompt_always_disaggr_pinned/ttft_distribution.png" width="45%" />
    <img alt="request latency distribution" src="benchmark-results/inconcurrent_var_prompt_always_disaggr_pinned/request_latency_distribution.png" width="45%" />
  </p>

  Median TTFT is 1.8–4.8% higher with the Coordinator at all four prompt lengths
  (e.g. 40.36ms vs. 38.51ms at 10 tokens). Median request latency is within 0.2–1.5%,
  and median ITL (time per output token) within ±0.7%, which is measurement noise.

* **[Varying output length](https://github.com/dmitripikus/coordinator-performance/tree/main/pd-comparison-analysis/inconcurrent_var_output_always_disaggr_pinned)**
  (100, 500, 1,000, 2,500 output tokens; fixed 250-token input; same node-pinning):

  <p float="left">
    <img alt="ttft distribution" src="benchmark-results/inconcurrent_var_output_always_disaggr_pinned/ttft_distribution.png" width="45%" />
    <img alt="request latency distribution" src="benchmark-results/inconcurrent_var_output_always_disaggr_pinned/request_latency_distribution.png" width="45%" />
  </p>

  Median TTFT is 1.6-4.9% higher with the Coordinator; median request latency is
  within ±0.9% and median ITL within ±0.35% across all four output lengths: the two
  architectures are described as "essentially identical" here, with the Coordinator
  showing a heavier decode-tail (occasional slow tokens raising p95/p99 ITL) that
  doesn't move the median.

* **[Concurrent stress spikes](https://github.com/dmitripikus/coordinator-performance/blob/main/pd-comparison-analysis/6Dx4GPU_4Px8GPU_DeepSeek-V2_concurrent/coord_vs_sidecar_random_spikes_summary.md)**:
  a larger, concurrent deployment to check whether the extra hop shows up under
  load instead of one request at a time. `deepseek-ai/DeepSeek-V2` on H200 GPUs,
  decode at 6 replicas × TP4 (24 GPUs), prefill at 4 replicas × TP8 (32 GPUs), 56
  GPUs total, identical on both architectures. `inference-perf`'s `random_spikes`
  scenario drove fixed 1000/1500-token input/output requests through 9 concurrency
  stages from 50 to 500; every stage hit 100% success on both sides.

  <p float="left">
    <img alt="ttft distribution" src="benchmark-results/6Dx4GPU_4Px8GPU_DeepSeek-V2_concurrent/ttft_distribution.png" width="45%" />
    <img alt="request latency distribution" src="benchmark-results/6Dx4GPU_4Px8GPU_DeepSeek-V2_concurrent/request_latency_distribution.png" width="45%" />
  </p>

  At the two lowest concurrency stages the Coordinator is ahead on both metrics that
  matter most for latency-sensitive traffic: median request latency is about 10%
  lower at 50 concurrent requests and 7% lower at 100, and median TTFT is about 12%
  lower at 50 and 10% lower at 100. From 150 concurrent requests up, both metrics
  converge to within about 2-7% either way, with neither side holding a consistent
  edge (ITL differences stay small throughout, roughly 0.1-1.9ms at any given
  stage). Both scale similarly as load rises (TTFT from ~350-390ms to ~1850-1920ms,
  ITL from ~16.6-18.5ms to ~37-37.2ms across the range).

**Bottom line**: the Coordinator's extra per-phase network hop is measurable in TTFT
(a consistent few-percent, single-digit-millisecond gap) but not in ITL/TTOT or overall
request latency, which track the sidecar architecture within about 1.5% across every
prompt and output length tested. Under concurrent load the extra hop doesn't cost
anything either: at low concurrency (up to ~100 concurrent requests) the Coordinator
actually has *lower* request latency and TTFT than the sidecar, and from there on up
the two are essentially tied. More network hops, in other words, don't translate
into a performance penalty.

### Deferred decoding under heavy multimodal load (Qwen3-VL-235B, H200)

The [overhead runs above](#overhead-of-the-extra-per-phase-hop) found that the extra
per-phase round trip costs a few milliseconds of TTFT. This benchmark asks the other
question: *is there a benefit to picking the decode pod later?* The sidecar picks
prefill and decode together, before prefill starts. The Coordinator picks decode only
after prefill has finished, when the pool's state may have changed. The workload was
chosen to make that difference matter: long multimodal prefills, long outputs, and
decode pushed to its KV-cache limit.

Setup: 4 × `a3-ultragpu-8g` (8 × H200 141GB each), `Qwen/Qwen3-VL-235B-A22B-Instruct` on
vLLM v0.26.0, TP=8 (one pod per node), NixlConnector over GKE multi-network RDMA,
2 prefill + 2 decode pods. Both arms run in Gateway mode behind the same GKE Gateway,
with the same EPP image and this guide's scheduling profiles on both sides: prefill =
`prefix-cache-affinity-filter` + `token-load-scorer`, decode = `active-request-scorer`.
The sidecar arm is the [P/D Disaggregation](../pd-disaggregation/README.md) guide
(`always-disagg-pd-decider`). The Coordinator arm runs the `prefill → decode` pipeline
with no `conditional-decode`, so every request does prefill then decode on both arms.
Load comes from [inference-perf](https://github.com/kubernetes-sigs/inference-perf)
running in-cluster: ~300 text tokens plus 1–14 synthetic images per request, every
request unique, the same seed on both arms, and each load level run twice.

**Where the two architectures tie.** With a fixed 6000-token output and 1–12 × 1080p
images per request, a closed-loop concurrency ladder (50 → 300) can't tell the arms
apart: throughput, TPOT, ITL and E2E latency agree within ~2% at every level, and
p99 TTFT within 1–4%. Bursts of 160–280 requests with the same per-request shape give
the Coordinator a ~10% mean/p99 TTFT edge only at the decode KV-capacity knee (N≈160),
and nothing above it, where both decode pods queue regardless of routing. A
1 prefill + 3 decode layout is prefill-bound. The Coordinator keeps the three decode pods visibly
more even (running-request gap 2 vs. 6), but decode is never contended, so nothing
improves and the extra per-phase Gateway hop costs 4–8% of TTFT.

**Where the Coordinator wins.** Keep 2P/2D and make the per-request load heavy-tailed:
output length log-normal (mean 2500, std 3000, capped at 11000 tokens) and 1–14 mixed
360p/1080p images, about a 10× spread in both KV footprint and decode residency. Then
release the requests in bursts of 300 / 360 / 420, so the two decode pods run at
125–145 concurrent requests and 85–100% KV. Means of two repeats per level
(sidecar / Coordinator):

| Burst size | Throughput (req/s) | Mean E2E (s)  | Mean TTFT (s)   | P99 TTFT (s)  | Mean TPOT (ms)  |
| ---------- | ------------------ | ------------- | --------------- | ------------- | --------------- |
| 300        | 0.93 / **1.03**    | 137 / **124** | 45.9 / **41.8** | 92 / **90**   | 44.0 / 44.6     |
| 360        | 1.01 / **1.06**    | 150 / **143** | 55.0 / **52.6** | 115 / **106** | 46.1 / 46.6     |
| 420        | 1.05 / **1.15**    | 171 / **154** | 64.1 / **61.1** | 147 / **124** | 52.1 / **45.7** |

<p float="left">
  <img alt="2p2d throughput" src="benchmark-results/2Px8GPU_2Dx8GPU_Qwen3-VL-235B-A22B_burst/2p2d_throughput.png" width="45%" />
  <img alt="2p2d latency" src="benchmark-results/2Px8GPU_2Dx8GPU_Qwen3-VL-235B-A22B_burst/2p2d_latency.png" width="45%" />
</p>
<p float="left">
  <img alt="2p2d decode imbalance" src="benchmark-results/2Px8GPU_2Dx8GPU_Qwen3-VL-235B-A22B_burst/2p2d_decode_imbalance.png" width="60%" />
</p>

Throughput is 4–10% higher and mean E2E latency 5–10% lower at every burst size. At 420
requests, p99 TTFT drops 15% and mean TPOT 12%. The per-pod traces show the mechanism,
not just the outcome. Under the sidecar the two decode pods start level and drift apart
as short requests finish, because every placement was fixed at t=0. At 420 requests the
gap reaches 71 running requests, and one pod exhausts its KV with 84 requests queued
behind it while the other drains. Under the Coordinator the two pods stay within ~15
requests of each other for the whole burst.

**When to expect an advantage from deferred decoding.** The EPP picks the decode pod
with the fewest in-flight requests, and it tracks that count in-process at *scheduling*
time rather than reading it back from vLLM. So the sidecar's early pick isn't working
from stale data: it is an exact reservation made before prefill starts. The
Coordinator's later pick adds information only when all three of the following hold:

1. **Decode is the contended stage** (KV near its limit, or per-step latency rising
   with batch size). If prefill is the bottleneck, the decode choice doesn't matter and
   the Coordinator's extra round trip per phase is a small net cost.
2. **Per-request load is heterogeneous**: long-tailed output lengths and/or widely
   varying prompt (image) sizes, so an equal *count* of requests per pod isn't an equal
   *load*. With uniform requests, the count is already the right measure.
3. **Placement is committed in bulk** (bursts). Deciding when prefill completes lets
   the Coordinator see which pod has actually freed KV since the burst arrived. In a
   steady stream, completions feed the sidecar's counts the same information, and the
   two converge.

Deployments that pick decode from scraped vLLM metrics (`queue-scorer`,
`kv-cache-utilization-scorer`) are likely to see a larger gap than measured here,
because those signals lag and leave out requests still in prefill. The in-process
`token-load-scorer` and `active-request-scorer` used by both guides remove most of that
staleness.

### What the numbers don't cover

* **`conditional-decode` is off in every run.** All the benchmarks above, cost and win
  alike, disable it so that both arms prefill every request. They measure the
  Coordinator's worst case, not the pipeline this guide ships, where requests that hit
  decode's prefix cache, or are short enough, skip encode and prefill entirely.
* **Tokenizing once isn't quantified.** Experimentally, the `render` step can hand
  token IDs to encode and prefill through `/inference/v1/generate`
  (`use_openai_format: false`) so no worker re-tokenizes. The request-size cost of that
  format is measured in the
  [Coordinator architecture doc](https://github.com/llm-d/llm-d-router/blob/main/docs/coordinator_architecture.md),
  but its wall-clock benefit isn't measured yet. This guide uses the default OpenAI-format path.
* **ITL spread is wider with the Coordinator.** On the input-length sweep, the ITL
  p90–p10 spread is roughly 2.4–3.2ms vs. the sidecar's 0.8–1.5ms, and the
  output-length sweep shows a heavier decode tail (occasional slow tokens raising
  p95/p99 ITL). Neither moves the median, and the linked analysis doesn't find the root cause.

## Cleanup

Same commands regardless of topology — `${ROUTER_RELEASES}` and
`${ROUTER_HTTPROUTE_OVERLAY}` were exported in step 1, `${COORDINATOR_OVERLAY}`
in step 3. The router HTTPRoute and the Coordinator are torn down by rebuilding
the same overlay that created them, so provider-specific resources (the GKE
`HealthCheckPolicy` and `GCPBackendPolicy`s) go with them; `--ignore-not-found`
keeps that safe if you never got as far as applying some of them:

```bash
for RELEASE in $(echo ${ROUTER_RELEASES}); do
  helm uninstall ${RELEASE} -n ${NAMESPACE}
done
kustomize build ${REPO_ROOT}/guides/${GUIDE_NAME}/${ROUTER_HTTPROUTE_OVERLAY}/ | envsubst | kubectl delete -n ${NAMESPACE} --ignore-not-found -f -

kustomize build ${REPO_ROOT}/guides/${GUIDE_NAME}/coordinator/${COORDINATOR_OVERLAY}/ | envsubst | kubectl delete -n ${NAMESPACE} --ignore-not-found -f -
kubectl delete -n ${NAMESPACE} --ignore-not-found -k ${REPO_ROOT}/guides/${GUIDE_NAME}/coordinator/monitoring
kubectl delete -n ${NAMESPACE} --ignore-not-found -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/monitoring
kubectl delete -n ${NAMESPACE} --ignore-not-found -f ${REPO_ROOT}/guides/${GUIDE_NAME}/coordinator/monitoring/gmp-podmonitoring.yaml # GKE Managed Prometheus only

kubectl delete -n ${NAMESPACE} --ignore-not-found -k ${REPO_ROOT}/guides/${GUIDE_NAME}/render/
kubectl delete -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/gpu/vllm/${INFRA_PROVIDER}
```

Deleting the `DisaggregatedSet` cascades to its LeaderWorkerSets, their pods, and
per-slice Services. The LeaderWorkerSet controller installed in the
[Prerequisites](#prerequisites) is cluster-scoped and shared with other guides, so it is
left in place.

This deletes every resource the guide created, but leaves the namespace itself (and
anything else in it, like the `llm-d-hf-token` secret) alone — `kubectl delete
namespace ${NAMESPACE}` if you want it gone entirely.

If nothing else in your cluster still uses it, also remove the
`llm-d-inference-gateway` Gateway by following [the gateway istio cleanup guide](../../docs/infrastructure/gateway/istio.md#cleanup), or
[the agentgateway cleanup guide](../../docs/infrastructure/gateway/agentgateway.md#cleanup).
