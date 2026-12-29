# Track Cost per AI Agent

[Track Inference Cost](./inference-cost.md) gives the cost of each model. This page splits that cost across the AI agents that call the model, when the agents run as [Agent Substrate](https://github.com/agent-substrate/substrate) actors behind [Envoy AI Gateway](https://aigateway.envoyproxy.io/). Each agent is named by a JWT that Agent Substrate signs for it and the gateway verifies, never by a header the agent sets itself.

A header that the caller sets, such as `x-llm-d-inference-fairness-id`, suits fairness and per-session views ([Use Grafana Dashboards](./dashboards.md)), but any agent can set it to another agent's value, so it cannot carry cost.

The result is a PromQL query that answers, for any time window: how many tokens each agent used, and what share of the model's infrastructure cost that is.

## How it works

1. **Agent Substrate signs a token for the agent.** Each actor has an `EgressPolicy`. On calls to the model gateway, Substrate's egress gateway replaces the `Authorization` header with a short-lived JWT for that actor ([Actor JWTs](https://github.com/agent-substrate/substrate/blob/v1.0.1/docs/guides/actor-jwts.md)). The token's `actor.ate.dev` claim holds the actor's `atespace`, `actorName` and `actorUID`.
2. **The gateway verifies the token and copies the identity into headers.** An Envoy Gateway `SecurityPolicy` checks the JWT against Agent Substrate's key set and copies the verified claims into `x-ate-*` request headers. A Lua filter admits only an actor's own token.
3. **The gateway counts each call's tokens, labelled by agent.** Envoy AI Gateway records `gen_ai.client.token.usage` for every call. `controller.metricsRequestHeaderAttributes` turns the `x-ate-*` headers into metric attributes, so each series carries the agent's identity.
4. **The inference cost recipe prices the model.** [Track Inference Cost](./inference-cost.md) publishes `llm_total_hourly_cost` per model.
5. **PromQL joins the two.** An agent's cost for a window is its share of the model's tokens in that window times the model's cost for the window. The denominator is vLLM's own token counters.

## Prerequisites

| Component | Version |
| --- | --- |
| Agent Substrate | v1.0.1, on a cluster that meets its requirements |
| Envoy Gateway | v1.10.0 or later (`claimToHeaders[].claimPath` first appears in v1.10, newer than the version in [Envoy AI Gateway](../../infrastructure/gateway/envoy-ai-gateway.md)) |
| Envoy AI Gateway | v1.3.0 |
| llm-d inference cost recipe | as in [Inference Cost Tracking](../../../guides/recipes/observability/inferencecost/README.md) |
| Prometheus | as in [Set Up the Monitoring Stack](./setup.md), selecting `PodMonitor` resources |

Each model is served under one name everywhere: vLLM's `--served-model-name`, the `llm-d.ai/model` pod label the recipe joins on, and the `model` field of the calls. The gateway's `gen_ai_response_model` label is the name vLLM answers with, and the queries in [Query cost per agent](#query-cost-per-agent) join on it.

The names on this page (`agent-gateway`, `model-gateway`, `https://model-gateway.example`, `vllm-qwen3-8b` in `llm-d`) are examples. Replace them with your own.

## Step 1: Install the inference cost recipe

Install [Inference Cost Tracking](../../../guides/recipes/observability/inferencecost/README.md) and check that `llm_total_hourly_cost` appears for your model.

## Step 2: Give each agent its own token on model calls

Agent Substrate v1.0.1 has one `EgressPolicy` per actor. This rule lets the agent reach the model gateway and replaces the `Authorization` header with the actor's own JWT. Save it as `egress-policy.yaml`:

```yaml
rules:
  - http:
      hostnames:
        - model-gateway.envoy-gateway-system.svc.cluster.local
      effects:
        replaceHeaders:
          - header: Authorization
            prefix: "Bearer "
            actorJwt:
              audiences:
                - https://model-gateway.example
              expirationSeconds: 300
```

With `AGENT` and `ATESPACE` set to the actor's name and atespace:

```bash
kubectl ate create egress-policy "${AGENT}" -a "${ATESPACE}" -f egress-policy.yaml
```

- The egress gateway replaces the header only when the request carries one, so the agent sends a placeholder `Authorization` header. Whatever value it sends is overwritten.
- 300 seconds is the shortest lifetime Agent Substrate allows.

## Step 3: Install the gateway

Install Envoy Gateway and Envoy AI Gateway as in [Envoy AI Gateway](../../infrastructure/gateway/envoy-ai-gateway.md), at the versions in [Prerequisites](#prerequisites), with one more Helm values file for each chart.

**Envoy Gateway values.** Lua extension policies are off by default. Enable them:

```yaml
config:
  envoyGateway:
    extensionApis:
      enableLua: true
```

**Envoy AI Gateway values.** Map the verified identity headers to metric attributes:

```yaml
controller:
  metricsRequestHeaderAttributes: "x-ate-actor:gen_ai.agent.name,x-ate-actor-uid:gen_ai.agent.id"
```

- `gen_ai.agent.id` is the actor's `actorUID`. A recreated actor gets a new one.
- `gen_ai.agent.name` is the token's `sub`, `actor/<atespace>/<name>`.
- Prometheus label names replace the dots with underscores: `gen_ai_agent_id` and `gen_ai_agent_name`.
- The same mapping on `controller.spanRequestHeaderAttributes` puts the identity on the gateway's spans too ([Trace Requests](./tracing.md)).

## Step 4: Create the model gateway

The Gateway, the route to the model, and a fixed Service name for the agents' `EgressPolicy` to name:

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: agent-gateway
---
apiVersion: gateway.networking.k8s.io/v1
kind: GatewayClass
metadata:
  name: model-gateway
spec:
  controllerName: gateway.envoyproxy.io/gatewayclass-controller
---
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: EnvoyProxy
metadata:
  name: model-gateway
  namespace: agent-gateway
spec:
  provider:
    type: Kubernetes
    kubernetes:
      envoyService:
        name: model-gateway
        type: ClusterIP
---
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata:
  name: model-gateway
  namespace: agent-gateway
spec:
  gatewayClassName: model-gateway
  listeners:
    - name: http
      protocol: HTTP
      port: 80
  infrastructure:
    parametersRef:
      group: gateway.envoyproxy.io
      kind: EnvoyProxy
      name: model-gateway
---
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: ClientTrafficPolicy
metadata:
  name: model-gateway-buffer
  namespace: agent-gateway
spec:
  targetRefs:
    - group: gateway.networking.k8s.io
      kind: Gateway
      name: model-gateway
  connection:
    bufferLimit: 50Mi
---
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: Backend
metadata:
  name: vllm-qwen3-8b
  namespace: agent-gateway
spec:
  endpoints:
    - fqdn:
        hostname: vllm-qwen3-8b.llm-d.svc.cluster.local
        port: 8000
---
apiVersion: aigateway.envoyproxy.io/v1beta1
kind: AIServiceBackend
metadata:
  name: vllm-qwen3-8b
  namespace: agent-gateway
spec:
  schema:
    name: OpenAI
  backendRef:
    group: gateway.envoyproxy.io
    kind: Backend
    name: vllm-qwen3-8b
---
apiVersion: aigateway.envoyproxy.io/v1beta1
kind: AIGatewayRoute
metadata:
  name: model-gateway
  namespace: agent-gateway
spec:
  parentRefs:
    - group: gateway.networking.k8s.io
      kind: Gateway
      name: model-gateway
  llmRequestCosts:
    - metadataKey: llm_input_token
      type: InputToken
    - metadataKey: llm_output_token
      type: OutputToken
  rules:
    - matches:
        - headers:
            - type: Exact
              name: x-ai-eg-model
              value: Qwen3-8B
      backendRefs:
        - name: vllm-qwen3-8b
```

- Envoy Gateway runs the proxy in `envoy-gateway-system`, so the agents reach it at `model-gateway.envoy-gateway-system.svc.cluster.local`.
- With `llmRequestCosts` set, the gateway also asks the engine for usage on streamed calls, so streamed calls are counted too.
- To route through the llm-d Router, a rule's `backendRefs` can name one `InferencePool` (`group: inference.networking.k8s.io`, `kind: InferencePool`) instead of an `AIServiceBackend`.

## Step 5: Verify the agent's token at the gateway

The gateway fetches Agent Substrate's key set from `ate-idp-server` over TLS. That server's certificate comes from Agent Substrate's `servicedns` signer, so the gateway trusts a copy of that CA, held in a ConfigMap:

```bash
kubectl get clustertrustbundles -l podcert.ate.dev/canarying=live -o json \
  | jq -r '.items[] | select(.spec.signerName == "servicedns.podcert.ate.dev/identity") | .spec.trustBundle' >ca.crt
grep -q 'BEGIN CERTIFICATE' ca.crt
kubectl -n agent-gateway create configmap ate-servicedns-ca --from-file=ca.crt=ca.crt \
  --dry-run=client -o yaml | kubectl apply -f -
```

Agent Substrate's installer creates the `servicedns` root once, valid for 365 days. Run the same commands again when the root changes.

The issuer's Backend, its TLS policy, the JWT provider and the actor-only filter:

```yaml
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: Backend
metadata:
  name: ate-idp
  namespace: agent-gateway
spec:
  endpoints:
    - fqdn:
        hostname: idp.ate-system.svc.cluster.local
        port: 443
---
apiVersion: gateway.networking.k8s.io/v1
kind: BackendTLSPolicy
metadata:
  name: ate-idp
  namespace: agent-gateway
spec:
  targetRefs:
    - group: gateway.envoyproxy.io
      kind: Backend
      name: ate-idp
  validation:
    caCertificateRefs:
      - group: ""
        kind: ConfigMap
        name: ate-servicedns-ca
    hostname: idp.ate-system.svc
---
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: SecurityPolicy
metadata:
  name: substrate-actors
  namespace: agent-gateway
spec:
  targetRefs:
    - group: gateway.networking.k8s.io
      kind: HTTPRoute
      name: model-gateway
  jwt:
    providers:
      - name: substrate
        issuer: https://idp.ate-system.svc
        audiences:
          - https://model-gateway.example
        remoteJWKS:
          uri: https://idp.ate-system.svc/openid/v1/jwks
          backendRefs:
            - group: gateway.envoyproxy.io
              kind: Backend
              name: ate-idp
              port: 443
        claimToHeaders:
          - header: x-ate-actor
            claim: sub
          - header: x-ate-atespace
            claimPath: ["actor.ate.dev", "atespace"]
          - header: x-ate-actor-name
            claimPath: ["actor.ate.dev", "actorName"]
          - header: x-ate-actor-uid
            claimPath: ["actor.ate.dev", "actorUID"]
---
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: EnvoyExtensionPolicy
metadata:
  name: substrate-actors-only
  namespace: agent-gateway
spec:
  targetRefs:
    - group: gateway.networking.k8s.io
      kind: HTTPRoute
      name: model-gateway
  lua:
    - type: Inline
      inline: |
        function envoy_on_request(handle)
          local h = handle:headers()
          local sub = h:get("x-ate-actor")
          local atespace = h:get("x-ate-atespace")
          local name = h:get("x-ate-actor-name")
          local uid = h:get("x-ate-actor-uid")
          if sub == nil or atespace == nil or name == nil or uid == nil or uid == "" or
            sub ~= "actor/" .. atespace .. "/" .. name then
            handle:respond({[":status"] = "403"}, "only an actor's own token is accepted")
          end
        end
```

- Both policies target the `HTTPRoute` that Envoy AI Gateway generates for the `AIGatewayRoute`, which has the same name. A `SecurityPolicy` can target only Gateway API kinds.
- `actor.ate.dev` is one claim whose name contains dots, so only `claimPath` reaches the fields inside it.
- The `issuer` is Agent Substrate's `actorJWT.issuer` setting; this page uses `https://idp.ate-system.svc`.
- The same keys sign `worker-for-actor` tokens, whose claims sit under `worker-for-actor.ate.dev`. The Lua filter refuses them: they carry no `actorUID`. It compares `sub` with a string built from two other claims, which a `SecurityPolicy` CEL rule cannot do, because Envoy's CEL runtime has string concatenation off by default.
- The JWT filter removes any `x-ate-*` header the client sent before it sets its own.

A missing, forged, expired or wrongly issued token gets 401. A token for another audience, or a `worker-for-actor` token, gets 403.

## Step 6: Keep every model call on the gateway

An agent's JWT is a bearer token, so the network has to make the gateway the only way to the model. These two policies admit only Substrate's egress gateway to the model gateway, and only the model gateway to the model server. Your CNI must enforce NetworkPolicy.

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: model-gateway
  namespace: envoy-gateway-system
spec:
  podSelector:
    matchLabels:
      gateway.envoyproxy.io/owning-gateway-name: model-gateway
  policyTypes:
    - Ingress
  ingress:
    # The listener: Envoy Gateway maps port 80 to container port 10080.
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: ate-system
          podSelector:
            matchLabels:
              app: atenet-egress
      ports:
        - protocol: TCP
          port: 10080
    # Envoy's stats and readiness ports, the shutdown manager, and the
    # AI Gateway ext_proc admin port (probes and Prometheus).
    - ports:
        - protocol: TCP
          port: 19001
        - protocol: TCP
          port: 19002
        - protocol: TCP
          port: 19003
        - protocol: TCP
          port: 1064
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: vllm-qwen3-8b
  namespace: llm-d
spec:
  podSelector:
    matchLabels:
      llm-d.ai/model: Qwen3-8B
  policyTypes:
    - Ingress
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: envoy-gateway-system
          podSelector:
            matchLabels:
              gateway.envoyproxy.io/owning-gateway-name: model-gateway
      ports:
        - protocol: TCP
          port: 8000
    # Prometheus scrapes vLLM's /metrics for the inference cost recipe.
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: llm-d-monitoring
      ports:
        - protocol: TCP
          port: 8000
```

## Step 7: Scrape the gateway's token metrics

Envoy AI Gateway's `ext_proc` sidecar serves Prometheus metrics on its `aigw-admin` port (1064) at `/metrics`. A `PodMonitor` for the gateway's proxy pods:

```yaml
apiVersion: monitoring.coreos.com/v1
kind: PodMonitor
metadata:
  name: model-gateway-ai
  namespace: envoy-gateway-system
spec:
  selector:
    matchLabels:
      gateway.envoyproxy.io/owning-gateway-name: model-gateway
  podMetricsEndpoints:
    - port: aigw-admin
      path: /metrics
      interval: 30s
      metricRelabelings:
        # Cost needs only the _sum and _count series; the buckets add
        # 15 series per agent and token type.
        - sourceLabels: [__name__]
          regex: gen_ai_client_token_usage_bucket
          action: drop
```

If your Prometheus selects `PodMonitor` resources by label, add that label. On GKE Managed Prometheus, use a `PodMonitoring` with the same selector and port, as in [Collect Metrics](./metrics.md).

Check that the series carry the agent:

```promql
sum by (gen_ai_agent_name, gen_ai_agent_id, gen_ai_token_type) (gen_ai_client_token_usage_sum)
```

## Query cost per agent

**Tokens per agent**, over the last 24 hours:

```promql
sum by (gen_ai_agent_name, gen_ai_agent_id, gen_ai_response_model, gen_ai_token_type) (
  increase(gen_ai_client_token_usage_sum{gen_ai_token_type=~"input|output"}[24h])
)
```

`input` counts every prompt token, cached ones included, as vLLM's `vllm:prompt_tokens_total` does. The gateway also reports `cached_input`, `cache_creation_input` and, for reasoning models, `reasoning` token types, which are parts of `input` and `output`; leave them out of the sum.

**Cost per agent in USD**, over the last 24 hours, on the `allocation` basis:

```promql
(
  sum by (gen_ai_agent_name, gen_ai_agent_id, model_name) (
    label_replace(
      increase(gen_ai_client_token_usage_sum{gen_ai_token_type=~"input|output"}[24h]),
      "model_name", "$1", "gen_ai_response_model", "(.+)"
    )
  )
  / on (model_name) group_left()
  (
      sum by (model_name) (increase(vllm:prompt_tokens_total[24h]))
    + sum by (model_name) (increase(vllm:generation_tokens_total[24h]))
  )
)
* on (model_name) group_left()
(
  24 * sum by (model_name) (avg_over_time(llm_total_hourly_cost{cost_basis="allocation"}[24h]))
)
```

- The first part is the agent's share of all tokens the model served in the window, by vLLM's own counters. The second is the model's cost for the window: the average hourly cost times the window's length in hours. Change `24h` and `24` together.
- The query uses `llm_total_hourly_cost`, not `llm_cost_per_million_tokens`. The recipe sets the per-million price to 0 for an interval with no tokens, so an average of that price over a window with idle intervals understates the cost. The hourly cost covers every interval.
- If the same model name is served in more than one namespace, add a `namespace` selector to the `vllm:*` and `llm_total_hourly_cost` terms.

**Model cost for the same window**, to compare with the sum of the agents:

```promql
24 * sum by (model_name) (avg_over_time(llm_total_hourly_cost{cost_basis="allocation"}[24h]))
```

**The share of the model's tokens that came through the gateway with an agent identity.** It is close to 1 (Prometheus extrapolates each counter to the window's edges) when every call to the model is an agent's call through the gateway:

```promql
sum by (model_name) (
  label_replace(
    increase(gen_ai_client_token_usage_sum{gen_ai_token_type=~"input|output", gen_ai_agent_id!=""}[24h]),
    "model_name", "$1", "gen_ai_response_model", "(.+)"
  )
)
/ on (model_name)
(
    sum by (model_name) (increase(vllm:prompt_tokens_total[24h]))
  + sum by (model_name) (increase(vllm:generation_tokens_total[24h]))
)
```

Below 1, the rest of the model's cost belongs to callers that reached the model another way, such as other routes or clients inside the model's namespace.

## Limits

- **Model cost only.** The gateway sees model calls. The CPU and memory of each agent's sandbox run in Agent Substrate's worker pools and are not on this page. Agent Substrate writes each actor's CPU and memory as the OpenTelemetry log event `ate.actor.usage_sampled`, about once a minute; pricing it needs a separate join against the worker pools' node cost.
- **Idle time is shared by tokens.** On the `allocation` basis the model's cost includes its idle and shared infrastructure, and each agent pays a share of it in proportion to its tokens. An agent that made no calls in the window pays nothing. To see how much of the model's cost is idle and shared infrastructure, compare the two bases:

  ```promql
    24 * sum by (model_name) (avg_over_time(llm_total_hourly_cost{cost_basis="allocation"}[24h]))
  - 24 * sum by (model_name) (avg_over_time(llm_total_hourly_cost{cost_basis="usage"}[24h]))
  ```

  On the `usage` basis the agents' costs do not add up to the bill; see [Track Inference Cost](./inference-cost.md).
- **Input and output tokens weigh the same.** The share counts a prompt token and a generated token alike. The recipe's `phase="prompt"` and `phase="generation"` prices split the cost by phase per interval; this page does not use them.
- **Calls the gateway never sees.** Calls to other hosts, such as external model APIs, are not counted. Calls that reach the model server without the gateway show up as a token share below 1 in [Query cost per agent](#query-cost-per-agent); the NetworkPolicy in [Step 6](#step-6-keep-every-model-call-on-the-gateway) prevents them from agents.
- **A recreated agent.** An agent deleted and recreated under the same name gets a new `actorUID`, so its cost is a separate series. Agent Substrate's egress gateway caches tokens by the actor's name, so for up to two thirds of the token lifetime (200 seconds at 300) the new agent's calls can carry the old agent's token and `actorUID` ([agent-substrate/substrate#2208](https://github.com/agent-substrate/substrate/issues/2208)). `gen_ai_agent_name` is the same for both.
- **A suspended agent** makes no calls, so it has no model cost. Its snapshot storage is not priced here.
- **Series per agent.** Each agent adds series for each token type and model. At thousands of agents, keep the bucket drop in [Step 7](#step-7-scrape-the-gateways-token-metrics), or aggregate with a recording rule.

## Tested configuration

The identity path on this page, from Step 2 to Step 6, ran on GKE 1.37 with Agent Substrate v1.0.1, Envoy Gateway v1.10.0 and Envoy AI Gateway v1.3.0, in front of vLLM v0.31.0 serving Qwen3-8B on one NVIDIA A100, and in front of the [llm-d inference simulator](https://github.com/llm-d/llm-d-inference-sim) v1.0.0 on CPU nodes. In those runs:

- every answered call was counted once for the calling actor's `actorUID`, and the gateway's token counts per agent, read from its spans, equalled vLLM's own counters (13,600 input and 204,800 output tokens for two agents of 400 calls each);
- a forged token, identity headers naming another agent, a token for another audience and a `worker-for-actor` token were each refused or counted for the sending agent, as in Step 5;
- a caller outside the NetworkPolicy, holding a correct token, got no connection to the gateway.

The metric mapping in Step 3, the `PodMonitor` in Step 7 and the queries in [Query cost per agent](#query-cost-per-agent) ran on kind with the same Agent Substrate and gateway versions, the inference cost recipe, llm-d's monitoring stack (Prometheus v3.17.0) and the llm-d inference simulator v1.0.0.

In that run, each agent's `gen_ai_client_token_usage_sum` over the window equalled the tokens it was answered and, summed, the simulator's `vllm:prompt_tokens_total` and `vllm:generation_tokens_total`. A call with a forged token and identity headers naming another agent was counted for the agent that sent it.
