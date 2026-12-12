# Batch Gateway

[Batch Gateway](https://github.com/llm-d/llm-d-batch-gateway) provides an OpenAI-compatible Batch API for submitting, tracking, and managing large-scale batch inference jobs. In this guide the Batch Processor queues every inference request on [llm-d-async](https://github.com/llm-d/llm-d-async), which dispatches it to the llm-d Router.

```text
Tier: 3 (Validated)
Reference environment: GKE, llm-d-inference-sim serving Qwen/Qwen3-32B
(ACCELERATOR_TYPE=sim), Batch Gateway 1.1.0, llm-d-async v1.1.0, with the demo
PostgreSQL, Redis and S3 services from this guide.
Gaps to Tier 4: no benchmark workload has been run against this guide.
```

See [Guides: Definition and Policy](../../GUIDES-POLICY.md) for what the tiers mean.

## Overview

### When to Pick This Path

- You have **offline inference workloads** (such as evaluations, embeddings, dataset processing) that don't need real-time responses.
- You want to **utilize idle accelerator capacity** for batch work while protecting interactive traffic from interference.
- Your clients expect an **OpenAI-compatible Batch API** (`/v1/batches`, `/v1/files`) for job submission, tracking and management.
- You need **multi-tenant isolation**: each tenant's jobs, files, and results are separated.

For queue-based dispatch of individual requests through llm-d-async, see the [Asynchronous Processing](../asynchronous-processing/README.md) guide. For components, data flow, and the processing pipeline, see the [Batch Gateway Architecture](../../../docs/architecture/batch/batch-gateway.md).

### Key Features

- **Process large-scale batch jobs**: Accept up to 50,000 JSONL request lines per input file by default. Set `apiserver.config.fileAPI.maxLineCount` to change the limit.
- **Provide an OpenAI-compatible Batch API**: Full schema parity with OpenAI's `/v1/batches` and `/v1/files` endpoints.
- **Gate batch traffic on serving load**: llm-d-async holds queued requests behind its [dispatch gates](https://github.com/llm-d/llm-d-async/blob/main/docs/dispatch-gates.md), so batch work uses capacity that interactive traffic leaves idle.
- **Multi-tenant isolation**: Jobs, files, and results are scoped to a tenant identified by a trusted request header.

## What You Get

```text
client -> Batch Gateway API server -> PostgreSQL (jobs, files, job queue)
                                   -> S3 (input and output files)
          Batch Processor -> Redis request queue -> llm-d-async -> llm-d Router -> model server
          Batch Processor <- Redis result queue  <- llm-d-async
```

| Component | Deployed from | Role |
| --------- | ------------- | ---- |
| Model server | [optimized-baseline](../../optimized-baseline/README.md) overlay | Serves `Qwen/Qwen3-32B` on GPUs, or `llm-d-inference-sim` with `ACCELERATOR_TYPE=sim` |
| llm-d Router | `llm-d-router-standalone` chart | Schedules each request onto a model server |
| llm-d-async | `llm-d-async` chart | Reads the request queue, dispatches to the router, writes results back |
| Batch Gateway | `batch-gateway` chart | API server, Batch Processor and garbage collector |
| PostgreSQL, Redis, S3 | [`manifests/demo-services`](./manifests/demo-services) | Job metadata, async queues and file storage |

The demo services are single replicas without persistence. They make the guide run on any cluster, and they are not for production: see [Production storage](#production-storage).

## Prerequisites

1. **Kubernetes and Helm**: A cluster that meets the requirements of the [optimized baseline](../../optimized-baseline/README.md) for your accelerator, and Helm 3.0 or later. `ACCELERATOR_TYPE=sim` needs no accelerator.
2. **Client tools**: `kubectl`, `curl` and `jq`.

### Get the guide

<!-- guide:prerequisites.clone start -->
<!-- llm-d-cicd:skip start -->
```bash
export BRANCH=main
git clone https://github.com/llm-d/llm-d.git && cd llm-d && git checkout ${BRANCH}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:prerequisites.clone end -->

### Set the environment

<!-- guide:env.static start -->
```bash
export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))
export BG=${REPO_ROOT}/guides/batch-serving/batch-gateway
export NAMESPACE=llm-d-batch-gateway
export BATCH_GATEWAY_VERSION=1.1.0 # llm-d-batch-gateway chart release
export ASYNC_VERSION=v1.1.0 # llm-d-async chart release
export ACCELERATOR_TYPE=gpu # options: gpu, sim; optimized-baseline model server overlay; sim needs no GPU or HF token
export INFRA_PROVIDER=base # options: base, gke; model server overlay variant
export ACCELERATOR_VALUES=
export MODEL=Qwen/Qwen3-32B # served model name (goes in each request's body.model)
```
<!-- llm-d-cicd:skip start -->
```bash
export HF_TOKEN=HF_TOKEN_PLACEHOLDER
```
<!-- llm-d-cicd:skip end -->
<!-- guide:env.static end -->

<!-- guide:env.source start -->
```bash
source ${REPO_ROOT}/guides/env.sh
```
<!-- guide:env.source end -->

### Create the namespace

<!-- guide:prerequisites.namespace start -->
```bash
kubectl create namespace ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -
```
<!-- guide:prerequisites.namespace end -->

### Install the InferencePool CRDs

<!-- guide:prerequisites.crds start -->
```bash
# GAIE_URL is automatically calculated from GAIE_VERSION at ${REPO_ROOT}/guides/env.sh
kubectl apply -f https://github.com/kubernetes-sigs/gateway-api-inference-extension/${GAIE_URL}/v1-manifests.yaml
```
<!-- guide:prerequisites.crds end -->

### Create the Hugging Face token Secret

Skip this step with `ACCELERATOR_TYPE=sim`.

<!-- guide:prerequisites.hf_token start -->
<!-- llm-d-cicd:skip start -->
```bash
# only when ACCELERATOR_TYPE=gpu:
kubectl create secret generic llm-d-hf-token \
  --from-literal="HF_TOKEN=${HF_TOKEN}" \
  --namespace "${NAMESPACE}" \
  --dry-run=client -o yaml | kubectl apply -f -
```
<!-- llm-d-cicd:skip end -->
<!-- guide:prerequisites.hf_token end -->

### Tenant identity and authentication

By default, the API server requires the `X-MaaS-Username` tenant header and the `X-Gateway-Token` proxy token, and returns `401` when either is missing or invalid. The API server does not authenticate end-user credentials; production deployments need a trusted authentication proxy to set both headers. The proxy token is the `apiserver-proxy-token` key in the Secret named by `global.secretName`.

This guide's [`values/batch-gateway.yaml`](./values/batch-gateway.yaml) enables `apiserver.config.allowAnonymousTenant`, so requests without a tenant header use the `default` tenant and the proxy-token check is disabled. Never enable this field in production. See the component's [security guide](https://github.com/llm-d/llm-d-batch-gateway/blob/main/docs/guides/security.md).

For a production deployment with authentication, authorization, and TLS, follow the component's [Kubernetes deployment guide](https://github.com/llm-d/llm-d-batch-gateway/blob/main/docs/guides/deploy-k8s.md) (Istio + Kuadrant + cert-manager).

## Deploy

### 1. Deploy the model server

The model server comes from the optimized baseline. Its overlays serve `Qwen/Qwen3-32B` on NVIDIA GPUs (`ACCELERATOR_TYPE=gpu`) or with `llm-d-inference-sim` (`ACCELERATOR_TYPE=sim`).

<!-- guide:deploy.modelserver start -->
```bash
kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/optimized-baseline/modelserver/${ACCELERATOR_TYPE}/vllm/${INFRA_PROVIDER}
```
<!-- guide:deploy.modelserver end -->

### 2. Deploy the llm-d Router

<!-- guide:deploy.accelerator_values start -->
```bash
# only when ACCELERATOR_TYPE=sim:
export ACCELERATOR_VALUES="-f ${REPO_ROOT}/guides/optimized-baseline/router/sim.values.yaml"
```
<!-- guide:deploy.accelerator_values end -->

<!-- guide:deploy.router start -->
```bash
helm upgrade --install llm-d-router \
  ${ROUTER_STANDALONE_CHART} \
  -f ${REPO_ROOT}/guides/recipes/router/base.values.yaml \
  -f ${REPO_ROOT}/guides/optimized-baseline/router/optimized-baseline.values.yaml \
  ${ACCELERATOR_VALUES} \
  -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
```
<!-- guide:deploy.router end -->

The release name `llm-d-router` is fixed: llm-d-async reaches the router at its Service, `llm-d-router-epp`.

### 3. Deploy PostgreSQL, Redis and S3

<!-- guide:deploy.services start -->
```bash
kubectl apply -n ${NAMESPACE} -k ${BG}/manifests/demo-services
kubectl -n ${NAMESPACE} rollout status deploy/postgres deploy/redis deploy/s3 --timeout=300s
```
<!-- guide:deploy.services end -->

### 4. Create the Batch Gateway Secret

Batch Gateway and llm-d-async read their connection settings from one Secret. The keys are fixed: `postgresql-url`, `redis-url` and `s3-secret-access-key`.

<!-- guide:deploy.secrets start -->
```bash
kubectl create secret generic batch-gateway-secrets -n ${NAMESPACE} \
  --from-literal=postgresql-url="postgresql://batchgateway:batchgateway@postgres:5432/batchgateway" \
  --from-literal=redis-url="redis://redis:6379/0" \
  --from-literal=s3-secret-access-key="batchgateway" \
  --dry-run=client -o yaml | kubectl apply -f -
```
<!-- guide:deploy.secrets end -->

### 5. Deploy llm-d-async

[`values/llm-d-async.yaml`](./values/llm-d-async.yaml) configures one Redis sorted-set queue, `batch-gateway:qwen3-32b:requests`, in front of the router.

<!-- guide:deploy.async start -->
```bash
helm upgrade --install llm-d-async \
  oci://ghcr.io/llm-d/charts/llm-d-async \
  -f ${BG}/values/llm-d-async.yaml \
  -n ${NAMESPACE} --version ${ASYNC_VERSION}
```
<!-- guide:deploy.async end -->

### 6. Deploy Batch Gateway

[`values/batch-gateway.yaml`](./values/batch-gateway.yaml) sets `processor.config.dispatchMode: async` and maps the model to that queue:

```yaml
processor:
  config:
    dispatchMode: async
    asyncDispatch:
      transport: redis-sortedset
      models:
        "Qwen/Qwen3-32B":
          inferencePoolName: llm-d-router
          requestQueueName: "batch-gateway:qwen3-32b:requests"
          resultQueueName: "batch-gateway:qwen3-32b:results"
```

<!-- guide:deploy.batch_gateway start -->
```bash
helm upgrade --install batch-gateway \
  oci://ghcr.io/llm-d/charts/batch-gateway \
  -f ${BG}/values/batch-gateway.yaml \
  -n ${NAMESPACE} --version ${BATCH_GATEWAY_VERSION}
```
<!-- guide:deploy.batch_gateway end -->

## Verify

Wait for the pods:

<!-- guide:verify.tests.pods start -->
```bash
kubectl -n ${NAMESPACE} rollout status deploy/llm-d-async deploy/batch-gateway-apiserver --timeout=300s
kubectl -n ${NAMESPACE} rollout status statefulset/batch-gateway-processor --timeout=300s
kubectl get pods -n ${NAMESPACE}
```
<!-- guide:verify.tests.pods end -->

Upload an input file, create a batch, wait for it, and read the results:

<!-- guide:verify.tests.batch start -->
```bash
kubectl port-forward --address 127.0.0.1 -n ${NAMESPACE} svc/batch-gateway-apiserver 8000:8000 &
PF_PID=$!
sleep 3
kill -0 ${PF_PID}

# Two requests, one per line
for i in 1 2; do
  echo "{\"custom_id\": \"req-${i}\", \"method\": \"POST\", \"url\": \"/v1/chat/completions\", \"body\": {\"model\": \"${MODEL}\", \"messages\": [{\"role\": \"user\", \"content\": \"What is llm-d?\"}], \"max_tokens\": 32}}"
done > /tmp/batch-input.jsonl

FILE_ID=$(curl -sS -X POST 127.0.0.1:8000/v1/files \
  -F purpose=batch -F file=@/tmp/batch-input.jsonl | jq -r .id)

BATCH_ID=$(curl -sS -X POST 127.0.0.1:8000/v1/batches -H 'Content-Type: application/json' \
  -d "{\"input_file_id\": \"${FILE_ID}\", \"endpoint\": \"/v1/chat/completions\", \"completion_window\": \"24h\"}" | jq -r .id)

# Poll until the batch reaches a terminal status
for i in $(seq 1 60); do
  STATUS=$(curl -sS 127.0.0.1:8000/v1/batches/${BATCH_ID} | jq -r .status)
  echo "batch ${BATCH_ID}: ${STATUS}"
  case "${STATUS}" in completed|failed|expired|cancelled) break ;; esac
  sleep 5
done

# Prints the counts, and fails unless both requests completed
curl -sS 127.0.0.1:8000/v1/batches/${BATCH_ID} \
  | jq -e '{status, request_counts} | select(.status == "completed" and .request_counts.completed == 2)'
# -> "status": "completed", "request_counts": {"total": 2, "completed": 2, "failed": 0}

OUTPUT_FILE_ID=$(curl -sS 127.0.0.1:8000/v1/batches/${BATCH_ID} | jq -r .output_file_id)
curl -sS 127.0.0.1:8000/v1/files/${OUTPUT_FILE_ID}/content | jq -c '{custom_id, status: .response.status_code}'

kill ${PF_PID:-} 2>/dev/null || true
```
<!-- guide:verify.tests.batch end -->

Each input line is one request in the [OpenAI Batch API format](https://platform.openai.com/docs/api-reference/batch). Batch status can be `validating`, `in_progress`, `cancelling`, `finalizing`, `completed`, `failed`, `expired`, or `cancelled`. `cancelling` is non-terminal; poll until `cancelled`.

## Tuning

### Serve more models

Add one entry per model under `processor.config.asyncDispatch.models` and one queue per entry under `ap.transportConfig.queues`. `requestQueueName` must equal the queue's `queue_name`, and `igw_base_url` names the router that serves the model. Each request carries its own path and the result queue of the processor that submitted it, so one queue serves chat completions, completions and embeddings.

### Gate dispatch on serving load

Dispatch gates (`gate_type` and `gate_params`) belong to the llm-d-async queue, not to the Batch Gateway chart. See the component chart's [async transport guide](https://github.com/llm-d/llm-d-batch-gateway/blob/main/charts/batch-gateway/README.md#async-inference-queue-transport) and the llm-d-async [dispatch gate reference](https://github.com/llm-d/llm-d-async/blob/main/docs/dispatch-gates.md).

### Media endpoints

Audio transcription, audio translation, and image-edit batches need `global.extraEndpoints` and an llm-d-async request transform. See the component chart's [media endpoint guide](https://github.com/llm-d/llm-d-batch-gateway/blob/main/charts/batch-gateway/README.md#media-endpoints).

### Production storage

| Function | Demo | Production |
| -------- | ---- | ---------- |
| Job and file metadata, job queue, events | `postgres` Deployment | PostgreSQL 12 or later; set `postgresql-url` in the Secret |
| Async request and result queues | `redis` Deployment | Redis 6 or Valkey 8; set `redis-url` in the Secret |
| Input and output files | `s3` Deployment (SeaweedFS) | S3-compatible storage, GCS, or a `ReadWriteMany` PVC; set `global.fileClient` |

Native GCS uses Application Default Credentials; see the component's [GCS storage guide](https://github.com/llm-d/llm-d-batch-gateway/blob/main/docs/guides/gcs-storage.md).

## Enable Monitoring

Optional. Requires Prometheus and Grafana; see [Observability Setup](../../../docs/operations/observability/setup.md).

1. Enable metrics scraping in the chart, so Prometheus discovers the three components:

   ```bash
   helm upgrade batch-gateway oci://ghcr.io/llm-d/charts/batch-gateway \
     --version ${BATCH_GATEWAY_VERSION} \
     -n ${NAMESPACE} --reuse-values \
     --set processor.podMonitor.enabled=true \
     --set gc.podMonitor.enabled=true \
     --set apiserver.serviceMonitor.enabled=true
   ```

   > [!NOTE]
   > This step still uses the component chart's own `PodMonitor`/`ServiceMonitor` templates. Per [llm-d#1983](https://github.com/llm-d/llm-d/issues/1983) these scrape manifests should eventually live in this repo as standalone recipes; the target path is still being settled, so this guide uses the chart flags in the meantime. The alerts and dashboards below are already served from this repo.

2. Apply the alerting rules:

   ```bash
   kubectl apply -n ${NAMESPACE} -f ${REPO_ROOT}/guides/recipes/observability/alerts/batch-gateway-alerting-rules.yaml
   ```

   These are scoped to `namespace="batch-gateway"`. Edit the matchers to your `${NAMESPACE}` first; see [Alerting](../../../docs/operations/observability/alerting.md#batch-gateway-batch-gatewayrules).

3. Load the dashboards:

   ```bash
   ${REPO_ROOT}/guides/recipes/observability/load-llm-d-dashboards.sh
   ```

   This loads every llm-d dashboard, including `llm-d-batch-gateway-apiserver`, `-processor`, and `-gc`. Select your namespace with each dashboard's `namespace` variable.

4. Verify:

   ```bash
   kubectl get podmonitors,servicemonitors,prometheusrules -n ${NAMESPACE}
   ```

For what the metrics mean and how to query them, see the [Batch Gateway metric reference](../../../docs/operations/observability/batch-gateway-metrics.md).

## Cleanup

<!-- guide:cleanup start -->
```bash
helm uninstall batch-gateway -n ${NAMESPACE}
helm uninstall llm-d-async -n ${NAMESPACE}
kubectl delete secret batch-gateway-secrets -n ${NAMESPACE}
kubectl delete -n ${NAMESPACE} -k ${BG}/manifests/demo-services
helm uninstall llm-d-router -n ${NAMESPACE}
kubectl delete -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/optimized-baseline/modelserver/${ACCELERATOR_TYPE}/vllm/${INFRA_PROVIDER}
```
<!-- llm-d-cicd:skip start -->
```bash
kubectl delete namespace ${NAMESPACE}
```
<!-- llm-d-cicd:skip end -->
<!-- guide:cleanup end -->

## Related

- [Batch Gateway Repository](https://github.com/llm-d/llm-d-batch-gateway): source code, Helm chart, and detailed documentation.
- [Asynchronous Processing](../asynchronous-processing/README.md): queue-based asynchronous inference for individual requests (complementary to Batch Gateway's job-oriented API).
