# Observe Scorer Scores

This guide uses EPP debug logs to inspect scores for individual candidate
endpoints. It also shows how to send paced requests and inspect their
distribution. See [Request Scheduler](../../architecture/router/scheduling.md)
for the filter, score, and pick stages.

## Prerequisites

- A running EPP with a configured scorer and multiple model-serving endpoints.
- Access to a test endpoint serving an OpenAI-compatible chat completions API.
  Use a test environment and choose a request rate appropriate for its capacity.
- `kubectl`, `curl`, `jq`, and `python3`, with permission to read EPP pod logs.
- EPP debug verbosity `--v=4`. For the router Helm chart, set:

  ```yaml
  router:
    epp:
      flags:
        v: "4"
  ```

  Apply the configuration through your deployment process and confirm the EPP
  has restarted. Debug logging can generate substantial output; restore the
  original verbosity after the test.

These commands assume JSON EPP logs and that the gateway forwards the
`x-request-id` header. If the gateway replaces request IDs, use the IDs visible
in the EPP logs instead. For multiple EPP replicas, collect logs from each
replica that can receive the test requests.

## Send paced requests

Set the namespace, EPP pod, container, endpoint URL, and model for your
deployment. The URL must include the chat completions path. Add authentication
to the `curl` command if your gateway requires it.

```bash
NAMESPACE="your-namespace"
EPP_POD="your-epp-pod"
EPP_CONTAINER="epp"
URL="https://your-gateway.example/v1/chat/completions"
MODEL="your-model"
RUN_ID="score-$(python3 -c 'import uuid; print(uuid.uuid4())')"
RESULTS="$(mktemp -d)"
BODY="$(jq -nc --arg model "$MODEL" \
  '{model: $model, messages: [{role: "user", content: "Hello"}], max_tokens: 32}')"
```

Send 200 requests at approximately 100 ms intervals. Each request runs in the
background, so requests can overlap. Reduce the count or rate for your test
environment.

```bash
pids=()
for i in $(seq 1 200); do
  request_id="$(printf '%s-%03d' "$RUN_ID" "$i")"
  curl -sS --max-time 120 -D "$RESULTS/$i.headers" -o /dev/null \
    -w '%{http_code}\n' \
    -H "Content-Type: application/json" \
    -H "x-request-id: $request_id" \
    --data "$BODY" "$URL" \
    > "$RESULTS/$i.status" 2> "$RESULTS/$i.error" &
  pids+=("$!")
  sleep 0.1
done
failed=0
for pid in "${pids[@]}"; do
  wait "$pid" || failed=1
done
echo "Transport failure detected (1=yes, 0=no): $failed"
sort "$RESULTS"/*.status | uniq -c
```

Inspect non-success HTTP statuses and any `*.error` files before interpreting
the results. The final command counts HTTP statuses, including failed requests.
The directory path is available in `$RESULTS`.

If the model server or gateway includes an `x-inference-pod` response header,
count it to see which pods responded. This count includes headers from
non-success responses:

```bash
grep -hi '^x-inference-pod:' "$RESULTS"/*.headers | tr -d '\r' | sort | uniq -c
```

This header is deployment-specific and is not guaranteed to be present. Its
absence does not mean that scheduling failed.

## Inspect raw scores

Collect the logs from the EPP pod. Increase `--since` if the test took longer
or if time has elapsed since it ran.

```bash
kubectl -n "$NAMESPACE" logs "$EPP_POD" -c "$EPP_CONTAINER" --since=10m \
  > "$RESULTS/epp.log"
grep -c 'Calculated score' "$RESULTS/epp.log"
grep 'Calculated score' "$RESULTS/epp.log" | head -5
```

`Calculated score` records contain the plugin instance, endpoint identifier,
raw score, and request ID. The endpoint identifier may include a namespace,
pod name, and rank. Keep the full identifier: one pod can have multiple
endpoints.

Extract records for this test run into a file. The filter accepts the `body`
field used by current EPP JSON logs and `msg` used by some versions.

```bash
jq -c --arg run "$RUN_ID-" '
  select((.body == "Calculated score" or .msg == "Calculated score") and
    ((."x-request-id" // "") | startswith($run)))
' "$RESULTS/epp.log" > "$RESULTS/scores.jsonl"
wc -l "$RESULTS/scores.jsonl"
```

If there are no matching records, check verbosity, request IDs, the time window,
and which EPP replicas handled the requests. If the gateway replaces request
IDs, adjust the filter to match the IDs in the logs. Other log formats require
a different parser.

## Summarize scores by endpoint

Group by both plugin and full endpoint identifier, then show the count, minimum,
maximum, and mean:

```bash
jq -s '
  group_by([.plugin, .endpoint])[] |
  {
    plugin: .[0].plugin,
    endpoint: .[0].endpoint,
    count: length,
    min: (map(.score) | min),
    max: (map(.score) | max),
    mean: (map(.score) | add / length)
  }
' "$RESULTS/scores.jsonl"
```

## Show scores by request

Show all recorded scorer and endpoint scores for the last 10 request IDs in
this run. The IDs contain the request sequence number, so their sorted order
matches submission order. A request can appear multiple times for the same
scorer and endpoint if multiple scheduling profiles run.

```bash
jq -s '
  group_by(."x-request-id") | .[-10:][] |
  {
    request_id: .[0]."x-request-id",
    scores: [ .[] | {plugin, endpoint, score} ]
  }
' "$RESULTS/scores.jsonl"
```

Replace `-10` with another count to inspect more request IDs.

## Interpret the results

- These are raw scores returned by each scorer, before the scheduler clamps
  them and applies profile weights. A single scorer's highest score does not
  necessarily identify the selected endpoint.
- Filters can remove endpoints before scoring. A missing record can also mean
  that a scorer did not return a score, the request was not scheduled, or logs
  are incomplete. It does not by itself identify the cause.
- The picker uses the combined scores according to its policy. For example,
  `max-score-picker` selects a highest-scoring endpoint and randomly orders
  ties; other pickers can make different choices.
- Similar response counts across pods do not prove that the scorer caused the
  distribution. Compare with a baseline using the same workload and a picker
  without the scorer. Repeat runs and account for other configured plugins.
- A burst can produce a different distribution from paced traffic. For
  metric-based scorers, collection intervals and concurrent scheduling can
  affect the inputs seen by requests.
