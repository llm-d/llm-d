#!/usr/bin/env python3
"""2-port interactive actor adapter + loopback tracing proxy for OpenCode.

Implements the exact same Agent Substrate interactive actor contract as
`actors/hermes/`:
  1. Port 80 (`POST /v1/chat/completions`, `GET /healthz`):
     - Validates `Authorization: Bearer <API_SERVER_KEY>` (constant-time).
     - Maps `X-Session-Id` (or `X-Hermes-Session-Id` fallback) -> OpenCode
       session ID (persisted atomically in `/data/opencode-sessions.json`).
     - Executes turns against local `opencode serve` (`127.0.0.1:4096`) under a
       per-actor lock so trace attribution is deterministic.
     - For non-streaming requests (`stream` false/omitted), returns an OpenAI
       `chat.completion` JSON response with the `X-Agent-Turn-Trace` header
       (`<= 6144` bytes, exact schema expected by `session-gateway`).
     - For streaming requests (`"stream": true`), subscribes to OpenCode's
       `GET /event` SSE bus before launching `POST /session/{id}/message` and
       streams OpenAI `chat.completion.chunk` text deltas,
       `event: agent.tool.progress` lifecycle frames, periodic `: keepalive`
       comments, `event: agent.turn.trace` (when `AGENT_TURN_TRACE=1`,
       bounded to `<= 64 KiB`), and `data: [DONE]`.
  2. Loopback port 8082 (`127.0.0.1:8082`):
     - Proxies OpenCode's outbound OpenAI calls (`/v1/...`) to `MODEL_BASE_URL`
       (preserving SSE streaming and buffered JSON transparently).
     - Injects `X-Session-Id` (and `X-Hermes-Session-Id` when provided) plus
       `x-llm-d-inference-objective`.
     - Records per-call wall-clock latency, routed endpoint headers, finish
       reason, and token usage onto the active turn trace.
  3. Port 8081 (`GET /ready`):
     - Returns HTTP 200 once `opencode serve` reports healthy on `/global/health`,
       and HTTP 503 otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import hmac
import json
import logging
import math
import os
import pathlib
import re
import signal
import sys
import tempfile
import time
from typing import Any, Literal
import urllib.parse
import uuid

import aiohttp
from aiohttp import web

LOGGER = logging.getLogger("opencode-adapter")

_SAFE_HEADER_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_FORWARDED_HEADERS = (
    ("x-session-id", "X-Session-Id"),
    ("x-hermes-session-id", "X-Hermes-Session-Id"),
    ("x-llm-d-inference-objective", "x-llm-d-inference-objective"),
)
_ROUTED_ENDPOINT_HEADERS = (
    "x-llm-d-endpoint",
    "x-selected-pod",
    "x-envoy-upstream-host",
    "x-upstream-host",
    "x-served-by",
)
_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
        "content-encoding",
        "accept-encoding",
    }
)
_MAX_TRACE_CALLS = 32
# Stay safely below aiohttp's 8190-byte default header limit and Envoy 8 KiB limits.
_MAX_TRACE_HEADER_BYTES = 6144
_MAX_TRACE_SSE_BYTES = 65536
_MAX_TOOL_LABEL_CHARS = 160
_EVENT_CONNECT_WAIT_SECONDS = 0.2
_EVENT_DRAIN_SECONDS = 0.05
_ABORT_TIMEOUT_SECONDS = 2.0
_EVENT_EOF = object()
_VLLM_MAX_TOKENS_OVERFLOW_RE = re.compile(
    r"maximum context length is (\d+) tokens and your request has (\d+) input tokens",
    re.IGNORECASE,
)
_MIN_RETRY_COMPLETION_TOKENS = 128


def clamp_max_tokens_for_overflow(
    outbound_body: bytes, error_body: bytes
) -> bytes | None:
    """Return a clamped JSON body if upstream rejected `max_tokens` for a valid remaining budget.

    vLLM rejects requests where `input_tokens + max_tokens > max_model_len` with HTTP 400.
    When at least `_MIN_RETRY_COMPLETION_TOKENS` remain, clamping `max_tokens` /
    `max_completion_tokens` to the exact remaining budget lets the call succeed without
    forcing an unnecessary compaction cycle. When fewer tokens remain, returns `None` so
    the 400 propagates and OpenCode compacts the conversation.
    """
    if not outbound_body or not error_body:
        return None
    error_text = error_body.decode("utf-8", errors="replace")
    match = _VLLM_MAX_TOKENS_OVERFLOW_RE.search(error_text)
    if not match:
        return None

    max_context = int(match.group(1))
    input_tokens = int(match.group(2))
    remaining = max_context - input_tokens
    if remaining < _MIN_RETRY_COMPLETION_TOKENS:
        return None

    try:
        parsed = json.loads(outbound_body.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None

    mutated = False
    for key in ("max_tokens", "max_completion_tokens"):
        val = parsed.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > remaining:
            parsed[key] = remaining
            mutated = True
    if not mutated:
        return None
    return json.dumps(parsed).encode("utf-8")


class AdapterConfigError(ValueError):
    """Raised when adapter environment configuration fails boundary validation."""


@dataclass(frozen=True)
class AdapterConfig:
    api_server_key: str
    model_base_url: str
    model_name: str = "Qwen/Qwen3-32B"
    api_host: str = "0.0.0.0"
    api_port: int = 80
    ready_host: str = "0.0.0.0"
    ready_port: int = 8081
    proxy_host: str = "127.0.0.1"
    proxy_port: int = 8082
    opencode_base_url: str = "http://127.0.0.1:4096"
    workspace_dir: str = "/workspace"
    session_map_path: str = "/data/opencode-sessions.json"
    turn_timeout_seconds: float = 600.0
    upstream_timeout_seconds: float = 600.0
    health_timeout_seconds: float = 2.0
    sse_keepalive_seconds: float = 15.0
    disable_thinking_default: bool = True

    def __post_init__(self) -> None:
        if not self.api_server_key.strip():
            raise AdapterConfigError("API_SERVER_KEY must not be empty")
        if not self.model_name.strip():
            raise AdapterConfigError("MODEL_NAME must not be empty")
        for label, url in (
            ("MODEL_BASE_URL", self.model_base_url),
            ("OPENCODE_BASE_URL", self.opencode_base_url),
        ):
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise AdapterConfigError(f"Invalid {label}: {url!r}")
        for label, port in (
            ("API_SERVER_PORT", self.api_port),
            ("READY_PORT", self.ready_port),
            ("PROXY_PORT", self.proxy_port),
        ):
            if not (1 <= port <= 65535):
                raise AdapterConfigError(f"{label} must be in 1..65535, got {port}")
        for label, val in (
            ("TURN_TIMEOUT_SECONDS", self.turn_timeout_seconds),
            ("UPSTREAM_TIMEOUT_SECONDS", self.upstream_timeout_seconds),
            ("HEALTH_TIMEOUT_SECONDS", self.health_timeout_seconds),
            ("SSE_KEEPALIVE_SECONDS", self.sse_keepalive_seconds),
        ):
            if not math.isfinite(val) or val <= 0:
                raise AdapterConfigError(f"{label} must be > 0, got {val!r}")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "AdapterConfig":
        src = os.environ if env is None else env

        def _parse_int(key: str, default: int) -> int:
            raw = src.get(key, "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise AdapterConfigError(f"{key} must be an integer, got {raw!r}") from exc

        def _parse_float(key: str, default: float) -> float:
            raw = src.get(key, "").strip()
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError as exc:
                raise AdapterConfigError(f"{key} must be a number, got {raw!r}") from exc

        disable_thinking_raw = src.get("DISABLE_THINKING_DEFAULT", "1").strip().lower()
        disable_thinking = disable_thinking_raw not in ("0", "false", "no", "off")

        return cls(
            api_server_key=src.get("API_SERVER_KEY", "").strip(),
            model_base_url=src.get("MODEL_BASE_URL", "").strip(),
            model_name=src.get("MODEL_NAME", "Qwen/Qwen3-32B").strip() or "Qwen/Qwen3-32B",
            api_host=src.get("API_SERVER_HOST", "0.0.0.0").strip() or "0.0.0.0",
            api_port=_parse_int("API_SERVER_PORT", 80),
            ready_host=src.get("READY_HOST", "0.0.0.0").strip() or "0.0.0.0",
            ready_port=_parse_int("READY_PORT", 8081),
            proxy_host=src.get("PROXY_HOST", "127.0.0.1").strip() or "127.0.0.1",
            proxy_port=_parse_int("PROXY_PORT", 8082),
            opencode_base_url=src.get("OPENCODE_BASE_URL", "http://127.0.0.1:4096").strip()
            or "http://127.0.0.1:4096",
            workspace_dir=src.get("WORKSPACE_DIR", "/workspace").strip() or "/workspace",
            session_map_path=src.get(
                "OPENCODE_SESSIONS_FILE", "/data/opencode-sessions.json"
            ).strip()
            or "/data/opencode-sessions.json",
            turn_timeout_seconds=_parse_float("TURN_TIMEOUT_SECONDS", 600.0),
            upstream_timeout_seconds=_parse_float("UPSTREAM_TIMEOUT_SECONDS", 600.0),
            health_timeout_seconds=_parse_float("HEALTH_TIMEOUT_SECONDS", 2.0),
            sse_keepalive_seconds=_parse_float("SSE_KEEPALIVE_SECONDS", 15.0),
            disable_thinking_default=disable_thinking,
        )


def sanitize_turn_headers(raw_headers: Any) -> dict[str, str]:
    """Validate and extract session/objective headers at the actor boundary."""
    lowered = {str(k).lower(): str(v) for k, v in raw_headers.items()}
    extracted: dict[str, str] = {}
    for lower_name, _ in _FORWARDED_HEADERS:
        val = (lowered.get(lower_name) or "").strip()
        if val and _SAFE_HEADER_RE.fullmatch(val):
            extracted[lower_name] = val
    return extracted


def verify_bearer_token(auth_header: str | None, expected_key: str) -> bool:
    """Constant-time Bearer token comparison."""
    if not auth_header:
        return False
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    token = parts[1].strip()
    if not token:
        return False
    return hmac.compare_digest(token.encode("utf-8"), expected_key.encode("utf-8"))


def extract_latest_user_prompt(payload: Any) -> str:
    """Extract the latest non-empty user message text from OpenAI `messages`."""
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty array")

    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            text = content.strip()
            if text:
                return text
        elif isinstance(content, list):
            chunks: list[str] = []
            for part in content:
                if (
                    isinstance(part, dict)
                    and part.get("type") == "text"
                    and isinstance(part.get("text"), str)
                ):
                    chunks.append(part["text"])
            text = "".join(chunks).strip()
            if text:
                return text
    raise ValueError("messages must contain a non-empty user message")


def extract_opencode_assistant_reply(data: Any) -> tuple[str, str | None, Any | None]:
    """Extract `(assistant_text, message_id, error)` from OpenCode `WithParts` JSON."""
    if not isinstance(data, dict):
        raise RuntimeError("OpenCode returned unexpected JSON root type")
    info = data.get("info") if isinstance(data.get("info"), dict) else {}
    parts = data.get("parts")
    text_chunks: list[str] = []
    if isinstance(parts, list):
        for part in parts:
            if (
                isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            ):
                text_chunks.append(part["text"])
    msg_id = str(info["id"]) if info.get("id") else None
    error = info.get("error")
    return "".join(text_chunks), msg_id, error


def _has_dotdot_path_segment(path: str) -> bool:
    """Return True if raw or percent-decoded path contains a `..` traversal segment."""
    for candidate in (path, urllib.parse.unquote(path)):
        if ".." in candidate.split("/"):
            return True
    return False


def build_upstream_url(model_base_url: str, req_path: str, query_string: str = "") -> str:
    """Join a loopback proxy path onto `MODEL_BASE_URL` without duplicating `/v1`."""
    base = model_base_url.rstrip("/")
    path = req_path if req_path.startswith("/") else f"/{req_path}"
    if _has_dotdot_path_segment(path):
        raise ValueError(f"Invalid proxy path with '..' segment: {req_path!r}")
    parsed_base = urllib.parse.urlparse(base)
    base_path = parsed_base.path.rstrip("/")

    if base_path and (path == base_path or path.startswith(base_path + "/")):
        rel = path[len(base_path) :]
    else:
        rel = path

    full = f"{base}{rel}"
    if query_string:
        return f"{full}?{query_string}"
    return full


def format_target_host(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    if not host:
        return ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = parsed.port
    scheme = (parsed.scheme or "").lower()
    default_port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    if port is not None and port != default_port:
        return f"{host}:{port}"
    return host


def _coerce_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and math.isfinite(val):
        return int(val)
    return None


def _parse_envoy_upstream_ms(headers: Any) -> float | None:
    raw = (headers.get("x-envoy-upstream-service-time") or "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
        if math.isfinite(val) and val >= 0.0:
            return round(val, 2)
    except ValueError:
        pass
    return None


def _extract_routed_endpoint(headers: Any) -> str | None:
    for header_name in _ROUTED_ENDPOINT_HEADERS:
        val = (headers.get(header_name) or "").strip()
        if val:
            return val
    return None


def _apply_completion_payload(entry: dict[str, Any], parsed: dict[str, Any]) -> None:
    if not entry.get("request_id") and parsed.get("id"):
        entry["request_id"] = str(parsed["id"])
    if parsed.get("model"):
        entry["model"] = str(parsed["model"])
    choices = parsed.get("choices")
    if (
        isinstance(choices, list)
        and choices
        and isinstance(choices[0], dict)
        and choices[0].get("finish_reason") is not None
    ):
        entry["finish_reason"] = str(choices[0]["finish_reason"])
    raw_usage = parsed.get("usage")
    if isinstance(raw_usage, dict):
        details = raw_usage.get("prompt_tokens_details")
        cached_tokens = (
            _coerce_int(details.get("cached_tokens"))
            if isinstance(details, dict)
            else None
        )
        entry["usage"] = {
            "prompt_tokens": _coerce_int(raw_usage.get("prompt_tokens")),
            "completion_tokens": _coerce_int(raw_usage.get("completion_tokens")),
            "total_tokens": _coerce_int(raw_usage.get("total_tokens")),
            "cached_tokens": cached_tokens,
        }


def turn_trace_enabled() -> bool:
    """Return True when `AGENT_TURN_TRACE` opts into streaming turn traces."""
    return (os.environ.get("AGENT_TURN_TRACE") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _coerce_finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        if math.isfinite(fval):
            return fval
    return None


def serialize_turn_trace(
    calls: list[dict[str, Any]],
    *,
    turn_server_ms: float,
    max_bytes: int = _MAX_TRACE_HEADER_BYTES,
) -> str:
    """Serialize `X-Agent-Turn-Trace` matching `actors/hermes/sitecustomize.py`."""
    snapshot = list(calls)
    inference_ms = round(
        sum(float(c.get("duration_ms") or 0.0) for c in snapshot), 2
    )
    actor_exec_ms = round(max(0.0, turn_server_ms - inference_ms), 2)
    payload: dict[str, Any] = {
        "turn_server_ms": turn_server_ms,
        "inference_ms": inference_ms,
        "actor_exec_ms": actor_exec_ms,
        "llm_call_count": len(snapshot),
        "calls": snapshot,
    }
    encoded = json.dumps(payload, separators=(",", ":"))
    if len(encoded.encode("utf-8")) <= max_bytes:
        return encoded

    trimmed = list(snapshot)
    while trimmed:
        trimmed.pop()
        payload["calls"] = trimmed
        payload["truncated"] = True
        encoded = json.dumps(payload, separators=(",", ":"))
        if len(encoded.encode("utf-8")) <= max_bytes:
            return encoded

    payload["calls"] = []
    payload["truncated"] = True
    return json.dumps(payload, separators=(",", ":"))


def _format_openai_chunk(
    *,
    completion_id: str,
    created: int,
    model: str,
    delta: dict[str, Any],
    finish_reason: str | None,
    usage: dict[str, int] | None = None,
) -> bytes:
    chunk: dict[str, Any] = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ],
    }
    if usage is not None:
        chunk["usage"] = usage
    return f"data: {json.dumps(chunk, separators=(',', ':'))}\n\n".encode("utf-8")


def _format_sse_event(event_name: str, payload: dict[str, Any]) -> bytes:
    encoded = json.dumps(payload, separators=(",", ":"))
    return f"event: {event_name}\ndata: {encoded}\n\n".encode("utf-8")


def _extract_tool_label(state: dict[str, Any]) -> str:
    """Build a concise single-line tool progress label (<= 160 chars)."""
    inp = state.get("input") if isinstance(state.get("input"), dict) else {}
    candidates = (
        state.get("title"),
        inp.get("command"),
        inp.get("description"),
        inp.get("filePath"),
        inp.get("path"),
    )
    for raw in candidates:
        if not isinstance(raw, str):
            continue
        clean = " ".join(raw.split())
        if not clean:
            continue
        if len(clean) > _MAX_TOOL_LABEL_CHARS:
            return clean[: _MAX_TOOL_LABEL_CHARS - 3].rstrip() + "..."
        return clean
    return ""


def _compute_tool_duration_ms(
    state: dict[str, Any],
    *,
    started_mono: float | None,
    now_mono: float,
) -> float:
    raw_time = state.get("time")
    if isinstance(raw_time, dict):
        start = _coerce_finite_float(raw_time.get("start"))
        end = _coerce_finite_float(raw_time.get("end"))
        if start is not None and end is not None and end >= start:
            return round(end - start, 2)
    if started_mono is not None:
        return round(max(0.0, (now_mono - started_mono) * 1000.0), 2)
    return 0.0


def _extract_event_session_id(props: dict[str, Any]) -> str | None:
    direct = props.get("sessionID")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    info = props.get("info")
    if isinstance(info, dict):
        sid = info.get("sessionID")
        if isinstance(sid, str) and sid.strip():
            return sid.strip()
    part = props.get("part")
    if isinstance(part, dict):
        sid = part.get("sessionID")
        if isinstance(sid, str) and sid.strip():
            return sid.strip()
    return None


class _SSEEventParser:
    """Incremental SSE frame parser decoding JSON objects from `GET /event`."""

    _MAX_BUF_BYTES = 1024 * 1024

    def __init__(self, *, max_buf_bytes: int = _MAX_BUF_BYTES) -> None:
        self._buf = bytearray()
        self._max_buf_bytes = max_buf_bytes
        self._data_lines: list[str] = []
        self._frame_bytes = 0
        self._dropping_frame = False

    def _reset_frame(self) -> None:
        self._data_lines.clear()
        self._frame_bytes = 0
        self._dropping_frame = False

    def _flush_frame(self) -> dict[str, Any] | None:
        if self._dropping_frame or not self._data_lines:
            self._reset_frame()
            return None
        raw = "\n".join(self._data_lines).strip()
        self._reset_frame()
        if not raw or raw == "[DONE]":
            return None
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(parsed, dict):
            return None
        if "type" not in parsed and isinstance(parsed.get("payload"), dict):
            inner = parsed["payload"]
            if "type" in inner:
                return inner
        return parsed

    def _process_raw_line(self, raw_line: bytes) -> dict[str, Any] | None:
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        if not raw_line:
            return self._flush_frame()
        if self._dropping_frame or raw_line.startswith(b":"):
            return None
        if self._frame_bytes + len(raw_line) > self._max_buf_bytes:
            self._data_lines.clear()
            self._frame_bytes = 0
            self._dropping_frame = True
            return None
        self._frame_bytes += len(raw_line)
        line = raw_line.decode("utf-8", errors="replace")
        if line.startswith("data:"):
            val = line[5:]
            if val.startswith(" "):
                val = val[1:]
            self._data_lines.append(val)
        return None

    def feed(self, chunk: bytes) -> list[dict[str, Any]]:
        if not chunk:
            return []
        self._buf.extend(chunk)
        events: list[dict[str, Any]] = []
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                if len(self._buf) > self._max_buf_bytes:
                    self._buf.clear()
                    self._data_lines.clear()
                    self._frame_bytes = 0
                    self._dropping_frame = True
                break
            raw_line = bytes(self._buf[:nl])
            del self._buf[: nl + 1]
            evt = self._process_raw_line(raw_line)
            if evt is not None:
                events.append(evt)
        return events

    def flush(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        if self._buf:
            raw_line = bytes(self._buf)
            self._buf.clear()
            evt = self._process_raw_line(raw_line)
            if evt is not None:
                events.append(evt)
        tail = self._flush_frame()
        if tail is not None:
            events.append(tail)
        return events


@dataclass
class _ToolCallState:
    phase: Literal["none", "running", "finished"] = "none"
    label: str = ""
    started_mono: float | None = None


class OpenCodeEventTranslator:
    """Pure state machine mapping OpenCode `GET /event` payloads to Hermes/OpenAI SSE frames."""

    def __init__(
        self,
        *,
        session_id: str,
        completion_id: str,
        created: int,
        model: str,
    ) -> None:
        self.session_id = session_id
        self.completion_id = completion_id
        self.created = created
        self.model = model
        self.assistant_message_ids: set[str] = set()
        self.user_message_ids: set[str] = set()
        self.part_types: dict[str, str] = {}
        self.tool_states: dict[str, _ToolCallState] = {}
        self.streamed_any_text: bool = False
        self.saw_session_idle: bool = False

    def format_text_chunk(self, text: str) -> bytes:
        return _format_openai_chunk(
            completion_id=self.completion_id,
            created=self.created,
            model=self.model,
            delta={"content": text},
            finish_reason=None,
        )

    def handle_event(self, event: dict[str, Any], *, now_mono: float) -> list[bytes]:
        event_type = event.get("type")
        props = event.get("properties")
        if not isinstance(event_type, str) or not isinstance(props, dict):
            return []

        evt_session_id = _extract_event_session_id(props)
        if evt_session_id != self.session_id:
            return []

        if event_type == "session.idle":
            if self.assistant_message_ids or self.user_message_ids:
                self.saw_session_idle = True
            return []

        if event_type == "session.status":
            status = props.get("status")
            if isinstance(status, dict):
                status_type = status.get("type")
                if status_type == "busy":
                    self.saw_session_idle = False
                elif status_type == "idle" and (
                    self.assistant_message_ids or self.user_message_ids
                ):
                    self.saw_session_idle = True
            return []

        if event_type == "message.updated":
            self.saw_session_idle = False
            info = props.get("info")
            if isinstance(info, dict):
                msg_id = str(info.get("id") or "").strip()
                role = str(info.get("role") or "").strip().lower()
                if msg_id:
                    if role == "assistant":
                        self.assistant_message_ids.add(msg_id)
                    elif role == "user":
                        self.user_message_ids.add(msg_id)
            return []

        if event_type == "message.part.updated":
            part = props.get("part")
            if not isinstance(part, dict):
                return []
            part_id = str(part.get("id") or "").strip()
            part_type = str(part.get("type") or "").strip()
            msg_id = str(part.get("messageID") or "").strip()
            if part_id and part_type:
                self.part_types[part_id] = part_type
            if msg_id and msg_id in self.user_message_ids:
                return []
            if part_type == "tool":
                return self._handle_tool_part(part, now_mono=now_mono)
            return []

        if event_type == "message.part.delta":
            msg_id = str(props.get("messageID") or "").strip()
            if not msg_id or msg_id in self.user_message_ids:
                return []
            if msg_id not in self.assistant_message_ids:
                return []
            if props.get("field") != "text":
                return []
            part_id = str(props.get("partID") or "").strip()
            part_type = self.part_types.get(part_id)
            if part_type != "text":
                return []
            delta = props.get("delta")
            if not isinstance(delta, str) or not delta:
                return []
            self.streamed_any_text = True
            return [self.format_text_chunk(delta)]

        return []

    def _handle_tool_part(
        self, part: dict[str, Any], *, now_mono: float
    ) -> list[bytes]:
        tool_name = str(part.get("tool") or "").strip()[:64] or "tool"
        call_id = str(part.get("callID") or part.get("id") or "").strip()[:128]
        if not call_id:
            call_id = f"tool-{len(self.tool_states) + 1}"

        state = part.get("state") if isinstance(part.get("state"), dict) else {}
        status = str(state.get("status") or "").strip().lower()
        label = _extract_tool_label(state)

        ts = self.tool_states.get(call_id)
        if ts is None:
            ts = _ToolCallState()
            self.tool_states[call_id] = ts

        if status in ("pending", "running"):
            if ts.phase == "finished":
                return []
            if ts.phase == "none":
                ts.phase = "running"
                ts.label = label
                ts.started_mono = now_mono
                return [
                    _format_sse_event(
                        "agent.tool.progress",
                        {
                            "tool": tool_name,
                            "label": label,
                            "toolCallId": call_id,
                            "status": "running",
                        },
                    )
                ]
            if not ts.label and label:
                ts.label = label
                return [
                    _format_sse_event(
                        "agent.tool.progress",
                        {
                            "tool": tool_name,
                            "label": label,
                            "toolCallId": call_id,
                            "status": "running",
                        },
                    )
                ]
            return []

        if status in ("completed", "error"):
            if ts.phase == "finished":
                return []
            ts.phase = "finished"
            effective_label = label or ts.label
            ts.label = effective_label
            duration_ms = _compute_tool_duration_ms(
                state, started_mono=ts.started_mono, now_mono=now_mono
            )
            is_error = status == "error"
            return [
                _format_sse_event(
                    "agent.tool.progress",
                    {
                        "tool": tool_name,
                        "label": effective_label,
                        "toolCallId": call_id,
                        "status": "error" if is_error else "completed",
                        "duration_ms": duration_ms,
                        "is_error": is_error,
                    },
                )
            ]

        return []


async def _stop_task(task: asyncio.Task[Any] | None) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        LOGGER.debug("Background streaming task ended with error", exc_info=True)


def _aggregate_completion_usage(calls: list[dict[str, Any]]) -> dict[str, int] | None:
    prompt_total = 0
    completion_total = 0
    saw_any = False
    for call in calls:
        usage = call.get("usage")
        if not isinstance(usage, dict):
            continue
        p = _coerce_int(usage.get("prompt_tokens"))
        c = _coerce_int(usage.get("completion_tokens"))
        if p is not None:
            prompt_total += p
            saw_any = True
        if c is not None:
            completion_total += c
            saw_any = True
    if not saw_any:
        return None
    return {
        "prompt_tokens": prompt_total,
        "completion_tokens": completion_total,
        "total_tokens": prompt_total + completion_total,
    }


class SSETraceTap:
    """Incremental SSE line parser updating one outbound LLM trace entry."""

    _MAX_LINE_BUF = 65536

    def __init__(self, entry: dict[str, Any], t0: float, *, parse_sse: bool) -> None:
        self._entry = entry
        self._t0 = t0
        self._parse_sse = parse_sse
        self._buf = bytearray()
        self._finished = False

    def feed(self, chunk: bytes) -> None:
        if not self._parse_sse or not chunk:
            return
        self._buf.extend(chunk)
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                if len(self._buf) > self._MAX_LINE_BUF:
                    self._buf.clear()
                break
            line = bytes(self._buf[:nl]).strip()
            del self._buf[: nl + 1]
            self._process_line(line)

    def _process_line(self, line: bytes) -> None:
        if not line.startswith(b"data:"):
            return
        payload_bytes = line[5:].strip()
        if not payload_bytes or payload_bytes == b"[DONE]":
            return
        try:
            parsed = json.loads(payload_bytes.decode("utf-8"))
        except Exception:
            return
        if isinstance(parsed, dict):
            _apply_completion_payload(self._entry, parsed)

    def finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        if self._parse_sse and self._buf:
            self._process_line(bytes(self._buf).strip())
            self._buf.clear()
        self._entry["duration_ms"] = round((time.monotonic() - self._t0) * 1000.0, 2)


class SessionMapStore:
    """Atomic JSON file mapping `X-Session-Id` / `X-Hermes-Session-Id` -> OpenCode session ID."""

    def __init__(self, path: str) -> None:
        self._path = pathlib.Path(path)
        self._data: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.is_file():
            return
        raw = self._path.read_text(encoding="utf-8").strip()
        if not raw:
            return
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise RuntimeError(f"Session map {self._path} must contain a JSON object")
        for k, v in parsed.items():
            if isinstance(k, str) and isinstance(v, str) and k and v:
                self._data[k] = v

    def get(self, session_key: str) -> str | None:
        return self._data.get(session_key)

    def put(self, session_key: str, opencode_session_id: str) -> None:
        self._data[session_key] = opencode_session_id
        self._flush()

    def _flush(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(self._data, indent=2, sort_keys=True) + "\n"
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{self._path.name}.", dir=str(self._path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
                tmp_f.write(serialized)
                tmp_f.flush()
                os.fsync(tmp_f.fileno())
            os.replace(tmp_path, self._path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise


class OpenCodeActorAdapter:
    """Coordinates `:80` chat API, `127.0.0.1:8082` tracing proxy, and `:8081` readiness."""

    def __init__(
        self,
        config: AdapterConfig,
        *,
        opencode_pid: int | None = None,
    ) -> None:
        self.config = config
        self.opencode_pid = opencode_pid
        self.sessions = SessionMapStore(config.session_map_path)
        self._turn_lock = asyncio.Lock()
        self._active_turn_headers: dict[str, str] = {}
        self._active_turn_calls: list[dict[str, Any]] | None = None
        self._http_client: aiohttp.ClientSession | None = None

    async def start(self) -> None:
        connector = aiohttp.TCPConnector(limit=64)
        self._http_client = aiohttp.ClientSession(connector=connector)

    async def close(self) -> None:
        if self._http_client is not None:
            await self._http_client.close()
            self._http_client = None

    @property
    def http_client(self) -> aiohttp.ClientSession:
        if self._http_client is None:
            raise RuntimeError("OpenCodeActorAdapter.start() has not been called")
        return self._http_client

    def create_api_app(self) -> web.Application:
        app = web.Application(client_max_size=16 * 1024 * 1024)
        app.router.add_get("/healthz", self.handle_healthz)
        app.router.add_post("/v1/chat/completions", self.handle_chat_completions)
        return app

    def create_ready_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/ready", self.handle_ready)
        return app

    def create_proxy_app(self) -> web.Application:
        app = web.Application(client_max_size=32 * 1024 * 1024)
        app.router.add_route("*", "/{path_info:.*}", self.handle_proxy)
        return app

    def _opencode_headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "x-opencode-directory": self.config.workspace_dir,
        }

    async def _check_opencode_health(self) -> tuple[bool, dict[str, Any] | str]:
        if self.opencode_pid is not None:
            try:
                os.kill(self.opencode_pid, 0)
            except ProcessLookupError:
                return False, f"opencode pid {self.opencode_pid} is not running"
            except PermissionError:
                pass

        url = f"{self.config.opencode_base_url.rstrip('/')}/global/health"
        timeout = aiohttp.ClientTimeout(total=self.config.health_timeout_seconds)
        try:
            async with self.http_client.get(url, timeout=timeout) as resp:
                if resp.status != 200:
                    return False, f"opencode /global/health returned HTTP {resp.status}"
                body = await resp.json()
                if isinstance(body, dict) and body.get("healthy") is True:
                    return True, body
                return False, f"opencode /global/health reported unhealthy: {body!r}"
        except Exception as exc:
            return False, str(exc)

    async def handle_healthz(self, request: web.Request) -> web.Response:
        del request
        return web.json_response({"status": "ok"})

    async def handle_ready(self, request: web.Request) -> web.Response:
        del request
        healthy, detail = await self._check_opencode_health()
        if healthy:
            return web.json_response({"ready": True, "opencode": detail}, status=200)
        return web.json_response({"ready": False, "error": detail}, status=503)

    async def _get_or_create_opencode_session(self, session_key: str) -> str:
        existing = self.sessions.get(session_key)
        if existing:
            return existing

        url = f"{self.config.opencode_base_url.rstrip('/')}/session"
        timeout = aiohttp.ClientTimeout(total=30.0)
        async with self.http_client.post(
            url,
            json={"title": session_key},
            headers=self._opencode_headers(),
            timeout=timeout,
        ) as resp:
            raw = await resp.text()
            if resp.status not in (200, 201):
                raise RuntimeError(
                    f"opencode POST /session failed with HTTP {resp.status}: {raw[:512]}"
                )
            data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not data["id"]:
            raise RuntimeError(f"opencode POST /session returned invalid body: {raw[:512]}")
        oc_id = data["id"]
        self.sessions.put(session_key, oc_id)
        return oc_id

    async def handle_chat_completions(self, request: web.Request) -> web.StreamResponse:
        if not verify_bearer_token(
            request.headers.get("Authorization"), self.config.api_server_key
        ):
            return web.json_response(
                {"error": {"message": "Unauthorized", "type": "authentication_error"}},
                status=401,
            )

        try:
            payload = await request.json()
            prompt = extract_latest_user_prompt(payload)
        except ValueError as exc:
            return web.json_response(
                {"error": {"message": str(exc), "type": "invalid_request_error"}},
                status=400,
            )
        except Exception:
            return web.json_response(
                {"error": {"message": "Invalid JSON body", "type": "invalid_request_error"}},
                status=400,
            )

        turn_headers = sanitize_turn_headers(request.headers)
        session_key = (
            turn_headers.get("x-session-id")
            or turn_headers.get("x-hermes-session-id")
            or "default"
        )

        if payload.get("stream") is True:
            return await self._handle_streaming_chat_completions(
                request,
                prompt=prompt,
                turn_headers=turn_headers,
                session_key=session_key,
            )

        async with self._turn_lock:
            trace_calls: list[dict[str, Any]] = []
            self._active_turn_headers = turn_headers
            self._active_turn_calls = trace_calls
            turn_start = time.monotonic()
            oc_session_id: str | None = None
            message_started = False
            message_completed = False
            try:
                oc_session_id = await self._get_or_create_opencode_session(session_key)
                msg_url = (
                    f"{self.config.opencode_base_url.rstrip('/')}"
                    f"/session/{urllib.parse.quote(oc_session_id, safe='')}/message"
                )
                msg_body = {
                    "model": {
                        "providerID": "llmd",
                        "modelID": self.config.model_name,
                    },
                    "parts": [{"type": "text", "text": prompt}],
                }
                timeout = aiohttp.ClientTimeout(total=self.config.turn_timeout_seconds)
                message_started = True
                async with self.http_client.post(
                    msg_url,
                    json=msg_body,
                    headers=self._opencode_headers(),
                    timeout=timeout,
                ) as resp:
                    raw_resp = await resp.text()
                    message_completed = True
                    if resp.status != 200:
                        LOGGER.error(
                            "opencode POST /session/%s/message returned HTTP %d: %s",
                            oc_session_id,
                            resp.status,
                            raw_resp[:512],
                        )
                        return web.json_response(
                            {
                                "error": {
                                    "message": f"OpenCode turn failed with HTTP {resp.status}",
                                    "details": raw_resp[:512],
                                    "type": "upstream_error",
                                }
                            },
                            status=502,
                        )
                try:
                    oc_payload = json.loads(raw_resp)
                    assistant_text, oc_msg_id, oc_error = extract_opencode_assistant_reply(
                        oc_payload
                    )
                except Exception as exc:
                    return web.json_response(
                        {
                            "error": {
                                "message": f"Malformed OpenCode response: {exc}",
                                "type": "upstream_error",
                            }
                        },
                        status=502,
                    )

                if oc_error:
                    LOGGER.error("opencode assistant error for %s: %r", session_key, oc_error)
                    return web.json_response(
                        {
                            "error": {
                                "message": f"OpenCode returned error: {oc_error}",
                                "type": "upstream_error",
                            }
                        },
                        status=502,
                    )

                turn_server_ms = round((time.monotonic() - turn_start) * 1000.0, 2)
                trace_header = serialize_turn_trace(
                    trace_calls, turn_server_ms=turn_server_ms
                )
                usage = _aggregate_completion_usage(trace_calls)
                completion: dict[str, Any] = {
                    "id": f"chatcmpl-{oc_msg_id or uuid.uuid4().hex}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": self.config.model_name,
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": assistant_text,
                            },
                            "finish_reason": "stop",
                        }
                    ],
                }
                if usage is not None:
                    completion["usage"] = usage

                return web.json_response(
                    completion,
                    status=200,
                    headers={"X-Agent-Turn-Trace": trace_header},
                )
            except asyncio.TimeoutError:
                LOGGER.error("OpenCode turn timed out for session %s", session_key)
                return web.json_response(
                    {"error": {"message": "OpenCode turn timed out", "type": "timeout_error"}},
                    status=504,
                )
            except Exception as exc:
                LOGGER.exception("OpenCode turn error for session %s", session_key)
                return web.json_response(
                    {"error": {"message": str(exc), "type": "upstream_error"}},
                    status=502,
                )
            finally:
                if oc_session_id is not None and message_started and not message_completed:
                    await self._abort_opencode_session(oc_session_id)
                self._active_turn_headers = {}
                self._active_turn_calls = None

    async def _abort_opencode_session(self, oc_session_id: str) -> None:
        """Best-effort abort of an active OpenCode session before releasing `_turn_lock`."""
        url = (
            f"{self.config.opencode_base_url.rstrip('/')}"
            f"/session/{urllib.parse.quote(oc_session_id, safe='')}/abort"
        )
        timeout = aiohttp.ClientTimeout(total=_ABORT_TIMEOUT_SECONDS)
        try:
            async with self.http_client.post(
                url,
                headers=self._opencode_headers(),
                timeout=timeout,
            ) as resp:
                if resp.status not in (200, 204):
                    raw = (await resp.text())[:256]
                    LOGGER.warning(
                        "opencode POST /session/%s/abort returned HTTP %d: %s",
                        oc_session_id,
                        resp.status,
                        raw,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning(
                "Best-effort abort failed for OpenCode session %s: %s",
                oc_session_id,
                exc,
            )

    async def _handle_streaming_chat_completions(
        self,
        request: web.Request,
        *,
        prompt: str,
        turn_headers: dict[str, str],
        session_key: str,
    ) -> web.StreamResponse:
        async with self._turn_lock:
            trace_calls: list[dict[str, Any]] = []
            self._active_turn_headers = turn_headers
            self._active_turn_calls = trace_calls
            turn_start = time.monotonic()

            stream_resp: web.StreamResponse | None = None
            stream_prepared = False
            event_cm: Any = None
            event_reader_task: asyncio.Task[None] | None = None
            message_task: asyncio.Task[tuple[int, str]] | None = None
            queue_get_task: asyncio.Task[Any] | None = None
            oc_session_id: str | None = None
            message_completed = False

            async def _emit_stream_error_and_done(
                message: str, error_type: str
            ) -> None:
                if stream_resp is None or not stream_prepared:
                    return
                try:
                    await stream_resp.write(
                        _format_sse_event(
                            "error",
                            {"error": {"message": message, "type": error_type}},
                        )
                    )
                    await stream_resp.write(b"data: [DONE]\n\n")
                    await stream_resp.write_eof()
                except (ConnectionResetError, aiohttp.ClientConnectionResetError):
                    pass

            try:
                oc_session_id = await self._get_or_create_opencode_session(session_key)

                event_url = f"{self.config.opencode_base_url.rstrip('/')}/event"
                event_headers = {
                    "Accept": "text/event-stream",
                    "x-opencode-directory": self.config.workspace_dir,
                }
                event_timeout = aiohttp.ClientTimeout(
                    total=None, sock_connect=10.0, sock_read=None
                )
                event_cm = self.http_client.get(
                    event_url, headers=event_headers, timeout=event_timeout
                )
                event_resp = await event_cm.__aenter__()
                if event_resp.status != 200:
                    err_body = (await event_resp.text())[:512]
                    await event_cm.__aexit__(None, None, None)
                    event_cm = None
                    LOGGER.error(
                        "opencode GET /event returned HTTP %d: %s",
                        event_resp.status,
                        err_body,
                    )
                    return web.json_response(
                        {
                            "error": {
                                "message": f"OpenCode event stream failed with HTTP {event_resp.status}",
                                "details": err_body,
                                "type": "upstream_error",
                            }
                        },
                        status=502,
                    )

                stream_resp = web.StreamResponse(
                    status=200,
                    headers={
                        "Content-Type": "text/event-stream; charset=utf-8",
                        "Cache-Control": "no-store",
                        "X-Accel-Buffering": "no",
                    },
                )
                await stream_resp.prepare(request)
                stream_prepared = True

                completion_id = f"chatcmpl-{uuid.uuid4().hex}"
                created = int(time.time())
                translator = OpenCodeEventTranslator(
                    session_id=oc_session_id,
                    completion_id=completion_id,
                    created=created,
                    model=self.config.model_name,
                )

                event_queue: asyncio.Queue[Any] = asyncio.Queue()
                connected_event = asyncio.Event()

                async def _read_opencode_events() -> None:
                    parser = _SSEEventParser()
                    try:
                        async for chunk in event_resp.content.iter_any():
                            for evt in parser.feed(chunk):
                                if evt.get("type") == "server.connected":
                                    connected_event.set()
                                    continue
                                await event_queue.put(evt)
                        for evt in parser.flush():
                            if evt.get("type") == "server.connected":
                                connected_event.set()
                                continue
                            await event_queue.put(evt)
                    finally:
                        await event_queue.put(_EVENT_EOF)

                event_reader_task = asyncio.create_task(
                    _read_opencode_events(),
                    name=f"opencode-events-{oc_session_id}",
                )

                try:
                    await asyncio.wait_for(
                        connected_event.wait(), timeout=_EVENT_CONNECT_WAIT_SECONDS
                    )
                except asyncio.TimeoutError:
                    pass

                msg_url = (
                    f"{self.config.opencode_base_url.rstrip('/')}"
                    f"/session/{urllib.parse.quote(oc_session_id, safe='')}/message"
                )
                msg_body = {
                    "model": {
                        "providerID": "llmd",
                        "modelID": self.config.model_name,
                    },
                    "parts": [{"type": "text", "text": prompt}],
                }

                async def _post_opencode_message() -> tuple[int, str]:
                    timeout = aiohttp.ClientTimeout(
                        total=self.config.turn_timeout_seconds
                    )
                    async with self.http_client.post(
                        msg_url,
                        json=msg_body,
                        headers=self._opencode_headers(),
                        timeout=timeout,
                    ) as resp:
                        return resp.status, await resp.text()

                message_task = asyncio.create_task(
                    _post_opencode_message(),
                    name=f"opencode-message-{oc_session_id}",
                )

                last_write_mono = time.monotonic()

                async def _write_stream(raw: bytes) -> None:
                    nonlocal last_write_mono
                    await stream_resp.write(raw)
                    last_write_mono = time.monotonic()

                await _write_stream(
                    _format_openai_chunk(
                        completion_id=completion_id,
                        created=created,
                        model=self.config.model_name,
                        delta={"role": "assistant"},
                        finish_reason=None,
                    )
                )

                event_eof = False

                async def _emit_event(evt: Any) -> None:
                    nonlocal event_eof
                    if evt is _EVENT_EOF:
                        event_eof = True
                        return
                    for frame in translator.handle_event(
                        evt, now_mono=time.monotonic()
                    ):
                        await _write_stream(frame)

                while not message_task.done():
                    if queue_get_task is not None and queue_get_task.done():
                        evt = queue_get_task.result()
                        queue_get_task = None
                        await _emit_event(evt)
                        continue

                    if queue_get_task is None and not event_eof:
                        drained_any = False
                        while not event_eof:
                            try:
                                evt = event_queue.get_nowait()
                            except asyncio.QueueEmpty:
                                break
                            drained_any = True
                            await _emit_event(evt)
                            if (
                                time.monotonic() - last_write_mono
                                >= self.config.sse_keepalive_seconds
                            ):
                                break
                        if drained_any:
                            continue

                    now_mono = time.monotonic()
                    if now_mono - last_write_mono >= self.config.sse_keepalive_seconds:
                        await _write_stream(b": keepalive\n\n")
                        continue
                    wait_timeout = max(
                        0.0,
                        self.config.sse_keepalive_seconds
                        - (now_mono - last_write_mono),
                    )
                    if event_eof:
                        done, _ = await asyncio.wait(
                            {message_task},
                            timeout=wait_timeout,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if not done:
                            await _write_stream(b": keepalive\n\n")
                        continue

                    if queue_get_task is None:
                        queue_get_task = asyncio.create_task(event_queue.get())
                    done, _ = await asyncio.wait(
                        {queue_get_task, message_task},
                        timeout=wait_timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done:
                        await _write_stream(b": keepalive\n\n")
                        continue

                    if queue_get_task in done:
                        evt = queue_get_task.result()
                        queue_get_task = None
                        await _emit_event(evt)

                if queue_get_task is not None:
                    if queue_get_task.done():
                        evt = queue_get_task.result()
                        queue_get_task = None
                        await _emit_event(evt)
                    else:
                        await _stop_task(queue_get_task)
                        queue_get_task = None

                msg_status, raw_resp = message_task.result()
                message_completed = True

                if msg_status == 200:
                    drain_deadline = time.monotonic() + _EVENT_DRAIN_SECONDS
                    while not translator.saw_session_idle and not event_eof:
                        while not event_queue.empty():
                            evt = event_queue.get_nowait()
                            if evt is _EVENT_EOF:
                                event_eof = True
                                break
                            for frame in translator.handle_event(
                                evt, now_mono=time.monotonic()
                            ):
                                await stream_resp.write(frame)
                            if translator.saw_session_idle:
                                break
                        if (
                            translator.saw_session_idle
                            or event_eof
                            or event_reader_task.done()
                        ):
                            break
                        remaining = drain_deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        try:
                            evt = await asyncio.wait_for(
                                event_queue.get(), timeout=remaining
                            )
                        except asyncio.TimeoutError:
                            break
                        if evt is _EVENT_EOF:
                            event_eof = True
                            break
                        for frame in translator.handle_event(
                            evt, now_mono=time.monotonic()
                        ):
                            await stream_resp.write(frame)

                await _stop_task(event_reader_task)
                event_reader_task = None
                if event_cm is not None:
                    await event_cm.__aexit__(None, None, None)
                    event_cm = None

                if msg_status != 200:
                    LOGGER.error(
                        "opencode POST /session/%s/message returned HTTP %d: %s",
                        oc_session_id,
                        msg_status,
                        raw_resp[:512],
                    )
                    await _emit_stream_error_and_done(
                        f"OpenCode turn failed with HTTP {msg_status}",
                        "upstream_error",
                    )
                    return stream_resp

                try:
                    oc_payload = json.loads(raw_resp)
                    assistant_text, _, oc_error = extract_opencode_assistant_reply(
                        oc_payload
                    )
                except Exception as exc:
                    await _emit_stream_error_and_done(
                        f"Malformed OpenCode response: {exc}",
                        "upstream_error",
                    )
                    return stream_resp

                if oc_error:
                    LOGGER.error(
                        "opencode assistant error for %s: %r", session_key, oc_error
                    )
                    await _emit_stream_error_and_done(
                        f"OpenCode returned error: {oc_error}",
                        "upstream_error",
                    )
                    return stream_resp

                if not translator.streamed_any_text and assistant_text:
                    await stream_resp.write(translator.format_text_chunk(assistant_text))

                usage = _aggregate_completion_usage(trace_calls)
                await stream_resp.write(
                    _format_openai_chunk(
                        completion_id=completion_id,
                        created=created,
                        model=self.config.model_name,
                        delta={},
                        finish_reason="stop",
                        usage=usage,
                    )
                )

                if turn_trace_enabled():
                    turn_server_ms = round((time.monotonic() - turn_start) * 1000.0, 2)
                    encoded_trace = serialize_turn_trace(
                        trace_calls,
                        turn_server_ms=turn_server_ms,
                        max_bytes=_MAX_TRACE_SSE_BYTES,
                    )
                    await stream_resp.write(
                        b"event: agent.turn.trace\ndata: "
                        + encoded_trace.encode("utf-8")
                        + b"\n\n"
                    )

                await stream_resp.write(b"data: [DONE]\n\n")
                await stream_resp.write_eof()
                return stream_resp
            except (ConnectionResetError, aiohttp.ClientConnectionResetError):
                LOGGER.info(
                    "Streaming client disconnected during turn for session %s",
                    session_key,
                )
                return stream_resp if stream_resp is not None else web.Response(status=499)
            except asyncio.TimeoutError:
                LOGGER.error("OpenCode streaming turn timed out for session %s", session_key)
                if not stream_prepared:
                    return web.json_response(
                        {
                            "error": {
                                "message": "OpenCode turn timed out",
                                "type": "timeout_error",
                            }
                        },
                        status=504,
                    )
                await _emit_stream_error_and_done(
                    "OpenCode turn timed out", "timeout_error"
                )
                return stream_resp
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOGGER.exception(
                    "OpenCode streaming turn error for session %s", session_key
                )
                if not stream_prepared:
                    return web.json_response(
                        {"error": {"message": str(exc), "type": "upstream_error"}},
                        status=502,
                    )
                await _emit_stream_error_and_done(str(exc), "upstream_error")
                return stream_resp
            finally:
                await _stop_task(queue_get_task)
                await _stop_task(message_task)
                await _stop_task(event_reader_task)
                if event_cm is not None:
                    try:
                        await event_cm.__aexit__(None, None, None)
                    except Exception:
                        pass
                if (
                    oc_session_id is not None
                    and message_task is not None
                    and not message_completed
                ):
                    await self._abort_opencode_session(oc_session_id)
                self._active_turn_headers = {}
                self._active_turn_calls = None

    def _prepare_proxy_body(
        self, method: str, path: str, raw_body: bytes
    ) -> tuple[bytes, str | None]:
        """Inspect and optionally normalize outbound `/chat/completions` JSON."""
        if method != "POST" or not path.endswith("/chat/completions") or not raw_body:
            return raw_body, None
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except Exception:
            return raw_body, None
        if not isinstance(parsed, dict):
            return raw_body, None

        req_model = str(parsed["model"]) if parsed.get("model") else None
        mutated = False

        if self.config.disable_thinking_default:
            ct_kwargs = parsed.get("chat_template_kwargs")
            if not isinstance(ct_kwargs, dict):
                ct_kwargs = {}
            if "enable_thinking" not in ct_kwargs:
                ct_kwargs["enable_thinking"] = False
                parsed["chat_template_kwargs"] = ct_kwargs
                mutated = True

        if parsed.get("stream") is True:
            stream_opts = parsed.get("stream_options")
            if not isinstance(stream_opts, dict):
                parsed["stream_options"] = {"include_usage": True}
                mutated = True
            elif "include_usage" not in stream_opts:
                stream_opts["include_usage"] = True
                mutated = True

        if mutated:
            return json.dumps(parsed).encode("utf-8"), req_model
        return raw_body, req_model

    async def handle_proxy(self, request: web.Request) -> web.StreamResponse:
        raw_path, _, raw_query = request.raw_path.partition("?")
        try:
            upstream_url = build_upstream_url(
                self.config.model_base_url,
                raw_path,
                raw_query or request.query_string,
            )
        except ValueError as exc:
            return web.json_response(
                {"error": {"message": str(exc), "type": "invalid_request_error"}},
                status=400,
            )
        upstream_path = urllib.parse.urlparse(upstream_url).path
        raw_body = await request.read()
        outbound_body, req_model = self._prepare_proxy_body(
            request.method, upstream_path, raw_body
        )

        outbound_headers: dict[str, str] = {}
        for k, v in request.headers.items():
            if k.lower() in _HOP_BY_HOP_HEADERS:
                continue
            outbound_headers[k] = v
        outbound_headers["Accept-Encoding"] = "identity"

        # Inject active turn routing headers (`X-Session-Id`, optional `X-Hermes-Session-Id`, `x-llm-d-inference-objective`).
        active_headers = dict(self._active_turn_headers)
        if "x-session-id" not in active_headers and "x-hermes-session-id" in active_headers:
            active_headers["x-session-id"] = active_headers["x-hermes-session-id"]
        existing_lower = {k.lower() for k in outbound_headers}
        for lower_name, canonical_name in _FORWARDED_HEADERS:
            val = active_headers.get(lower_name)
            if val and lower_name not in existing_lower:
                outbound_headers[canonical_name] = val

        trace_list = self._active_turn_calls
        should_trace = (
            trace_list is not None
            and request.method == "POST"
            and upstream_path.endswith("/chat/completions")
        )
        can_clamp_retry = (
            request.method == "POST"
            and upstream_path.endswith("/chat/completions")
            and bool(outbound_body)
        )
        timeout = aiohttp.ClientTimeout(total=self.config.upstream_timeout_seconds)
        current_body = outbound_body

        stream_resp: web.StreamResponse | None = None
        stream_prepared = False
        try:
            for attempt in range(2):
                started_at = time.time()
                t0 = time.monotonic()
                async with self.http_client.request(
                    request.method,
                    upstream_url,
                    headers=outbound_headers,
                    data=current_body if current_body else None,
                    timeout=timeout,
                    allow_redirects=False,
                ) as upstream:
                    resp_headers = {
                        k: v
                        for k, v in upstream.headers.items()
                        if k.lower() not in _HOP_BY_HOP_HEADERS
                    }
                    content_type = (upstream.headers.get("content-type") or "").lower()
                    is_sse = "text/event-stream" in content_type

                    entry: dict[str, Any] | None = None
                    if should_trace and trace_list is not None:
                        entry = {
                            "started_at": round(started_at, 3),
                            "duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
                            "status_code": int(upstream.status),
                            "target_host": format_target_host(upstream_url),
                            "path": upstream_path,
                            "model": req_model,
                            "request_id": (upstream.headers.get("x-request-id") or "").strip()
                            or None,
                            "routed_endpoint": _extract_routed_endpoint(upstream.headers),
                            "envoy_upstream_ms": _parse_envoy_upstream_ms(upstream.headers),
                            "finish_reason": None,
                            "usage": None,
                        }
                        if len(trace_list) < _MAX_TRACE_CALLS:
                            trace_list.append(entry)

                    if is_sse:
                        stream_resp = web.StreamResponse(
                            status=upstream.status,
                            headers=resp_headers,
                        )
                        await stream_resp.prepare(request)
                        stream_prepared = True
                        tap = (
                            SSETraceTap(entry, t0, parse_sse=True)
                            if entry is not None
                            else None
                        )
                        try:
                            async for chunk in upstream.content.iter_any():
                                if not chunk:
                                    continue
                                if tap is not None:
                                    tap.feed(chunk)
                                await stream_resp.write(chunk)
                        finally:
                            if tap is not None:
                                tap.finish()
                        await stream_resp.write_eof()
                        return stream_resp

                    resp_body = await upstream.read()
                    if entry is not None:
                        entry["duration_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
                        if resp_body and ("json" in content_type or not content_type):
                            try:
                                parsed_resp = json.loads(resp_body.decode("utf-8"))
                                if isinstance(parsed_resp, dict):
                                    _apply_completion_payload(entry, parsed_resp)
                            except Exception:
                                pass

                    if attempt == 0 and can_clamp_retry and upstream.status == 400:
                        clamped_body = clamp_max_tokens_for_overflow(
                            current_body, resp_body
                        )
                        if clamped_body is not None:
                            LOGGER.info(
                                "Clamping max_tokens after upstream HTTP 400 overflow and retrying once"
                            )
                            current_body = clamped_body
                            continue

                    return web.Response(
                        status=upstream.status,
                        body=resp_body,
                        headers=resp_headers,
                    )
        except asyncio.TimeoutError:
            LOGGER.error("Upstream llm-d timeout for %s %s", request.method, upstream_url)
            if stream_prepared and stream_resp is not None:
                stream_resp.force_close()
                if request.transport is not None:
                    request.transport.close()
                return stream_resp
            return web.json_response(
                {"error": {"message": "Upstream llm-d timed out", "type": "timeout_error"}},
                status=504,
            )
        except Exception as exc:
            LOGGER.error(
                "Upstream llm-d error for %s %s: %s", request.method, upstream_url, exc
            )
            if stream_prepared and stream_resp is not None:
                stream_resp.force_close()
                if request.transport is not None:
                    request.transport.close()
                return stream_resp
            return web.json_response(
                {"error": {"message": f"Upstream llm-d error: {exc}", "type": "upstream_error"}},
                status=502,
            )


def _terminate_child_process(pid: int | None, *, grace_seconds: float = 5.0) -> None:
    if pid is None or pid <= 0:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError as exc:
        LOGGER.warning("Failed to send SIGTERM to opencode pid %d: %s", pid, exc)
        return

    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        try:
            waited_pid, _ = os.waitpid(pid, os.WNOHANG)
            if waited_pid == pid:
                return
        except ChildProcessError:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
        time.sleep(0.1)

    try:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
    except (ProcessLookupError, ChildProcessError):
        pass


async def _watch_child_process(pid: int, stop_event: asyncio.Event, exit_code_box: list[int]) -> None:
    """Trigger immediate fail-fast exit if `opencode serve` crashes unexpectedly."""
    while not stop_event.is_set():
        try:
            waited_pid, status = os.waitpid(pid, os.WNOHANG)
            if waited_pid == pid:
                LOGGER.error("opencode serve (pid %d) exited unexpectedly (status=%d)", pid, status)
                exit_code_box[0] = 1
                stop_event.set()
                return
        except ChildProcessError:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                LOGGER.error("opencode serve (pid %d) is no longer running", pid)
                exit_code_box[0] = 1
                stop_event.set()
                return
        await asyncio.sleep(1.0)


async def run_adapter(config: AdapterConfig, *, opencode_pid: int | None = None) -> int:
    adapter = OpenCodeActorAdapter(config, opencode_pid=opencode_pid)
    await adapter.start()

    runners: list[web.AppRunner] = []
    specs = (
        ("api", adapter.create_api_app(), config.api_host, config.api_port),
        ("ready", adapter.create_ready_app(), config.ready_host, config.ready_port),
        ("proxy", adapter.create_proxy_app(), config.proxy_host, config.proxy_port),
    )

    stop_event = asyncio.Event()
    exit_code_box = [0]
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    watcher_task: asyncio.Task[None] | None = None
    try:
        for name, app, host, port in specs:
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            runners.append(runner)
            site = web.TCPSite(runner, host, port)
            await site.start()
            LOGGER.info("Listening [%s] on %s:%d", name, host, port)

        if opencode_pid is not None:
            watcher_task = asyncio.create_task(
                _watch_child_process(opencode_pid, stop_event, exit_code_box),
                name="opencode-watchdog",
            )

        await stop_event.wait()
    finally:
        if watcher_task is not None and not watcher_task.done():
            watcher_task.cancel()
            try:
                await watcher_task
            except asyncio.CancelledError:
                pass
        for runner in reversed(runners):
            await runner.cleanup()
        await adapter.close()
        _terminate_child_process(opencode_pid)

    return exit_code_box[0]


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = argparse.ArgumentParser(description="OpenCode interactive actor adapter")
    parser.add_argument(
        "--opencode-pid",
        type=int,
        default=None,
        help="PID of background `opencode serve` process to supervise and stop on SIGTERM",
    )
    args = parser.parse_args(argv)
    config = AdapterConfig.from_env()
    return asyncio.run(run_adapter(config, opencode_pid=args.opencode_pid))


if __name__ == "__main__":
    sys.exit(main())
