# Blue-Green Update

The goal of this guide is to show you how to perform incremental roll out operations,
which gradually deploy new versions of your inference infrastructure.
You can update InferencePool with minimal service disruption.
This page also provides guidance on traffic splitting and rollbacks to help ensure reliable deployments for Blue-Green updates.

Blue-Green update is a powerful technique for performing various infrastructure and model updates with minimal disruption and built-in rollback capabilities.
This method allows you to introduce changes incrementally, monitor their impact, and revert to the previous state if necessary.

> [!IMPORTANT]
> This guide applies to llm-d router gateway mode only. For standalone mode, use rolling updates or adapter rollouts.

## Use Cases

Use Cases for InferencePool Rollout:

- Node (compute, accelerator) update roll out
- Base model roll out
- Model server framework rollout

### Node (compute, accelerator) update roll out

Node update roll outs safely migrate inference workloads to new node hardware or accelerator configurations.
This process happens in a controlled manner without interrupting model service.
Use node update roll outs to minimize service disruption during hardware upgrades, driver updates, or security issue resolution.

### Base model roll out

Base model updates roll out in phases to a new base LLM, retaining compatibility with existing LoRA adapters.
You can use base model update roll outs to upgrade to improved model architectures or to address model-specific issues.

### Model server framework rollout

Model server framework rollouts enable the seamless deployment of new versions or entirely different serving frameworks,
like updating from an older vLLM version to a newer one, or even migrating from a custom serving solution to a managed one.
This type of rollout is critical for introducing performance enhancements, new features, or security patches within the serving layer itself,
without requiring changes to the underlying base models or application logic. By incrementally rolling out framework updates,
teams can ensure stability and performance, quickly identifying and reverting any regressions before they impact the entire inference workload.

## How to do InferencePool rollout

1. **Deploy new infrastructure**: Create a new InferencePool configured with the new node (compute/accelerator) / model server / base model that you chose.
1. **Optionally mirror traffic**: Copy a share of live requests to the new InferencePool to validate it before it serves clients.
1. **Configure traffic splitting**: Use an HTTPRoute to split traffic between the existing InferencePool and the new InferencePool. The `backendRefs.weight` field controls the traffic percentage allocated to each pool.
1. **Preserve rollback capability**: Retain the original nodes and InferencePool during the roll out to facilitate a rollback if necessary.

Before increasing the candidate's traffic share or deleting the old pool, follow the [rollout observability and troubleshooting checklist](./README.md#observability--troubleshooting) to compare errors, latency, and serving capacity for both pools.

## Example

This example moves traffic between two NVIDIA GPU vLLM deployments serving `Qwen/Qwen3-32B`.
Both must be able to serve the same client requests throughout the rollout.

### Prerequisites

- Follow the [Optimized Baseline prerequisites](../optimized-baseline/README.md#prerequisites) and run the example commands from the repository root. The default model server needs four GPUs per deployment. Allow capacity for both deployments to run at the same time.
- Set up a [compatible Gateway](../../docs/infrastructure/gateway/README.md) named `llm-d-inference-gateway` with an HTTP listener in `${NAMESPACE}`. The Gateway implementation must support weighted `InferencePool` backends in a single `HTTPRoute` rule.
  For Istio, use 1.29.9 or later in the 1.29 series, 1.30.6 or later in the 1.30 series, or 1.31.2 or later.
  [Earlier releases](https://github.com/istio/istio/issues/61594) can use only the green pool’s endpoint picker
  during the 90/10 split, causing even blue traffic to fail if green has no ready endpoints.
- Manage the traffic `HTTPRoute` independently of the two router Helm releases. An `HTTPRoute` created with `httpRoute.create=true` is part of that Helm release and is deleted when the release is uninstalled.

For an existing deployment, use the names and selectors of your actual resources. If the current
`HTTPRoute` is managed independently of the router releases, update the relevant rule in that
route's source of truth and preserve its other settings. Use `helm get manifest` to check whether
the blue release contains the route. If it does, move route ownership out of the blue router
release before following this procedure. Disabling
`httpRoute.create` on that release or uninstalling it while it still owns a live route removes the
route.

### Start with the blue pool

For a new demonstration, use a fresh namespace. Install the blue router without a chart-managed
route and deploy its model servers. The Helm release and its `InferencePool` are both named `optimized-baseline`.

```bash
helm install optimized-baseline "${ROUTER_GATEWAY_CHART}" \
  --namespace "${NAMESPACE}" --version "${ROUTER_CHART_VERSION}" \
  -f guides/recipes/router/base.values.yaml \
  -f guides/optimized-baseline/router/optimized-baseline.values.yaml \
  --set provider.name=none --set httpRoute.create=false --wait

kubectl apply -n "${NAMESPACE}" -k guides/optimized-baseline/modelserver/gpu/vllm/base
kubectl rollout status -n "${NAMESPACE}" deployment/optimized-baseline-nvidia-gpu-vllm-decode --timeout=30m
```

Apply an independent route to send all initial traffic to blue.

```bash
kubectl apply -n "${NAMESPACE}" -f - <<'EOF'
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: llm-route
spec:
  parentRefs:
    - group: gateway.networking.k8s.io
      kind: Gateway
      name: llm-d-inference-gateway
  rules:
    - matches:
        - path:
            type: PathPrefix
            value: /
      backendRefs:
        - group: inference.networking.k8s.io
          kind: InferencePool
          name: optimized-baseline
          weight: 100
EOF
```

Check the route status after each change.

```bash
kubectl get httproute llm-route -n "${NAMESPACE}" -o yaml
```

Wait for `Accepted=True` and `ResolvedRefs=True` on the intended Gateway parent, with
`observedGeneration` matching the route's `metadata.generation`. Send a request to confirm the
route works before you deploy the green pool.

```bash
IP=$(kubectl get gateway llm-d-inference-gateway -n "${NAMESPACE}" -o jsonpath='{.status.addresses[0].value}')

curl -fsS "http://${IP}/v1/completions" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "Qwen/Qwen3-32B",
    "prompt": "Write one sentence about San Francisco.",
    "max_tokens": 40
  }'
```

### Deploy new infrastructure

Install a separate Helm release for the green pool. Set a unique selector so each pool only
discovers its own model servers. Keep `httpRoute.create=false` so both pools can use `llm-route`.

```bash
helm install optimized-baseline-green "${ROUTER_GATEWAY_CHART}" \
  --namespace "${NAMESPACE}" --version "${ROUTER_CHART_VERSION}" \
  -f guides/recipes/router/base.values.yaml \
  -f guides/optimized-baseline/router/optimized-baseline.values.yaml \
  --set provider.name=none --set httpRoute.create=false \
  --set-string 'router.modelServers.matchLabels.llm-d\.ai/guide=optimized-baseline-green' \
  --wait
```

Deploy the candidate model servers with distinct Deployment names and the matching green pod
label. The following overlay uses the same model server with a separate name and selector.

```bash
GREEN_MODEL_DIR=$(mktemp -d guides/optimized-baseline/modelserver/gpu/vllm/rollout-green.XXXXXX)

cat > "${GREEN_MODEL_DIR}/kustomization.yaml" <<'EOF'
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - ../base
namePrefix: green-
labels:
  - pairs:
      llm-d.ai/guide: optimized-baseline-green
    includeSelectors: true
    includeTemplates: true
EOF

kubectl apply -n "${NAMESPACE}" -k "${GREEN_MODEL_DIR}"
kubectl rollout status -n "${NAMESPACE}" deployment/green-optimized-baseline-nvidia-gpu-vllm-decode --timeout=30m
```

### Optional: mirror traffic first

If the Gateway supports `HTTPRouteRequestPercentageMirror` with `InferencePool` targets, edit
`llm-route` and add the mirroring filter to the rule that sends requests to blue.

```yaml
filters:
  - type: RequestMirror
    requestMirror:
      backendRef:
        group: inference.networking.k8s.io
        kind: InferencePool
        name: optimized-baseline-green
      percent: 10
```

The mirrored requests consume capacity in the green pool. Clients receive the blue pool's
responses. Confirm the green pool is receiving requests through its logs and metrics, then remove
the mirroring filter before splitting live traffic.

### Direct traffic to the new inference pool

Edit the route that currently sends requests to blue.

```bash
kubectl edit httproute llm-route -n "${NAMESPACE}"
```

Give green a weight of 10 and blue a weight of 90 in the rule's `backendRefs`.

```yaml
backendRefs:
  - group: inference.networking.k8s.io
    kind: InferencePool
    name: optimized-baseline
    weight: 90
  - group: inference.networking.k8s.io
    kind: InferencePool
    name: optimized-baseline-green
    weight: 10
```

Check the route conditions again and repeat the test request. Use the
[rollout observability and troubleshooting checklist](./README.md#observability--troubleshooting)
to check traffic, errors, latency, and capacity for both pools before increasing green's weight.
To roll back while blue is still available, restore the blue-only `backendRefs` and verify the
route and request again.

### Finish the rollout

Replace the same rule's `backendRefs` with a single reference to green.

```yaml
backendRefs:
  - group: inference.networking.k8s.io
    kind: InferencePool
    name: optimized-baseline-green
    weight: 100
```

Confirm both route conditions for the new generation, send a successful test request, and wait
for the blue pool to finish in-flight requests. When the rollback window ends, remove the blue router
release. The independent `llm-route` continues to route requests to the green pool.

```bash
helm uninstall optimized-baseline -n "${NAMESPACE}"
```
