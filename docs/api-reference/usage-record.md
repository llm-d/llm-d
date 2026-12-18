# Usage record v1

One finished inference request produces one usage record. The machine-readable contract is [usage-record.v1.json](usage-record.v1.json). `schema_version` is `1`.

The requesting layer emits the record from the response it already forwards. It set `x-request-id` and `x-llm-d-inference-fairness-id`. It reads the model and the three token fields from the engine usage object on that response. llm-d publishes this schema and the usage data. llm-d does not POST the record and does not add a webhook.

## Fields

| Field | Source |
| --- | --- |
| `schema_version` | `1` for this file. |
| `request_id` | The original `x-request-id`. An empty string means the header did not reach the picker. llm-d does not generate a replacement. |
| `tenant_id` | The fairness id. A missing fairness id is `unattributed`. That value is the same bucket as the Endpoint Picker metric label `default-flow`. |
| `model` | The target model. |
| `prompt_tokens`, `completion_tokens`, `total_tokens` | The engine usage object. A shed, an error, and a completed response with no usage object use `0` for each field. llm-d does not estimate a missing count. |
| `outcome` | `completed`, `shed`, or `error`. |

The schema does not add a user, group, or subscription field.

## How the requesting layer fills a record

| What the requesting layer sees | `outcome` | Token fields |
| --- | --- | --- |
| A success response whose usage object has prompt, completion, and total | `completed` | Those three numbers |
| A success response with no usage object | `completed` | `0`, `0`, `0` |
| The picker HTTP 429 shed, before a response body | `shed` | `0`, `0`, `0` |
| Any other failure before a usage object | `error` | `0`, `0`, `0` |

A completed example:

```json
{
  "schema_version": 1,
  "request_id": "3f2a",
  "tenant_id": "northwind",
  "model": "food-review",
  "prompt_tokens": 7,
  "completion_tokens": 10,
  "total_tokens": 17,
  "outcome": "completed"
}
```

A request with no fairness id uses `"tenant_id": "unattributed"`.

## Dedup

A consumer treats `request_id` as the idempotency key. The same `request_id` is the same finished request, so a retry of that record is not a second charge. An empty `request_id` cannot be deduped. llm-d does not generate a replacement id.

## My per-tenant cost data has gaps

A gap is a finished request whose usage record is not complete. The Endpoint Picker counts each record:

```promql
sum(llm_d_epp_usage_records_total{complete="true"})
/
sum(llm_d_epp_usage_records_total)
```

`complete` is `true` when the three token counts came from an engine usage object, `total_tokens` equals `prompt_tokens` plus `completion_tokens`, and `request_id` is the original `x-request-id`, or when the record is an explicit shed or error zero. A success response with no usage object stays `complete="false"` and the three token fields stay `0`. A completed usage whose `request_id` is empty also stays `complete="false"`. llm-d does not generate a replacement id. One completed usage, one success with no usage object, and one shed are two complete records out of three.

A missing fairness id is `tenant_id` `unattributed`. That is the same bucket as the Endpoint Picker label `fairness_id="default-flow"`. Cost for that bucket is unattributed, not absent.

Endpoint configuration, retry, and delivery of the record stay on RHAIGW-407. llm-d does not send the record and does not define a webhook.

## Versioning

Adding an optional field keeps `schema_version` at `1` and updates this file. Removing, renaming, or retyping a field, or adding a required field, is published as `usage-record.v2.json`. This v1 file stays published while consumers move.
