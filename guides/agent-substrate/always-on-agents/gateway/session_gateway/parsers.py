"""Parsers and sanitizers for vLLM Prometheus, kubectl-ate JSON, traces, and SSE."""

from __future__ import annotations

import json
import logging
import math
import re
from typing import Any

from .config import (
    ACTOR_STATE_UNKNOWN,
    ActorInfo,
    ActorTemplateInfo,
    VLLMMetricsSnapshot,
    _K8S_NAME_RE,
    _MAX_TOOL_EVENTS,
    _MAX_TOOL_EVENTS_JSON_BYTES,
    _MAX_TURN_TRACE_BYTES,
)

LOGGER = logging.getLogger("session-gateway")

# Prometheus exposition line parser:
#   metric_name{label="val",...} 123.45 [optional_timestamp]
#   metric_name 123.45 [optional_timestamp]
_PROM_LINE_RE = re.compile(
    r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)"
    r"(?:\{(?P<labels>[^}]*)\})?"
    r"\s+(?P<value>[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|[+-]?Inf|NaN)"
    r"(?:\s+\d+)?\s*$"
)
_PROM_LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"')


def parse_vllm_prometheus_metrics(text: str) -> VLLMMetricsSnapshot:
    """Parse Prometheus exposition text from one vLLM pod into typed counters."""
    return aggregate_vllm_metrics([("pod", text)])


def aggregate_vllm_metrics(
    pod_payloads: list[tuple[str, str]],
    *,
    error: str | None = None,
) -> VLLMMetricsSnapshot:
    """Aggregate vLLM prefix-cache, KV-offload, queue, and latency counters."""
    hits = 0.0
    queries = 0.0
    cpu_to_gpu = 0.0
    gpu_to_cpu = 0.0
    offload_total = 0.0
    offload_series: dict[str, float] = {}
    reqs_running = 0.0
    has_reqs_running = False
    reqs_waiting = 0.0
    has_reqs_waiting = False
    e2e_sum = 0.0
    e2e_count = 0.0
    ttft_sum = 0.0
    ttft_count = 0.0
    pod_names: list[str] = []

    for pod_name, text in pod_payloads:
        pod_names.append(pod_name)
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            match = _PROM_LINE_RE.match(line)
            if not match:
                continue
            name = match.group("name")
            labels_raw = match.group("labels") or ""
            try:
                value = float(match.group("value"))
            except ValueError:
                continue
            if not math.isfinite(value):
                continue

            if name == "vllm:prefix_cache_hits_total":
                hits += value
            elif name == "vllm:prefix_cache_queries_total":
                queries += value
            elif name == "vllm:num_requests_running":
                reqs_running += value
                has_reqs_running = True
            elif name == "vllm:num_requests_waiting":
                reqs_waiting += value
                has_reqs_waiting = True
            elif name == "vllm:e2e_request_latency_seconds_sum":
                e2e_sum += value
            elif name == "vllm:e2e_request_latency_seconds_count":
                e2e_count += value
            elif name == "vllm:time_to_first_token_seconds_sum":
                ttft_sum += value
            elif name == "vllm:time_to_first_token_seconds_count":
                ttft_count += value
            elif name.startswith("vllm:kv_offload_") and name.endswith("_bytes_total"):
                labels = {k: v for k, v in _PROM_LABEL_RE.findall(labels_raw)}
                transfer = labels.get("transfer_type", "")
                series_key = f"{name}{{{transfer}}}" if transfer else name
                offload_series[series_key] = offload_series.get(series_key, 0.0) + value
                offload_total += value

                lower_name = name.lower()
                lower_transfer = transfer.lower()
                # Strip the fixed prefix before token matching so "load" inside "offload"
                # never shadows gpu_to_cpu / write / store counters.
                suffix = lower_name.removeprefix("vllm:kv_offload_").removesuffix("_bytes_total")
                tokens = set(suffix.split("_"))
                if lower_transfer == "cpu_to_gpu" or (
                    not transfer and ("cpu_to_gpu" in suffix or bool(tokens & {"read", "load"}))
                ):
                    cpu_to_gpu += value
                elif lower_transfer == "gpu_to_cpu" or (
                    not transfer and ("gpu_to_cpu" in suffix or bool(tokens & {"write", "store"}))
                ):
                    gpu_to_cpu += value

    hit_rate = (hits / queries) if queries > 0.0 else None
    avg_e2e_ms = round((e2e_sum / e2e_count) * 1000.0, 2) if e2e_count > 0.0 else None
    avg_ttft_ms = round((ttft_sum / ttft_count) * 1000.0, 2) if ttft_count > 0.0 else None
    return VLLMMetricsSnapshot(
        prefix_cache_hits_total=hits,
        prefix_cache_queries_total=queries,
        prefix_cache_hit_rate=hit_rate,
        kv_offload_cpu_to_gpu_bytes=cpu_to_gpu,
        kv_offload_gpu_to_cpu_bytes=gpu_to_cpu,
        kv_offload_total_bytes=offload_total,
        kv_offload_series=offload_series,
        num_requests_running=reqs_running if has_reqs_running else None,
        num_requests_waiting=reqs_waiting if has_reqs_waiting else None,
        avg_e2e_ms=avg_e2e_ms,
        avg_ttft_ms=avg_ttft_ms,
        pods_scraped=len(pod_names),
        pod_names=pod_names,
        error=error,
    )


def parse_kubectl_ate_actors_json(raw_json: str) -> dict[str, ActorInfo]:
    """Parse `kubectl ate get actors -a <atespace> -o json` output (protojson)."""
    stripped = raw_json.strip()
    if not stripped:
        return {}
    data = json.loads(stripped)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        if "actors" in data or "items" in data:
            items = data.get("actors") or data.get("items") or []
        elif "metadata" in data or "status" in data:
            items = [data]
        else:
            items = []
    else:
        return {}

    actors: dict[str, ActorInfo] = {}
    for entry in items:
        if not isinstance(entry, dict):
            continue
        meta = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        status = entry.get("status") if isinstance(entry.get("status"), dict) else {}
        name = str(meta.get("name") or entry.get("name") or "").strip()
        if not name:
            continue
        state = str(
            status.get("state") or entry.get("state") or ACTOR_STATE_UNKNOWN
        ).strip()
        assignment = (
            status.get("workerAssignment")
            or status.get("worker_assignment")
            or {}
        )
        worker_pod = ""
        worker = ""
        node = ""
        if isinstance(assignment, dict):
            w_ns = str(
                assignment.get("workerNamespace")
                or assignment.get("worker_namespace")
                or ""
            ).strip()
            w_pod = str(
                assignment.get("workerPod") or assignment.get("worker_pod") or ""
            ).strip()
            if w_ns and w_pod:
                worker_pod = f"{w_ns}/{w_pod}"
            elif w_pod:
                worker_pod = w_pod
            node = str(
                assignment.get("nodeName")
                or assignment.get("node_name")
                or assignment.get("node")
                or ""
            ).strip()

        if not worker_pod:
            direct_pod = str(
                status.get("workerPod") or status.get("worker_pod") or ""
            ).strip()
            if direct_pod:
                worker_pod = direct_pod

        raw_worker = status.get("worker")
        if isinstance(raw_worker, str):
            worker = raw_worker.strip()
        elif isinstance(raw_worker, dict):
            worker = str(
                raw_worker.get("pod")
                or raw_worker.get("workerPod")
                or raw_worker.get("name")
                or ""
            ).strip()
            if not node:
                node = str(
                    raw_worker.get("node")
                    or raw_worker.get("nodeName")
                    or raw_worker.get("assignedNode")
                    or ""
                ).strip()

        if not worker and worker_pod:
            worker = worker_pod
        elif not worker_pod and worker:
            worker_pod = worker

        if not node:
            node = str(
                status.get("assignedNode")
                or status.get("assigned_node")
                or status.get("nodeName")
                or status.get("node_name")
                or status.get("node")
                or ""
            ).strip()

        raw_ver = meta.get("version", entry.get("version", 0))
        try:
            version = int(raw_ver)
        except (TypeError, ValueError):
            version = 0

        actors[name] = ActorInfo(
            name=name,
            state=state or ACTOR_STATE_UNKNOWN,
            worker_pod=worker_pod,
            worker=worker,
            node=node,
            version=version,
        )
    return actors


def _extract_short_image_name(raw_image: str) -> str:
    """Extract strictly the short image basename (strip registry prefix, tag, and digest)."""
    cleaned = raw_image.strip()
    if not cleaned:
        return ""
    without_digest = cleaned.split("@", 1)[0]
    basename = without_digest.rsplit("/", 1)[-1]
    return basename.split(":", 1)[0].strip()[:128]


def parse_actor_templates_json(raw: str) -> list[ActorTemplateInfo]:
    """Parse `kubectl ate get actor-templates -a <atespace> -o json` output safely.

    Never exposes `API_SERVER_KEY` or arbitrary container environment variables;
    extracts only template readiness, short image basename, and `MODEL_NAME`.
    """
    stripped = raw.strip()
    if not stripped:
        return []
    data = json.loads(stripped)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        if "actorTemplates" in data or "actor_templates" in data or "items" in data:
            items = (
                data.get("actorTemplates")
                or data.get("actor_templates")
                or data.get("items")
                or []
            )
        elif "metadata" in data or "status" in data:
            items = [data]
        else:
            items = []
    else:
        return []

    templates: list[ActorTemplateInfo] = []
    seen_names: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        name = str(meta.get("name") or "").strip()
        if not name or not _K8S_NAME_RE.fullmatch(name) or name in seen_names:
            continue
        seen_names.add(name)

        status = item.get("status") if isinstance(item.get("status"), dict) else {}
        golden = (
            status.get("goldenSnapshotStatus")
            if isinstance(status.get("goldenSnapshotStatus"), dict)
            else {}
        )
        raw_tag = golden.get("goldenTag")
        if isinstance(raw_tag, dict):
            tag_name = str(raw_tag.get("name") or "").strip()
        elif isinstance(raw_tag, str):
            tag_name = raw_tag.strip()
        else:
            tag_name = ""

        raw_err = golden.get("error")
        if raw_err is None or raw_err == "":
            raw_err = golden.get("errorMessage")
        if isinstance(raw_err, dict):
            err_msg = str(raw_err.get("message") or json.dumps(raw_err, separators=(",", ":")))
        else:
            err_msg = str(raw_err or "")
        error = err_msg.strip()[:200]
        ready = bool(tag_name) and not bool(error)

        containers = item.get("containers")
        if not isinstance(containers, list):
            spec = item.get("spec")
            containers = spec.get("containers") if isinstance(spec, dict) else None

        image_name = ""
        model_name = ""
        if isinstance(containers, list) and containers and isinstance(containers[0], dict):
            c0 = containers[0]
            raw_img = c0.get("image")
            if isinstance(raw_img, str):
                image_name = _extract_short_image_name(raw_img)
            env_list = c0.get("env")
            if isinstance(env_list, list):
                for env_item in env_list:
                    if not isinstance(env_item, dict):
                        continue
                    if env_item.get("name") == "MODEL_NAME":
                        val = env_item.get("value")
                        if isinstance(val, str):
                            model_name = val.strip()[:256]
                        break

        templates.append(
            ActorTemplateInfo(
                name=name,
                ready=ready,
                error=error,
                image_name=image_name,
                model_name=model_name,
            )
        )
    return templates


def _coerce_non_neg_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)) and math.isfinite(val) and val >= 0.0:
        return round(float(val), 2)
    return None


def _coerce_optional_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and math.isfinite(val):
        return int(val)
    return None


def _coerce_optional_str(val: Any, *, max_len: int = 256) -> str | None:
    if val is None:
        return None
    cleaned = str(val).strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


def parse_turn_trace_header(
    raw_header: str | None, *, max_bytes: int = _MAX_TURN_TRACE_BYTES
) -> dict[str, Any] | None:
    """Parse and validate `X-Agent-Turn-Trace` JSON header or SSE payload; returns None if absent/invalid."""
    if raw_header is None:
        return None
    stripped = raw_header.strip()
    if not stripped:
        return None
    if len(stripped.encode("utf-8")) > max_bytes:
        LOGGER.warning("Ignoring oversized turn trace payload (> %d bytes)", max_bytes)
        return None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        LOGGER.warning("Ignoring malformed X-Agent-Turn-Trace header")
        return None
    if not isinstance(parsed, dict):
        return None

    turn_server_ms = _coerce_non_neg_float(parsed.get("turn_server_ms"))
    if turn_server_ms is None:
        return None

    raw_calls = parsed.get("calls")
    normalized_calls: list[dict[str, Any]] = []
    if isinstance(raw_calls, list):
        for idx, item in enumerate(raw_calls[:32]):
            if not isinstance(item, dict):
                continue
            usage = item.get("usage") if isinstance(item.get("usage"), dict) else {}
            started_at = item.get("started_at")
            created_at = (
                float(started_at)
                if isinstance(started_at, (int, float))
                and not isinstance(started_at, bool)
                and math.isfinite(started_at)
                else None
            )
            normalized_calls.append(
                {
                    "call_index": idx,
                    "model": _coerce_optional_str(item.get("model")),
                    "target_host": _coerce_optional_str(item.get("target_host")),
                    "routed_endpoint": _coerce_optional_str(item.get("routed_endpoint")),
                    "request_id": _coerce_optional_str(item.get("request_id")),
                    "status_code": _coerce_optional_int(item.get("status_code")),
                    "finish_reason": _coerce_optional_str(item.get("finish_reason"), max_len=64),
                    "duration_ms": _coerce_non_neg_float(item.get("duration_ms")),
                    "prompt_tokens": _coerce_optional_int(usage.get("prompt_tokens")),
                    "completion_tokens": _coerce_optional_int(usage.get("completion_tokens")),
                    "cached_tokens": _coerce_optional_int(usage.get("cached_tokens")),
                    "created_at": created_at,
                }
            )

    inference_ms = _coerce_non_neg_float(parsed.get("inference_ms"))
    if inference_ms is None and normalized_calls:
        inference_ms = round(
            sum(c["duration_ms"] for c in normalized_calls if c["duration_ms"] is not None),
            2,
        )
    actor_exec_ms = _coerce_non_neg_float(parsed.get("actor_exec_ms"))
    if actor_exec_ms is None and inference_ms is not None:
        actor_exec_ms = round(max(0.0, turn_server_ms - inference_ms), 2)

    raw_call_count = _coerce_optional_int(parsed.get("llm_call_count"))
    llm_call_count = (
        raw_call_count
        if raw_call_count is not None and raw_call_count >= 0
        else len(normalized_calls)
    )
    return {
        "turn_server_ms": turn_server_ms,
        "inference_ms": inference_ms,
        "actor_exec_ms": actor_exec_ms,
        "llm_call_count": llm_call_count,
        "calls": normalized_calls,
    }


def _sum_optional_ints(values: list[int | None]) -> int | None:
    present = [v for v in values if v is not None]
    if not present:
        return None
    return sum(present)


def sanitize_tool_event(raw: Any) -> dict[str, Any] | None:
    """Validate and normalize an upstream tool-progress payload at the boundary."""
    if not isinstance(raw, dict):
        return None
    tool = _coerce_optional_str(raw.get("tool"), max_len=64)
    if not tool:
        return None
    label = _coerce_optional_str(raw.get("label"), max_len=256)
    tool_call_id = _coerce_optional_str(
        raw.get("toolCallId") if raw.get("toolCallId") is not None else raw.get("tool_call_id"),
        max_len=128,
    )
    raw_status = str(raw.get("status") or "").strip().lower()
    if raw_status in ("completed", "done", "success"):
        status = "completed"
    elif raw_status in ("error", "failed"):
        status = "error"
    else:
        status = "running"
    duration_ms = _coerce_non_neg_float(raw.get("duration_ms"))
    is_error = bool(raw.get("is_error")) or status == "error"
    if is_error and status == "completed":
        status = "error"
    return {
        "tool": tool,
        "label": label,
        "toolCallId": tool_call_id,
        "status": status,
        "duration_ms": duration_ms,
        "is_error": is_error,
    }


def serialize_tool_events(events: list[dict[str, Any]] | None) -> str | None:
    """Serialize sanitized tool events bounded to 64 entries and 16 KiB."""
    if not events:
        return None
    cleaned: list[dict[str, Any]] = []
    for item in events[:_MAX_TOOL_EVENTS]:
        ev = sanitize_tool_event(item)
        if ev is not None:
            cleaned.append(ev)
    if not cleaned:
        return None
    while cleaned:
        encoded = json.dumps(cleaned, separators=(",", ":"))
        if len(encoded.encode("utf-8")) <= _MAX_TOOL_EVENTS_JSON_BYTES:
            return encoded
        cleaned.pop()
    return None


def deserialize_tool_events(raw_json: str | None) -> list[dict[str, Any]]:
    """Deserialize persisted tool events JSON safely; returns [] if absent/corrupt."""
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[dict[str, Any]] = []
    for item in parsed[:_MAX_TOOL_EVENTS]:
        ev = sanitize_tool_event(item)
        if ev is not None:
            out.append(ev)
    return out


class _SSEFrameParser:
    """Incremental SSE parser yielding `(event_name, data_str)` for each complete frame."""

    _MAX_BUF_BYTES = 1024 * 1024

    def __init__(self, *, max_buf_bytes: int = _MAX_BUF_BYTES) -> None:
        self._buf = bytearray()
        self._max_buf_bytes = max_buf_bytes
        self._event_name: str | None = None
        self._data_lines: list[str] = []
        self._frame_bytes = 0
        self._dropping_frame = False

    def _reset_frame(self) -> None:
        self._event_name = None
        self._data_lines.clear()
        self._frame_bytes = 0
        self._dropping_frame = False

    def _flush_frame(self) -> tuple[str | None, str] | None:
        if self._dropping_frame or not self._data_lines:
            self._reset_frame()
            return None
        frame = (self._event_name, "\n".join(self._data_lines))
        self._reset_frame()
        return frame

    def _process_raw_line(self, raw_line: bytes) -> tuple[str | None, str] | None:
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        if not raw_line:
            return self._flush_frame()
        if self._dropping_frame or raw_line.startswith(b":"):
            return None
        if self._frame_bytes + len(raw_line) > self._max_buf_bytes:
            self._event_name = None
            self._data_lines.clear()
            self._frame_bytes = 0
            self._dropping_frame = True
            return None
        self._frame_bytes += len(raw_line)
        line = raw_line.decode("utf-8", errors="replace")
        if line.startswith("event:"):
            self._event_name = line[6:].strip() or None
        elif line.startswith("data:"):
            val = line[5:]
            if val.startswith(" "):
                val = val[1:]
            self._data_lines.append(val)
        return None

    def feed(self, chunk: bytes) -> list[tuple[str | None, str]]:
        if not chunk:
            return []
        self._buf.extend(chunk)
        frames: list[tuple[str | None, str]] = []
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                if len(self._buf) > self._max_buf_bytes:
                    self._buf.clear()
                    self._event_name = None
                    self._data_lines.clear()
                    self._frame_bytes = 0
                    self._dropping_frame = True
                break
            raw_line = bytes(self._buf[:nl])
            del self._buf[: nl + 1]
            parsed = self._process_raw_line(raw_line)
            if parsed is not None:
                frames.append(parsed)
        return frames

    def flush(self) -> list[tuple[str | None, str]]:
        frames: list[tuple[str | None, str]] = []
        if self._buf:
            raw_line = bytes(self._buf)
            self._buf.clear()
            parsed = self._process_raw_line(raw_line)
            if parsed is not None:
                frames.append(parsed)
        tail = self._flush_frame()
        if tail is not None:
            frames.append(tail)
        return frames


def _extract_upstream_sse_error(data_str: str) -> tuple[str, str]:
    """Extract `(error_message, detail)` from an upstream SSE error payload."""
    raw = data_str.strip()
    try:
        obj = json.loads(raw)
    except ValueError:
        return (raw[:500] or "Upstream stream error", "")
    if not isinstance(obj, dict):
        return (raw[:500] or "Upstream stream error", "")
    err_val = obj.get("error")
    detail_val = obj.get("detail")
    detail = (
        detail_val.strip()[:500]
        if isinstance(detail_val, str) and detail_val.strip()
        else ""
    )
    if isinstance(err_val, dict):
        msg = err_val.get("message") or err_val.get("detail") or err_val.get("error")
        if isinstance(msg, str) and msg.strip():
            err_detail = err_val.get("detail")
            if (
                not detail
                and isinstance(err_detail, str)
                and err_detail.strip()
                and err_detail.strip() != msg.strip()
            ):
                detail = err_detail.strip()[:500]
            return (msg.strip()[:500], detail)
        return (json.dumps(err_val, separators=(",", ":"))[:500], detail)
    if isinstance(err_val, str) and err_val.strip():
        return (err_val.strip()[:500], detail)
    msg = obj.get("message")
    if isinstance(msg, str) and msg.strip():
        return (msg.strip()[:500], detail)
    return (raw[:500] or "Upstream stream error", detail)


def extract_assistant_reply(raw_body: str) -> str:
    """Extract assistant reply text from an OpenAI-compatible chat completion JSON."""
    try:
        parsed = json.loads(raw_body)
    except ValueError as exc:
        raise RuntimeError("Router returned non-JSON chat completion body") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("Router returned unexpected JSON root type")
    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("Router returned chat completion without choices")
    first = choices[0]
    if not isinstance(first, dict):
        raise RuntimeError("Router returned malformed choice entry")
    message = first.get("message")
    if not isinstance(message, dict):
        raise RuntimeError("Router returned choice without message object")
    content = message.get("content")
    if content is None:
        return ""
    if not isinstance(content, str):
        return json.dumps(content)
    return content
