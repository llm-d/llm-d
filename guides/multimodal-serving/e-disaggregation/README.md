# E-Disaggregation (Encode Disaggregation)

> [!NOTE]
> This page is the Encode-disaggregated scenario that the multimodal nightly E2E workflow deploys. The published well-lit path, which covers aggregated serving and Encode disaggregation (E/PD, E/P/D) with mechanism verification, is [Multimodal Model Serving](../README.md).

## Overview

This experimental guide deploys encode-disaggregated multimodal inference workloads. Encode disaggregation offloads the multimodal encoding stage (converting raw images, video, or audio into embeddings) to dedicated workers. The resulting embeddings are consumed by prefill/decode workers alongside text tokens. When a request contains multiple multimodal entries, different Encode workers can process them concurrently.

> [!WARNING]
> Encode disaggregation is under active development in vLLM, SGLang, and the llm-d Router.

The logical worker roles are common across serving engines, but orchestration and embedding transfer are engine-specific:

* **vLLM** - the llm-d Router selects Encode and downstream workers, and the routing sidecar coordinates EC Connector transfers.
* **SGLang** - the llm-d Router selects the PD worker, which dispatches media items to statically configured Encode workers.

llm-d supports two encode-disaggregated topologies:

| Topology | Description | Workers |
| -------- | ----------- | ------- |
| **E/PD** | Encode separated from Prefill+Decode | Encode workers + PD workers |
| **E/P/D** | Full three-stage pipeline | Encode workers + Prefill workers + Decode workers |

> [!NOTE]
> The Encode (E) stage is only relevant for requests with multimodal content (images, video, or audio). For text-only requests, the encode stage is skipped regardless of the configured topology.

### vLLM E/PD Reference Configuration

In E/PD, dedicated encode workers handle multimodal processing while a single worker type handles both prefill and decode. Multiple encode workers enable parallel processing of multimodal entries within a single request:

* 2 TP=2 Encode Workers (multimodal encoding, parallelized across entries)
* 8 TP=2 Decode Workers (prefill + decode combined)

### vLLM E/P/D Reference Configuration

E/P/D extends P/D disaggregation by adding a dedicated encode stage. This provides maximum specialization, with multiple encode workers processing multimodal content in parallel:

* 2 TP=2 Encode Workers (multimodal encoding, parallelized across entries)
* 4 TP=2 Prefill Workers
* 4 TP=2 Decode Workers

On AMD Instinct MI355X the E/P/D profile runs 2 Encode + 6 Prefill + 2 Decode instead.

### Best Practices

Encode disaggregation is most beneficial for workloads with:

* **Multimodal content** - requests containing images, video, or audio that require significant encoding compute
* **High multimodal-to-text ratio** - workloads where a large fraction of requests contain multimodal inputs
* **Large vision models** - models where the vision encoder is expensive relative to text processing (e.g. large ViT backbones)

Choose between topologies:

* **E/PD** - simpler deployment; best when prefill and decode do not need separate scaling, or when the primary bottleneck is encode
* **E/P/D** - extends the [P/D Disaggregation](../../pd-disaggregation/README.md) guide by adding a dedicated encode stage. The reasons for separating prefill from decode (heterogeneous parallelism, xPyD ratios, workload specialization) are described in
  [When to use P/D and how to tune it](../../../docs/architecture/disaggregation/pd-disaggregation.md#when-to-use-pd-and-how-to-tune-it). That section also points to [Known NIXL Connector Issues and Limitations](../../../docs/operations/disaggregation/vllm.md#known-nixl-connector-issues-and-limitations), which applies equally to the P/D stage of this topology:
  * [Prefill TP > Decode TP is not supported for most model architectures](../../../docs/operations/disaggregation/vllm.md#prefill-tp--decode-tp-is-not-supported)
  * [Decode-side stale NIXL agent cache after a prefill pod restart](../../../docs/operations/disaggregation/vllm.md#stale-nixl-agent-cache-after-a-prefill-pod-restart)

### Deployment Profiles

| Engine | Topology | Accelerators | Model server | Router values | Details |
| --- | --- | --- | --- | --- | --- |
| vLLM | E/PD | NVIDIA GPU | `modelserver/gpu/vllm/e-pd/` | `router/vllm/e-pd-disaggregation.values.yaml` | Default vLLM profile |
| vLLM | E/P/D | NVIDIA GPU | `modelserver/gpu/vllm/e-p-d/` | `router/vllm/e-p-d-disaggregation.values.yaml` | Default vLLM profile |
| vLLM | E/PD | AMD GPU | `modelserver/amd/vllm/e-pd/moriio/` | `router/vllm/e-pd-disaggregation.values.yaml` + `amd.e-pd-disaggregation.values.yaml` | MoRI-IO for the embeddings: [AMD E/PD and E/P/D over MoRI-IO](#amd-epd-and-epd-over-mori-io) |
| vLLM | E/P/D | AMD GPU | `modelserver/amd/vllm/e-p-d/moriio/` | `router/vllm/e-p-d-disaggregation.values.yaml` + `amd.e-p-d-disaggregation.values.yaml` | MoRI-IO for the embeddings and the KV cache: [AMD E/PD and E/P/D over MoRI-IO](#amd-epd-and-epd-over-mori-io) |
| SGLang | E/PD | Intel XPU Encode + GPU PD | `modelserver/hetero/sglang/e-pd/xpu-encode-gpu-pd/` | `router/sglang/e-pd-disaggregation.values.yaml` | [SGLang XPU Encode + GPU PD profile](./profiles/sglang-xpu-encode-gpu-pd.md) |

## Prerequisites

* Have the [proper client tools installed on your local system](../../../helpers/client-setup/README.md) to use this guide.
* Checkout llm-d repo:

```bash
export branch="main" # branch, tag, or commit hash
git clone https://github.com/llm-d/llm-d.git && cd llm-d && git checkout ${branch}
```

* Set the common guide environment:

```bash
export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))
source "${REPO_ROOT}/guides/env.sh"
export GUIDE_PATH="multimodal-serving/e-disaggregation"
export ACCELERATOR=gpu # gpu | amd (see AMD E/PD and E/P/D over MoRI-IO): selects the router values and model server overlays
```

### Select a Deployment Profile

For the vLLM E/PD profile:

```bash
export RELEASE_NAME="e-disaggregation"
export TOPOLOGY="e-pd"
export NAMESPACE="llm-d-e-pd-disaggregation"
export MODEL_NAME="Qwen/Qwen3-VL-32B-Instruct"
export INFRA_PROVIDER="gke" # gpu: base | coreweave | gke; amd: moriio/base
export ROUTER_VALUES="${REPO_ROOT}/guides/${GUIDE_PATH}/router/vllm/${TOPOLOGY}-disaggregation.values.yaml"
export MODEL_SERVER_PATH="${REPO_ROOT}/guides/${GUIDE_PATH}/modelserver/${ACCELERATOR}/vllm/${TOPOLOGY}/${INFRA_PROVIDER}"
export MONITORING_COMPONENT="monitoring-epd"
export ROUTER_INFERENCE_POOL_CREATE="true"
```

For the vLLM E/P/D profile:

```bash
export RELEASE_NAME="e-disaggregation"
export TOPOLOGY="e-p-d"
export NAMESPACE="llm-d-e-p-d-disaggregation"
export MODEL_NAME="Qwen/Qwen3-VL-32B-Instruct"
export INFRA_PROVIDER="gke" # gpu: base | coreweave | gke; amd: moriio/base
export ROUTER_VALUES="${REPO_ROOT}/guides/${GUIDE_PATH}/router/vllm/${TOPOLOGY}-disaggregation.values.yaml"
export MODEL_SERVER_PATH="${REPO_ROOT}/guides/${GUIDE_PATH}/modelserver/${ACCELERATOR}/vllm/${TOPOLOGY}/${INFRA_PROVIDER}"
export MONITORING_COMPONENT="monitoring-epd"
export ROUTER_INFERENCE_POOL_CREATE="true"
```

For SGLang E/PD, use the variables and cluster requirements in the [SGLang XPU Encode + GPU PD profile](./profiles/sglang-xpu-encode-gpu-pd.md).

### Complete Common Prerequisites

* Install the Gateway API Inference Extension CRDs:

```bash
# GAIE_URL is automatically calculated from GAIE_VERSION at ${REPO_ROOT}/guides/env.sh
kubectl apply -f https://github.com/kubernetes-sigs/gateway-api-inference-extension/${GAIE_URL}/v1-manifests.yaml
```

* Create a target namespace for the installation:

```bash
kubectl create namespace ${NAMESPACE}
```

* [Create the `llm-d-hf-token` secret in your target namespace with the key `HF_TOKEN` matching a valid HuggingFace token](../../../helpers/hf-token.md) to pull models.
<!-- llm-d-cicd:skip start -->
```bash
export HF_TOKEN=<your HuggingFace token>
kubectl create secret generic llm-d-hf-token \
  --from-literal="HF_TOKEN=${HF_TOKEN}" \
  --namespace "${NAMESPACE}" \
  --dry-run=client -o yaml | kubectl apply -f -
```
<!-- llm-d-cicd:skip end -->

## Installation Instructions

### 1. Deploy the llm-d Router

#### Standalone Mode

This deploys the llm-d Router with an Envoy sidecar, it doesn't set up a Kubernetes Gateway.

The standalone chart creates an `InferencePool` by default. Profiles that use direct endpoint discovery can set `ROUTER_INFERENCE_POOL_CREATE=false`. This setting applies only to standalone mode; Gateway mode still requires an `InferencePool`.

```bash
helm install ${RELEASE_NAME} \
    ${ROUTER_STANDALONE_CHART} \
    -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
    -f ${ROUTER_VALUES} \
    -f ${REPO_ROOT}/guides/${GUIDE_PATH}/router/vllm/${ACCELERATOR}.${TOPOLOGY}-disaggregation.values.yaml \
    --set router.inferencePool.create="${ROUTER_INFERENCE_POOL_CREATE:-true}" \
    -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
```

<details>
<summary><b>Gateway Mode</b></summary>

To employ a Kubernetes Gateway managed proxy instead of the standalone one, then instead of applying the standalone helm chart above, do the following:

1. *Deploy a Kubernetes Gateway*. Follow [the gateway guides](../../../docs/infrastructure/gateway) for step by step deployment for a Gateway named `llm-d-inference-gateway`. You only need to create one Gateway for your cluster, all guides can share one Gateway each with a separate HTTPRoute.
2. *Deploy the llm-d Router and an HTTPRoute*. The following deploys the llm-d Router with an HTTPRoute that connects it to the Gateway created in the previous step (set `provider.name` to the gateway provider you deployed):

```bash
export PROVIDER_NAME=gke # other: none, agentgateway, or istio
helm install ${RELEASE_NAME} \
    ${ROUTER_GATEWAY_CHART} \
    -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
    -f ${REPO_ROOT}/guides/recipes/router/features/httproute-flags.yaml \
    -f ${ROUTER_VALUES} \
    -f ${REPO_ROOT}/guides/${GUIDE_PATH}/router/vllm/${ACCELERATOR}.${TOPOLOGY}-disaggregation.values.yaml \
    --set provider.name=${PROVIDER_NAME} \
    -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
```

</details>

### 2. Deploy the Model Server

Apply the Kustomize overlays for your chosen topology:

Choose the overlay matching your infrastructure provider:

* **GKE**: Deploys on GKE. The overlay does not configure RDMA yet, so KV-cache and encoder-cache transfers use TCP. For the DRA and DRANet (RoCE) setup that the P/D guide uses, see [P/D platform prerequisites](../../pd-disaggregation/README.md#prerequisites) and the [`gke-rdma` component](../../recipes/modelserver/components/gke-rdma/kustomization.yaml).
* **CoreWeave**: Deploys on CoreWeave.

```bash
kubectl apply -n ${NAMESPACE} -k ${MODEL_SERVER_PATH}
```

### 3. Enable Monitoring (optional)

* Install the [Monitoring stack](../../../docs/operations/observability).
* To enable Prometheus monitoring on the llm-d router, add `-f ${REPO_ROOT}/guides/recipes/router/features/monitoring.values.yaml` during the [router installation step](#1-deploy-the-llm-d-router).
* Deploy the monitoring resources for model servers:

```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/recipes/modelserver/components/${MONITORING_COMPONENT}
```

## Verification

### 1. Get the IP of the Proxy

**Standalone Mode:**

```bash
export IP=$(kubectl get service ${RELEASE_NAME}-epp -n ${NAMESPACE} -o jsonpath='{.spec.clusterIP}')
```

<details>
<summary> <b>Gateway Mode</b> </summary>

```bash
export IP=$(kubectl get gateway llm-d-inference-gateway -n ${NAMESPACE} -o jsonpath='{.status.addresses[0].value}')
```

</details>

### 2. Send Test Requests

**Open a temporary interactive shell inside the cluster:**

```bash
kubectl run curl-debug --rm -it \
    --namespace="$NAMESPACE" \
    --image=${CURL_TEST_IMAGE} \
    --env="IP=$IP" \
    --env="MODEL_NAME=$MODEL_NAME" \
    -- /bin/bash
```

**Send a multimodal request (image):**

This example uses an embedded PNG so the model-server pods do not require outbound network access.

```bash
curl -sS -f -X POST http://${IP}/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -d '{
        "model": "'"${MODEL_NAME}"'",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAAS0lEQVR42u3PQQkAAAgAsetfWiP4FgYrsKZeS0BAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEDgsqnc8OJg6Ln3AAAAAElFTkSuQmCC"
                        }
                    },
                    {
                        "type": "text",
                        "text": "What color is this image?"
                    }
                ]
            }
        ],
        "max_tokens": 128
    }' | jq .
```

**Send a text-only request (encode stage will be skipped):**

```bash
curl -sS -f -X POST http://${IP}/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -d '{
        "model": "'"${MODEL_NAME}"'",
        "messages": [
            {
                "role": "user",
                "content": "How are you today?"
            }
        ],
        "max_tokens": 128
    }' | jq .
```

### 3. Confirm the EC Transfer (vLLM profiles)

A successful multimodal response does not show that the encoder output came from the Encode Worker, because a consumer that receives no encoder output encodes the media locally. The ECCPU Connector logs the transfer at `DEBUG` level only, so set the log level on the consumer (the decode pods in E/PD, the prefill pods in E/P/D):

```bash
export EC_CONSUMER_ROLE=decode # use "prefill" for the E/P/D profile
# Changing one role's template rolls every role of the set.
ROLE=$(kubectl get disaggregatedset/pd-disagg-${TOPOLOGY} -n ${NAMESPACE} -o json | jq --arg r "${EC_CONSUMER_ROLE}" '.spec.roles | map(.name) | index($r)')
kubectl patch disaggregatedset/pd-disagg-${TOPOLOGY} -n ${NAMESPACE} --type=json \
  -p "[{\"op\": \"add\", \"path\": \"/spec/roles/${ROLE}/spec/leaderWorkerTemplate/workerTemplate/spec/containers/0/env/-\", \"value\": {\"name\": \"VLLM_LOGGING_LEVEL\", \"value\": \"DEBUG\"}}]"
kubectl wait --for=condition=Available disaggregatedset/pd-disagg-${TOPOLOGY} -n ${NAMESPACE} --timeout=1800s
```

Send the multimodal request from step 2 again, then search the consumer logs:

```bash
kubectl logs -l llm-d.ai/role=${EC_CONSUMER_ROLE} -c modelserver -n ${NAMESPACE} --tail=-1 | grep "EC consumer: NIXL xfer complete"
```

One line for each transferred multimodal item shows that the transfer works. If there is no such line, make sure that the image contains the P2P NIXL mode (see [EC Connector](#ec-connector)). Remove the variable when you are done:

```bash
ENV=$(kubectl get disaggregatedset/pd-disagg-${TOPOLOGY} -n ${NAMESPACE} -o json | jq --argjson i "${ROLE}" '.spec.roles[$i].spec.leaderWorkerTemplate.workerTemplate.spec.containers[0].env | map(.name) | index("VLLM_LOGGING_LEVEL")')
kubectl patch disaggregatedset/pd-disagg-${TOPOLOGY} -n ${NAMESPACE} --type=json \
  -p "[{\"op\": \"remove\", \"path\": \"/spec/roles/${ROLE}/spec/leaderWorkerTemplate/workerTemplate/spec/containers/0/env/${ENV}\"}]"
```

## Benchmark

### What Was Compared

Two deployments of the same model, under the same workload, differing only in where the multimodal encode stage runs:

| Arm | llm-d guide | Pods | Router EPP |
| --- | ----------- | ---- | ---------- |
| **EPD Aggregated** | [Multimodal Model Serving](../README.md) | 1 pod runs **E**ncode + **P**refill + **D**ecode | `aggregation-epp` |
| **E/PD** | this guide, [vLLM E/PD profile](#vllm-epd-reference-configuration) | 2 pods: an encode-only pod (vision encoder) plus a prefill+decode pod | `e-disaggregation-epp` |

In the E/PD arm the encode pod runs the vision encoder and sends the embeddings to the prefill+decode pod over NIXL through the [EC Connector](#ec-connector), so image encoding no longer competes with prefill and decode for the same GPUs.

We deliberately chose the **E/PD disaggregation and not E/P/D**. E/P/D would additionally split prefill from decode, and that split has its own substantial effect on TTFT and TPOT (see [P/D Disaggregation](../../pd-disaggregation/README.md)). Comparing EPD against E/PD keeps the prefill+decode stage identical on both sides, so the measured delta isolates encode disaggregation from P/D disaggregation. It does not isolate it from resource cost: E/PD spends an extra pod, and therefore extra accelerators, on the encoder, so these numbers are the latency of each architecture at its own resource budget rather than an equal-cost comparison.

### Test Environment

| Parameter | Value |
| --------- | ----- |
| Model | `Qwen/Qwen3-VL-32B-Instruct` |
| Benchmark tool | `sglang.bench_serving` (`lmsysorg/sglang:v0.5.14`), backend `sglang-oai-chat`, dataset `image` |
| Images per request | 4 random 1080p (1920x1080) JPEGs, about 8.2k vision tokens per request |
| Input text length | 128 random tokens (`--random-input-len`) |
| Output length | 128 tokens requested (`--random-output-len`); runs generated about 65 tokens per request on average |
| Requests per run | 128 |
| Max concurrency | 8 |
| Request rates | 0.2, 0.5, 0.8, 1.0, 2.0 req/s |
| Seed | 0 |


### Results

Mean values per request rate. Lower is better; a negative delta means E/PD is faster.

**End-to-end request latency (ms):**

| Arm | 0.2 req/s | 0.5 req/s | 0.8 req/s | 1.0 req/s | 2.0 req/s |
| --- | --------: | --------: | --------: | --------: | --------: |
| EPD | 3,553 | 5,587 | 9,477 | 9,770 | 9,900 |
| E/PD | 3,636 | 4,913 | 8,124 | 9,009 | 8,949 |
| Delta | +2.3% | -12.1% | -14.3% | -7.8% | -9.6% |

**TTFT, time to first token (ms):**

| Arm | 0.2 req/s | 0.5 req/s | 0.8 req/s | 1.0 req/s | 2.0 req/s |
| --- | --------: | --------: | --------: | --------: | --------: |
| EPD | 1,802 | 2,324 | 3,282 | 3,725 | 3,491 |
| E/PD | 1,986 | 2,228 | 3,203 | 3,715 | 3,655 |
| Delta | +10.2% | -4.2% | -2.4% | -0.2% | +4.7% |

**TPOT, time per output token (ms):**

| Arm | 0.2 req/s | 0.5 req/s | 0.8 req/s | 1.0 req/s | 2.0 req/s |
| --- | --------: | --------: | --------: | --------: | --------: |
| EPD | 38.1 | 73.6 | 118.0 | 115.0 | 121.2 |
| E/PD | 30.0 | 49.8 | 91.5 | 97.2 | 96.5 |
| Delta | -21.2% | -32.4% | -22.4% | -15.5% | -20.3% |

<p float="left">
  <img src="benchmark-results/e2e_comparison.png" width="32%" alt="Mean end-to-end request latency against request rate, EPD versus E/PD" />
  <img src="benchmark-results/ttft_comparison.png" width="32%" alt="Mean time to first token against request rate, EPD versus E/PD" />
  <img src="benchmark-results/tpot_comparison.png" width="32%" alt="Mean time per output token against request rate, EPD versus E/PD" />
</p>


### What the Numbers Show

* **Decode is where encode disaggregation pays.** TPOT is 15-32% lower with E/PD at every request rate: once the vision encoder runs on its own pod, decode steps no longer queue behind image encoding on the same GPUs. End-to-end latency follows TPOT, 8-14% lower from 0.5 req/s upwards.
* **TTFT is roughly a wash** (-4% to +5%). Prefill still cannot start before the embeddings exist and have been transferred, so the first token does not arrive sooner; the extra hop and the NIXL transfer cost about as much as the freed GPU time buys back.
* **Contention is a precondition.** At 0.2 req/s, with a single request in flight and largely idle GPUs, aggregation is slightly ahead (+2.3% E2E, +10.2% TTFT for E/PD): there is no encode/decode contention to remove, so the transfer is pure overhead. This is the quantitative form of the [Best Practices](#best-practices) guidance that encode disaggregation suits workloads with a high multimodal share and expensive encoders.
* **Above about 0.8 req/s both arms saturate** the max concurrency of 8 and their latency curves flatten; the gap that remains is the steady-state difference under load, not a transient.

## Cleanup

To remove the deployed components:

```bash
helm uninstall ${RELEASE_NAME} -n ${NAMESPACE}
kubectl delete -n ${NAMESPACE} -k ${MODEL_SERVER_PATH}
```

If you deployed in Gateway Mode, also remove the Gateway by following [the gateway cleanup guide](../../../docs/infrastructure/gateway/gke.md#cleanup).

## vLLM Architecture

The following request flows apply to the vLLM profiles. The SGLang control and data path is described in the [SGLang XPU Encode + GPU PD profile](./profiles/sglang-xpu-encode-gpu-pd.md#architecture).

### EC Connector

The EC Connector is a high-level architectural interface designed to transfer encoder outputs (such as image, video, or audio embeddings) between a dedicated producer (an Encode Worker) and downstream consumers (Prefill or Decode Workers).
When serving multimodal models, processing the media inputs is highly compute-intensive.
The EC Connector allows vLLM to physically separate the "Encode" phase from other phases.
Once the Encode Worker processes a multimodal item, the EC Connector handles the orchestration of sharing those resulting embedding references across the network, preventing the Prefill or Decode pods from having to recompute the same visual inputs.

This guide uses ECCPU connector. The ECCPU Connector is a distributed transfer mechanism that allows a consumer vLLM instance to efficiently fetch pre-computed encoder outputs from a remote producer instance
using a high-performance NIXL data plane and ZMQ control plane. By sharing these cached outputs across CPU memory-mapped regions, it enables consumer instances to bypass redundant encoding tasks and speed up inference.

The vLLM E/PD and E/P/D profiles use the upstream vLLM `v0.30.0` image (`docker.io/vllm/vllm-openai:v0.30.0`), set `VLLM_USE_V2_MODEL_RUNNER=1` on each vLLM instance that uses the ECCPU Connector (all instances in E/PD, encode and prefill in E/P/D) because the [ECCPU Connector](https://docs.vllm.ai/en/v0.30.0/features/ec_cpu_connector/) requires the V2 model runner, and configure it in P2P NIXL mode (`"ec_enable_nixl": true` and `ec_cpu_bytes`, the size of the shared CPU region).

> [!IMPORTANT]
> The P2P NIXL mode requires vLLM `v0.30.0` or later ([vllm-project/vllm#47941](https://github.com/vllm-project/vllm/pull/47941)). Earlier releases silently ignore `"ec_enable_nixl": true`: requests succeed, but the consumer encodes the media again. See [Confirm the EC Transfer](#3-confirm-the-ec-transfer-vllm-profiles).

### E/PD Request Flow

```text
Client -> Envoy -> EPP -> Decode Worker Sidecar
                              |
                              +-> Encode Worker (multimodal content)
                              |       |
                              |       | === EC_Connector ===
                              |       |  ZMQ (Control): XferReq / XferAck
                              |       |  NIXL (Data): Direct memory write
                              |       |  v (embedding references)
                              +-> Decode Worker (prefill + decode locally)
                              |
                              v
                          Response -> Client
```

1. Client sends a multimodal inference request via the OpenAI API
2. EPP's `disagg-profile-handler` selects a decode pod, then the encode decider detects multimodal content and selects an encode pod
3. Request lands on the Decode Worker's sidecar, which sends encoding work to the selected Encode Worker via the `x-encoder-hosts-ports` header
4. Encode Worker processes multimodal content and returns encoding metadata (embedding references)
5. Decode Worker reads embeddings via EC_Connector and runs prefill + decode locally

The ECCPU Connector is a distributed transfer mechanism that allows a consumer vLLM instance to efficiently fetch pre-computed encoder outputs from a remote producer instance using a high-performance NIXL data plane and ZMQ control plane.
By sharing these cached outputs across CPU memory-mapped regions, it enables consumer instances to bypass redundant encoding tasks and speed up inference.

### E/P/D Request Flow

```text
Client -> Envoy -> EPP -> Decode Worker Sidecar
                              |
                              +-> Encode Worker (multimodal content)
                              |       |
                              |       | === EC_Connector ===
                              |       |  ZMQ (Control): XferReq / XferAck
                              |       |  NIXL (Data): Direct memory write
                              |       |  v (embedding references)
                              +-> Prefill Worker (reads embeddings, runs prefill)
                              |       |
                              |       v (KV cache transfer)
                              +-> Decode Worker (decode only)
                              |
                              v
                          Response -> Client
```

1. Client sends a multimodal inference request via the OpenAI API
2. EPP's `disagg-profile-handler` runs all three stages: selects decode pod, encode pod (if multimodal), and prefill pod (if disaggregation is beneficial)
3. Sidecar sends multimodal content to Encode Worker
4. Encode Worker returns embedding references
5. Sidecar sends prefill request (with embedding metadata) to Prefill Worker
6. Prefill Worker reads embeddings via EC_Connector, runs prefill, returns KV parameters
7. Decode Worker reads KV cache from Prefill Worker and runs decode

### AMD E/PD and E/P/D over MoRI-IO

On AMD Instinct MI355X (`ACCELERATOR=amd`), the `moriio/base` overlays use MoRI-IO RDMA instead of NIXL. For E/PD that is the embeddings hop (Encode to PD pod), configured with `"ec_transport": "moriio"` in the ECCPU Connector. For E/P/D it is both transfers: the embeddings hop (Encode to Prefill) the same way, and the KV hop (Prefill to Decode) with the `MoRIIOConnector` in WRITE mode and the routing sidecar in serial dispatch (`--moriio-write-mode`, no `--moriio-parallel-dispatch`). The AMD aggregation overlay is described in the main guide README.

| Topology | Layout | Notes |
| --- | --- | --- |
| E/PD | 2 Encode + 8 PD (TP=2, 20 GPUs) | |
| E/P/D | 2 Encode + 6 Prefill + 2 Decode (TP=2, 20 GPUs) | KV cache capped at 100 GB per pod |

On AMD, set `ACCELERATOR=amd` in the common environment and `INFRA_PROVIDER=moriio/base` in the profile block. The helm commands above then layer `router/vllm/amd.${TOPOLOGY}-disaggregation.values.yaml` (the router calibration measured on MI355X) over the shared values, and `MODEL_SERVER_PATH` points at `modelserver/amd/vllm/${TOPOLOGY}/moriio/base`. The `gpu` router files are empty.

Requirements:

* **vLLM image.** Both `moriio/base` overlays use the `amd-vllm/beta` image component, a vLLM ROCm nightly that includes the embeddings transport (`ec_transport=moriio`, [vllm-project/vllm#63674](https://github.com/vllm-project/vllm/pull/63674)) and a MoRI build that registers the KV cache as a single region. An image without `ec_transport=moriio` ignores the setting and moves the embeddings over NIXL.
* **A 40 GiB host buffer in huge pages.** Each Encode, PD and Prefill pod keeps its embeddings in a 40 GiB host-memory buffer (`ec_cpu_bytes`) in the host's `/dev/shm`, mounted into the pod with `hostPath`. The buffer must be backed by 2 MiB huge pages so that it can be registered for RDMA in one piece, so every node that runs these pods must mount `/dev/shm` with `huge=within_size`:

  ```bash
  # /etc/fstab on each GPU node (apply without a reboot: mount -o remount,huge=within_size /dev/shm)
  tmpfs  /dev/shm  tmpfs  rw,nosuid,nodev,size=50%,mode=1777,huge=within_size  0  0
  ```

  The buffer counts toward the pod's memory limit, which the overlays size for it. A pod killed without a clean shutdown leaves its `vllm_ec_*.mmap` file in the host's `/dev/shm`; remove such files by hand.
* **RDMA NICs.** The overlays do not attach RDMA NICs, because the resource and network attachment names depend on the cluster. Give every pod one RDMA NIC per GPU, the `IPC_LOCK` capability (RDMA pins memory) and `hostIPC: true`, and set the MoRI-IO variables your fabric needs, such as `MORI_IB_GID_INDEX` (the RoCE GID index) and `MORI_ENABLE_DMABUF_REG`.
* **Prefill concurrency (E/P/D).** The Prefill pods cap concurrent sequences with `--max-num-seqs=32`.
* **Serial dispatch (E/P/D).** The sidecar's KV-wait timer starts at dispatch, so with parallel dispatch time queued at Prefill counts against it; the overlay uses serial dispatch.

[Confirm the EC Transfer](#3-confirm-the-ec-transfer-vllm-profiles) works on this profile as written (`EC_CONSUMER_ROLE=prefill`): the `EC consumer: NIXL xfer complete` line it greps for comes from the connector's shared scheduler code, so it also appears when MoRI-IO moves the data.

## References

* [llm-d Router Disaggregation Docs](https://github.com/llm-d/llm-d-router/blob/main/docs/disaggregation.md)
* [vLLM: Disaggregated Encoder](https://docs.vllm.ai/en/latest/features/disagg_encoder/)
* [vLLM: Disaggregated Prefill](https://docs.vllm.ai/en/latest/features/disagg_prefill/)
* [vLLM: Encoder Disaggregation for Scalable Multimodal Model Serving](https://vllm.ai/blog/vllm-epd)
