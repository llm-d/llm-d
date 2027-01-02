# Calibrating `peakPrefillThroughput`

Router configs that use the `prefix-cache-affinity-filter` plugin set
`peakPrefillThroughput` on it. The filter uses this value to estimate per-endpoint
time-to-first-token from in-flight load, which drives prefix-cache-aware routing.

The value is **hardware- and model-specific** — the plugin default (`15928`) is
calibrated for Qwen 32B on H100 80 GB (TP=2). If you deploy a different model or accelerator, measure your
own with this tool and set it on the `prefix-cache-affinity-filter` plugin in your
guide's router values file. (The Qwen3-Coder-480B guide ships `16444`, measured for
Qwen3-Coder-480B-FP8 on TPU v7x.)

See the [**configuration matrix**](./configuration-matrix.md) for the reference values by
(model, accelerator) shipped under `guides/`, and which combinations still need a calibration run.

## What it measures

`calibrate.sh` runs a short Kubernetes Job ([`calibration-peak-throughput.yaml`](calibration-peak-throughput.yaml))
that sends warmup + measurement requests of exactly `CHUNK_SIZE` random token IDs (so the
prefix cache misses every time and we measure true prefill), records TTFT, and computes:

```text
peakPrefillThroughput = CHUNK_SIZE / median(TTFT)   # tokens/sec
```

It **only measures and prints** the value — it does not modify any config.

## Prerequisites

- The stack is deployed and serving (router + model server), reachable from the Job's network.
- `kubectl` and `envsubst` on your `PATH`.

## Usage

```bash
GUIDE_NAME=qwen3-coder-480b \
NAMESPACE=llm-d-qwen3-coder-480b \
MODEL_NAME=Qwen/Qwen3-Coder-480B-A35B-Instruct-FP8 \
CHUNK_SIZE=8192 \
./calibrate.sh
```

| env var | meaning | default |
| --- | --- | --- |
| `GUIDE_NAME` | release/guide name (used for the `<name>-epp` service) | `optimized-baseline` |
| `NAMESPACE` | namespace the stack runs in | `default` |
| `MODEL_NAME` | model vLLM is serving | `Qwen/Qwen3-32B` |
| `CHUNK_SIZE` | request size; **must match vLLM `--max-num-batched-tokens`** | `8192` |
| `T_MAX_SECONDS` | TTFT SLO tolerance (informational `TAU` line only) | `18` |
| `VLLM_ENDPOINT` | `http://host:port`; auto-discovered from the EPP service if unset | — |
| `NUM_WARMUP` / `NUM_MEASUREMENTS` | request counts | `5` / `20` |

## Applying the value

Set the measured number on the `prefix-cache-affinity-filter` plugin in your guide's
router values file:

```yaml
- type: prefix-cache-affinity-filter
  parameters:
    peakPrefillThroughput: <measured value>
```

Then re-apply the router release (`helm upgrade ... -f <your-guide>.values.yaml`) and
restart the EPP:

```bash
kubectl rollout restart -n ${NAMESPACE} deployment/${GUIDE_NAME}-epp
```

## Files

| file | purpose |
| --- | --- |
| `calibrate.sh` | orchestration: runs the Job, extracts and prints the value |
| `calibration-peak-throughput.yaml` | the measurement Job + its Python script (ConfigMap) |
| `calibrate-decode.sh` | runs the decode Job and checks the Ready replica count |
| `calibration-peak-decode.yaml` | decode measurement Job and Python script (ConfigMap) |

## Calibrating `minCachedTokenDelta`

Router configs that use the `p2p-source-producer` (the
[p2p-kv-cache-sharing guide](../../../p2p-kv-cache-sharing/README.md)) set
`minCachedTokenDelta` on it: a pull is requested only when a peer holds at
least that many more cached prefix tokens than the scheduled pod. Below the
pull-versus-recompute crossover a pull costs more than recomputing, so the
right value is the crossover — and the crossover is **model-, hardware- and
transport-specific** (measured on gpt-oss-120b/H200: below 2K with `rdma/ib`
on the pods; calibrate separately on the TCP fallback).

[`calibrate-min-cached-token-delta.sh`](calibrate-min-cached-token-delta.sh)
runs a Job ([`calibration-min-cached-token-delta.yaml`](calibration-min-cached-token-delta.yaml))
that measures it against two live model-server pods: per length and
repetition it seeds a fresh random token-ID prompt on the source pod, then
times the consumer pod serving that prompt with and without
`kv_transfer_params.remote_kv_source` (independent prompts for each leg,
because the consumer caches whatever it just served). The mesh is warmed
first so the one-time session-establishment cost is excluded. It prints the
measured ladder and the recommendation:

```text
MIN_CACHED_TOKEN_DELTA=<smallest tested length where the pull won>
```

```bash
NAMESPACE=llm-d-p2p \
POD_SELECTOR=llm-d.ai/guide=p2p-kv-cache-sharing \
MODEL_NAME=openai/gpt-oss-120b \
./calibrate-min-cached-token-delta.sh
```

Unlike the peak-throughput Job this cannot go through the router — the pull
is driven by injecting `kv_transfer_params` directly at two engine
endpoints — so the script talks to pod IPs (`ENGINE_PORT`, default `8200`).
Prerequisites: the OffloadingConnector P2P tier on the pods,
`PYTHONHASHSEED` pinned fleet-wide, and the same transport you will deploy
on. Lengths must be multiples of the vLLM block size.

## Calibrating `peakDecodeThroughput`

Use a fixed decode pool and a streaming vLLM endpoint. Set `VLLM_ENDPOINT` to
override EPP discovery. The Job sends random token-ID prompts (`ISL=256`)
and requests long outputs (`OSL=1024`) with `ignore_eos`. Each stage runs an
open-loop Poisson stream for `STAGE_SECONDS` (default 300). Set `RATES` in
requests per second and `TPOT_TARGET` in seconds per output token.

<!-- llm-d-cicd:skip start -->
```bash
GUIDE_NAME=pd-disaggregation NAMESPACE=llm-d-pd-disaggregation \
MODEL_NAME=openai/gpt-oss-120b RATES=0.5,1,2,4 STAGE_SECONDS=300 TPOT_TARGET=0.1 \
PEAK_PREFILL_THROUGHPUT=33821 WORKLOAD_ISL=5000 WORKLOAD_OSL=250 \
./calibrate-decode.sh
```
<!-- llm-d-cicd:skip end -->

The Job tries rates in ascending order and stops when p90 TPOT exceeds the target.
If the lowest rate fails, it emits no capacity. Otherwise it reports the best
passing throughput including drain time (`PEAK_DECODE_THROUGHPUT` in tokens/s
per replica), `WINNING_RATE_RPS` and `MEASURED_P90_TPOT_MS`. If `SATURATED=false`,
all rates passed. Raise the rates to test the limit.

The script counts Ready pods matching `DECODE_SELECTOR` (default `llm-d.ai/role=decode`)
and rejects a count change. Set `DECODE_REPLICAS` to bypass discovery and this check.
Supply measured per-replica prefill throughput for `P_D_RATIO` (prefill replicas per
decode replica) and `RECOMMENDED_P_D_RATIO`. Workload lengths default to probe lengths.

```text
P_D_RATIO = (WORKLOAD_ISL / PEAK_PREFILL_THROUGHPUT) / (WORKLOAD_OSL / PEAK_DECODE_THROUGHPUT)
```
