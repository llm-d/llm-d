"""Propagate Hermes session and llm-d tier headers directly to the llm-d Router.

Upstream Hermes Agent (`gateway/platforms/api_server.py`) uses `X-Hermes-Session-Id`
to select its local SQLite conversation store, then issues an OpenAI-compatible
chat completion via `httpx`. This lightweight `sitecustomize` hook lets Hermes
sandboxes talk directly to the llm-d Router (`MODEL_BASE_URL`) with no proxy:
  1. Answers `agent-warmup` golden-snapshot turns in-process inside `httpx` so
     no GPU/TPU capacity is needed at snapshot build time and zero TCP sockets
     are frozen into the gVisor checkpoint. Session IDs starting with
     `agent-warmup` are reserved for this. While the warm-up is still running
     (until `warmup.py` writes `WARMUP_DONE_FILE`), any request whose body
     carries the marker is answered the same way; afterwards a real
     conversation that merely mentions the marker is sent to llm-d as usual.
  2. Captures validated inbound `X-Session-Id`, `X-Hermes-Session-Id`, and
     `x-llm-d-inference-objective` headers on the `aiohttp` request context
     (including worker-thread handoffs via `run_in_executor`), bridges
     `X-Session-Id` onto `X-Hermes-Session-Id` for Hermes's local session
     store when `X-Hermes-Session-Id` is absent, and attaches the captured
     headers only to outbound `httpx` requests matching `MODEL_BASE_URL`'s
     scheme (`http`/`https`), host, and port (failing closed when
     `MODEL_BASE_URL` is unset).
  3. Defaults `chat_template_kwargs.enable_thinking = False` on outbound
     `/chat/completions` payloads targeting `MODEL_BASE_URL` so reasoning-
     default models (`Qwen/Qwen3-32B`) emit concise visible replies within
     per-turn `max_tokens` budgets.
  4. When `AGENT_TURN_TRACE=1` (off by default), records empirically measured
     wall-clock latency, routing headers, finish reasons, and token usage for
     every non-warmup outbound LLM call in a turn (streaming SSE or JSON),
     requests uncompressed upstream SSE (`Accept-Encoding: identity`), and
     attaches a bounded `X-Agent-Turn-Trace` JSON header (<= 6144 bytes) on
     non-streaming `/v1/chat/completions` responses or emits an
     `event: agent.turn.trace` SSE frame right before `data: [DONE]` on
     streaming responses.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import math
import os
import re
import sys
import threading
import time
import urllib.parse
from typing import Any

_WARMUP_MARKER = "agent-warmup"
_WARMUP_BYTES = _WARMUP_MARKER.encode("utf-8")
# Written by warmup.py when the warm-up turns are done. It is part of the golden
# snapshot's root filesystem, so it exists in every actor restored from it.
_WARMUP_DONE_FILE = os.environ.get("WARMUP_DONE_FILE", "/tmp/agent-warmup-done")
_SAFE_HEADER_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SESSION_ID_HEADERS = (
    "x-session-id",
    "x-hermes-session-id",
)
_FORWARDED_HEADERS = (
    *_SESSION_ID_HEADERS,
    "x-llm-d-inference-objective",
)
_ROUTED_ENDPOINT_HEADERS = (
    "x-llm-d-endpoint",
    "x-selected-pod",
    "x-envoy-upstream-host",
    "x-upstream-host",
    "x-served-by",
)
_MAX_TRACE_CALLS = 32
# Stay safely below aiohttp's 8190-byte default header field limit and Envoy 8 KiB limits.
_MAX_TRACE_HEADER_BYTES = 6144
_MAX_TRACE_SSE_BYTES = 65536
_SSE_DONE_MARKERS = (b"data: [DONE]\n\n", b"data: [DONE]\r\n\r\n")


class _TurnTraceState:
    """Per-turn trace context linking recorded LLM calls, start time, and SSE emission."""

    __slots__ = (
        "calls",
        "turn_start",
        "sse_emitted",
        "dropped_count",
        "dropped_duration_ms",
    )

    def __init__(self, calls: list[dict[str, Any]], turn_start: float) -> None:
        self.calls = calls
        self.turn_start = turn_start
        self.sse_emitted = False
        self.dropped_count = 0
        self.dropped_duration_ms = 0.0


_TURN_HEADERS: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar(
    "llmd_agent_turn_headers", default={}
)
_TURN_TRACE: contextvars.ContextVar[list[dict[str, Any]] | None] = (
    contextvars.ContextVar("llmd_agent_turn_trace", default=None)
)
_TURN_TRACE_STATE: contextvars.ContextVar[_TurnTraceState | None] = (
    contextvars.ContextVar("llmd_agent_turn_trace_state", default=None)
)
_TRACE_APPEND_LOCK = threading.Lock()


def _turn_trace_enabled() -> bool:
    return (os.environ.get("AGENT_TURN_TRACE") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _sanitize_headers(raw_headers) -> dict[str, str]:
    extracted: dict[str, str] = {}
    lowered: dict[str, Any] = {}
    for k, v in raw_headers.items():
        lowered.setdefault(str(k).lower(), v)
    for name in _FORWARDED_HEADERS:
        val = (lowered.get(name) or "").strip()
        if val and _SAFE_HEADER_RE.fullmatch(val):
            extracted[name] = val
    return extracted


def _is_warmup_session(headers: dict[str, str]) -> bool:
    return any(
        headers.get(name, "").startswith(_WARMUP_MARKER)
        for name in _SESSION_ID_HEADERS
    )


def _format_target_host(url) -> str:
    host = str(getattr(url, "host", "") or "")
    if not host:
        return ""
    port = getattr(url, "port", None)
    scheme = str(getattr(url, "scheme", "") or "").lower()
    default_port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    if port is not None and port != default_port:
        return f"{host}:{port}"
    return host


def _normalize_host_port(
    scheme: str, host: str | None, port: int | None
) -> tuple[str, str, int] | None:
    if not host:
        return None
    scheme_l = (scheme or "").lower()
    if scheme_l == "http":
        port = 80 if port is None else port
    elif scheme_l == "https":
        port = 443 if port is None else port
    else:
        return None
    return (scheme_l, host.lower(), port)


def _model_base_target() -> tuple[str, str, int] | None:
    raw = (os.environ.get("MODEL_BASE_URL") or "").strip()
    if not raw:
        return None
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError:
        return None
    return _normalize_host_port(parsed.scheme, parsed.hostname, port)


def _request_target(url) -> tuple[str, str, int] | None:
    host = getattr(url, "host", None)
    scheme = getattr(url, "scheme", None)
    port = getattr(url, "port", None)
    if host:
        return _normalize_host_port(str(scheme or ""), str(host), port)
    raw = str(getattr(url, "raw", url) or "")
    if not raw:
        return None
    try:
        parsed = urllib.parse.urlsplit(raw)
        p_port = parsed.port
    except ValueError:
        return None
    return _normalize_host_port(parsed.scheme, parsed.hostname, p_port)


def _is_model_target(request) -> bool:
    """Return True only when `request.url` matches `MODEL_BASE_URL`'s scheme, host, and port.

    Fails closed (returns False) when `MODEL_BASE_URL` is unset or unparseable so
    session/tier headers, body rewrites, and tracing never leak to other hosts.
    """
    target = _model_base_target()
    if target is None:
        return False
    req_target = _request_target(getattr(request, "url", None))
    return req_target is not None and req_target == target


def _coerce_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and math.isfinite(val):
        return int(val)
    return None


def _parse_envoy_upstream_ms(headers) -> float | None:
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


def _extract_routed_endpoint(headers) -> str | None:
    for header_name in _ROUTED_ENDPOINT_HEADERS:
        val = (headers.get(header_name) or "").strip()
        if val:
            return val
    return None


def _apply_completion_payload(entry: dict[str, Any], parsed: dict[str, Any]) -> None:
    # Preserve the router's `x-request-id` response header when present; only
    # fall back to the completion `id` from the JSON/SSE body when absent.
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


class _SSETraceTap:
    """Zero-copy-friendly incremental SSE line parser updating one call entry."""

    _MAX_LINE_BUF = 65536

    def __init__(
        self,
        entry: dict[str, Any],
        t0: float,
        *,
        parse_sse: bool,
        trace_state: _TurnTraceState | None = None,
        dropped: bool = False,
    ) -> None:
        self._entry = entry
        self._t0 = t0
        self._parse_sse = parse_sse
        self._trace_state = trace_state
        self._dropped = dropped
        self._recorded_duration_ms = float(entry.get("duration_ms") or 0.0)
        self._buf = bytearray()
        self._finished = False

    def feed(self, chunk: bytes) -> None:
        if not self._parse_sse or not chunk:
            return
        try:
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
        except Exception:
            pass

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
            with _TRACE_APPEND_LOCK:
                _apply_completion_payload(self._entry, parsed)

    def finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        try:
            if self._parse_sse and self._buf:
                self._process_line(bytes(self._buf).strip())
                self._buf.clear()
            duration_ms = round((time.monotonic() - self._t0) * 1000.0, 2)
            with _TRACE_APPEND_LOCK:
                if self._dropped:
                    if self._trace_state is not None:
                        self._trace_state.dropped_duration_ms += (
                            duration_ms - self._recorded_duration_ms
                        )
                else:
                    self._entry["duration_ms"] = duration_ms
        except Exception:
            pass


def _record_dropped_call(
    trace_state: _TurnTraceState | None, duration_ms: float
) -> None:
    if trace_state is not None:
        trace_state.dropped_count += 1
        trace_state.dropped_duration_ms += duration_ms


def _attach_trace_entry(
    httpx_mod,
    trace_list: list[dict[str, Any]],
    request,
    response,
    *,
    req_model: str | None,
    started_at: float,
    t0: float,
    is_async: bool,
    trace_state: _TurnTraceState | None = None,
) -> None:
    try:
        headers = response.headers
        duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
        entry: dict[str, Any] = {
            "started_at": round(started_at, 3),
            "duration_ms": duration_ms,
            "status_code": int(response.status_code),
            "target_host": _format_target_host(request.url),
            "path": str(request.url.path),
            "model": req_model,
            "request_id": (headers.get("x-request-id") or "").strip() or None,
            # `routed_endpoint` stays None unless the router emits an endpoint
            # header (the guide's default router does not emit one).
            "routed_endpoint": _extract_routed_endpoint(headers),
            # `x-envoy-upstream-service-time` may reflect Agent Substrate's
            # egress proxy rather than only the llm-d Router.
            "envoy_upstream_ms": _parse_envoy_upstream_ms(headers),
            "finish_reason": None,
            "usage": None,
        }

        content_type = (headers.get("content-type") or "").lower()
        content_encoding = (headers.get("content-encoding") or "").strip().lower()
        is_closed = bool(getattr(response, "is_closed", False))

        if not is_closed:
            with _TRACE_APPEND_LOCK:
                is_dropped = len(trace_list) >= _MAX_TRACE_CALLS
                if is_dropped:
                    _record_dropped_call(trace_state, duration_ms)
                else:
                    trace_list.append(entry)
            parse_sse = (
                not is_dropped
                and "text/event-stream" in content_type
                and content_encoding in ("", "identity")
            )
            tap = _SSETraceTap(
                entry,
                t0,
                parse_sse=parse_sse,
                trace_state=trace_state,
                dropped=is_dropped,
            )
            inner_stream = getattr(response, "stream", None)
            async_stream_cls = getattr(httpx_mod, "AsyncByteStream", None)
            sync_stream_cls = getattr(httpx_mod, "SyncByteStream", None)
            if (
                is_async
                and async_stream_cls is not None
                and isinstance(inner_stream, async_stream_cls)
            ):
                class _TracingAsyncStream(async_stream_cls):
                    async def __aiter__(self):
                        try:
                            async for chunk in inner_stream:
                                tap.feed(chunk)
                                yield chunk
                        finally:
                            tap.finish()

                    async def aclose(self) -> None:
                        tap.finish()
                        await inner_stream.aclose()

                response.stream = _TracingAsyncStream()
            elif (
                not is_async
                and sync_stream_cls is not None
                and isinstance(inner_stream, sync_stream_cls)
            ):
                class _TracingSyncStream(sync_stream_cls):
                    def __iter__(self):
                        try:
                            for chunk in inner_stream:
                                tap.feed(chunk)
                                yield chunk
                        finally:
                            tap.finish()

                    def close(self) -> None:
                        tap.finish()
                        inner_stream.close()

                response.stream = _TracingSyncStream()
            return

        with _TRACE_APPEND_LOCK:
            if len(trace_list) >= _MAX_TRACE_CALLS:
                _record_dropped_call(trace_state, duration_ms)
                return

        if (
            "text/event-stream" not in content_type
            and ("json" in content_type or not content_type)
        ):
            try:
                raw_content = response.content
                if raw_content:
                    parsed = json.loads(raw_content.decode("utf-8"))
                    if isinstance(parsed, dict):
                        _apply_completion_payload(entry, parsed)
            except Exception:
                pass
        elif (
            "text/event-stream" in content_type
            and content_encoding in ("", "identity")
        ):
            tap = _SSETraceTap(entry, t0, parse_sse=True)
            tap.feed(getattr(response, "content", b"") or b"")
            tap.finish()

        with _TRACE_APPEND_LOCK:
            if len(trace_list) < _MAX_TRACE_CALLS:
                trace_list.append(entry)
            else:
                _record_dropped_call(trace_state, entry["duration_ms"])
    except Exception:
        # Tracing must never interfere with returning the LLM response.
        pass


def _serialize_turn_trace(
    calls: list[dict[str, Any]],
    *,
    turn_server_ms: float,
    max_bytes: int = _MAX_TRACE_HEADER_BYTES,
    state: _TurnTraceState | None = None,
    dropped_count: int = 0,
    dropped_duration_ms: float = 0.0,
) -> str:
    with _TRACE_APPEND_LOCK:
        snapshot = [dict(c) for c in calls]
        if state is not None:
            dropped_cnt = state.dropped_count
            dropped_ms = state.dropped_duration_ms
        else:
            dropped_cnt = dropped_count
            dropped_ms = dropped_duration_ms
    inference_ms = round(
        sum(float(c.get("duration_ms") or 0.0) for c in snapshot) + dropped_ms, 2
    )
    actor_exec_ms = round(max(0.0, turn_server_ms - inference_ms), 2)
    payload: dict[str, Any] = {
        "turn_server_ms": turn_server_ms,
        "inference_ms": inference_ms,
        "actor_exec_ms": actor_exec_ms,
        "llm_call_count": len(snapshot) + dropped_cnt,
        "calls": snapshot,
    }
    if dropped_cnt > 0:
        payload["truncated"] = True
    encoded = json.dumps(payload, separators=(",", ":"))
    if len(encoded.encode("utf-8")) <= max_bytes:
        return encoded

    # Trim trailing call details cleanly while keeping exact turn totals.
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


def _inject_sse_turn_trace(
    resp,
    data: Any,
    state: _TurnTraceState | None,
) -> bytes | None:
    """Return rewritten SSE bytes with `event: agent.turn.trace` before `[DONE]`, or None.

    Assumes `data: [DONE]\\n\\n` (or `\\r\\n\\r\\n`) arrives intact in a single
    `response.write(...)` call, as emitted by pinned Hermes `5ffbea8`.
    """
    if state is None or state.sse_emitted:
        return None
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return None
    if not getattr(resp, "prepared", False):
        return None

    ct = (getattr(resp, "content_type", "") or "").lower()
    if not ct and hasattr(resp, "headers"):
        ct = (resp.headers.get("content-type") or "").lower()
    if "text/event-stream" not in ct:
        return None

    data_bytes = bytes(data)
    marker = None
    for candidate in _SSE_DONE_MARKERS:
        if candidate in data_bytes:
            marker = candidate
            break
    if marker is None:
        return None

    state.sse_emitted = True
    turn_server_ms = round((time.monotonic() - state.turn_start) * 1000.0, 2)
    encoded = _serialize_turn_trace(
        state.calls,
        turn_server_ms=turn_server_ms,
        max_bytes=_MAX_TRACE_SSE_BYTES,
        state=state,
    )
    trace_frame = (
        b"event: agent.turn.trace\ndata: " + encoded.encode("utf-8") + b"\n\n"
    )
    prefix, suffix = data_bytes.split(marker, 1)
    return prefix + trace_frame + marker + suffix


def _set_identity_accept_encoding(request) -> None:
    """Request uncompressed upstream responses so `_SSETraceTap` can parse SSE frames."""
    headers = getattr(request, "headers", None)
    if headers is None:
        return
    for key in list(headers.keys()):
        if str(key).lower() == "accept-encoding" and key != "accept-encoding":
            try:
                del headers[key]
            except Exception:
                pass
    headers["accept-encoding"] = "identity"


def _install_context_executor_propagation() -> None:
    orig_run_in_executor = asyncio.BaseEventLoop.run_in_executor
    if getattr(orig_run_in_executor, "_llmd_trace_wrapped", False):
        return

    @functools.wraps(orig_run_in_executor)
    def _wrapped_run_in_executor(self, executor, func, *args):
        ctx = contextvars.copy_context()
        return orig_run_in_executor(self, executor, ctx.run, func, *args)

    _wrapped_run_in_executor._llmd_trace_wrapped = True  # type: ignore[attr-defined]
    asyncio.BaseEventLoop.run_in_executor = _wrapped_run_in_executor  # type: ignore[assignment]


def _install_aiohttp_hook() -> None:
    import aiohttp.web  # type: ignore[import-not-found]

    @aiohttp.web.middleware
    async def _llmd_header_middleware(request, handler):
        headers = _sanitize_headers(request.headers)
        is_warmup = _is_warmup_session(headers)
        should_trace = (
            _turn_trace_enabled()
            and request.method == "POST"
            and request.path.endswith("/v1/chat/completions")
            and not is_warmup
        )
        if not headers and not should_trace:
            return await handler(request)

        header_token = _TURN_HEADERS.set(headers) if headers else None
        trace_calls: list[dict[str, Any]] | None = None
        trace_token = None
        state_token = None
        turn_start = 0.0
        if should_trace:
            trace_calls = []
            turn_start = time.monotonic()
            trace_state = _TurnTraceState(calls=trace_calls, turn_start=turn_start)
            trace_token = _TURN_TRACE.set(trace_calls)
            state_token = _TURN_TRACE_STATE.set(trace_state)

        try:
            if (
                "x-session-id" in headers
                and not any(
                    str(k).lower() == "x-hermes-session-id"
                    for k in request.headers
                )
                and hasattr(request, "clone")
            ):
                merged_headers = (
                    request.headers.copy()
                    if hasattr(request.headers, "copy")
                    else dict(request.headers)
                )
                merged_headers["X-Hermes-Session-Id"] = headers["x-session-id"]
                request = request.clone(headers=merged_headers)
            resp = await handler(request)
            if (
                should_trace
                and trace_calls is not None
                and hasattr(resp, "headers")
                and not getattr(resp, "prepared", False)
            ):
                turn_server_ms = round(
                    (time.monotonic() - turn_start) * 1000.0, 2
                )
                resp.headers["X-Agent-Turn-Trace"] = _serialize_turn_trace(
                    trace_calls,
                    turn_server_ms=turn_server_ms,
                    state=trace_state,
                )
            return resp
        finally:
            if state_token is not None:
                _TURN_TRACE_STATE.reset(state_token)
            if trace_token is not None:
                _TURN_TRACE.reset(trace_token)
            if header_token is not None:
                _TURN_HEADERS.reset(header_token)

    orig_init = aiohttp.web.Application.__init__
    if not getattr(orig_init, "_llmd_trace_wrapped", False):

        @functools.wraps(orig_init)
        def _wrapped_init(self, *args, **kwargs):
            middlewares = list(kwargs.get("middlewares") or ())
            middlewares.insert(0, _llmd_header_middleware)
            kwargs["middlewares"] = middlewares
            orig_init(self, *args, **kwargs)

        _wrapped_init._llmd_trace_wrapped = True  # type: ignore[attr-defined]
        aiohttp.web.Application.__init__ = _wrapped_init  # type: ignore[assignment]

    stream_resp_cls = getattr(aiohttp.web, "StreamResponse", None)
    if stream_resp_cls is not None and hasattr(stream_resp_cls, "write"):
        orig_write = stream_resp_cls.write
        if not getattr(orig_write, "_llmd_trace_wrapped", False):

            @functools.wraps(orig_write)
            async def _wrapped_stream_write(self, data):
                try:
                    state = _TURN_TRACE_STATE.get()
                    if state is not None and _turn_trace_enabled():
                        rewritten = _inject_sse_turn_trace(self, data, state)
                        if rewritten is not None:
                            data = rewritten
                except Exception:
                    # Tracing must never break the SSE stream.
                    pass
                return await orig_write(self, data)

            _wrapped_stream_write._llmd_trace_wrapped = True  # type: ignore[attr-defined]
            stream_resp_cls.write = _wrapped_stream_write  # type: ignore[assignment]


def _make_warmup_response(httpx_mod, request, raw_body: bytes = b""):
    now = int(time.time())
    default_model = os.environ.get("MODEL_NAME", "Qwen/Qwen3-32B")
    if request.method == "GET" and request.url.path.endswith("/models"):
        return httpx_mod.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "object": "list",
                "data": [
                    {
                        "id": default_model,
                        "object": "model",
                        "owned_by": "llm-d",
                        "max_model_len": 65536,
                    }
                ],
            },
            request=request,
        )

    stream = False
    model = default_model
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
        if isinstance(parsed, dict):
            stream = bool(parsed.get("stream"))
            model = str(parsed.get("model") or default_model)
    except Exception:
        pass

    usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
    if stream:
        first = json.dumps(
            {
                "id": f"chatcmpl-warmup-{now}",
                "object": "chat.completion.chunk",
                "created": now,
                "model": model,
                "choices": [
                    {"index": 0, "delta": {"role": "assistant", "content": "OK"}}
                ],
            }
        )
        final = json.dumps(
            {
                "id": f"chatcmpl-warmup-{now}",
                "object": "chat.completion.chunk",
                "created": now,
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": usage,
            }
        )
        sse = f"data: {first}\n\ndata: {final}\n\ndata: [DONE]\n\n".encode("utf-8")
        return httpx_mod.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse,
            request=request,
        )

    return httpx_mod.Response(
        200,
        headers={"content-type": "application/json"},
        json={
            "id": f"chatcmpl-warmup-{now}",
            "object": "chat.completion",
            "created": now,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "OK"},
                }
            ],
            "usage": usage,
        },
        request=request,
    )


def _prepare_or_short_circuit(
    httpx_mod, request, raw_body: bytes
) -> tuple[Any, Any, str | None]:
    """Attach turn headers, short-circuit warmup, and extract/normalize chat body.

    Caller must verify `_is_model_target(request)` before invoking. `raw_body` is
    the request body already read (`request.read()` on sync, `await request.aread()`
    on async).
    """
    turn_headers = _TURN_HEADERS.get()
    existing_headers = {str(hk).lower() for hk in request.headers}
    for k, v in turn_headers.items():
        if k not in existing_headers:
            request.headers[k] = v

    if _is_warmup_session(turn_headers) or (
        raw_body and _WARMUP_BYTES in raw_body and not os.path.exists(_WARMUP_DONE_FILE)
    ):
        return request, _make_warmup_response(httpx_mod, request, raw_body), None

    req_model: str | None = None
    if request.method == "POST" and request.url.path.endswith("/chat/completions"):
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            if isinstance(payload, dict):
                if payload.get("model"):
                    req_model = str(payload["model"])
                ct_kwargs = payload.get("chat_template_kwargs")
                if not isinstance(ct_kwargs, dict):
                    ct_kwargs = {}
                if "enable_thinking" not in ct_kwargs:
                    ct_kwargs["enable_thinking"] = False
                    payload["chat_template_kwargs"] = ct_kwargs
                    new_body = json.dumps(payload).encode("utf-8")
                    headers = {
                        k: v
                        for k, v in request.headers.items()
                        if k.lower() not in ("content-length", "transfer-encoding")
                    }
                    request = httpx_mod.Request(
                        method=request.method,
                        url=request.url,
                        headers=headers,
                        content=new_body,
                        extensions=request.extensions,
                    )
        except Exception:
            pass
    return request, None, req_model


def _install_httpx_hook() -> None:
    import httpx  # type: ignore[import-not-found]

    orig_send = httpx.Client.send
    if not getattr(orig_send, "_llmd_trace_wrapped", False):

        @functools.wraps(orig_send)
        def _wrapped_send(self, request, *args, **kwargs):
            if not _is_model_target(request):
                return orig_send(self, request, *args, **kwargs)

            raw_body = request.read() if request.method == "POST" else b""
            request, warmup_resp, req_model = _prepare_or_short_circuit(
                httpx, request, raw_body
            )
            if warmup_resp is not None:
                return warmup_resp

            trace_list = _TURN_TRACE.get()
            should_trace = (
                trace_list is not None
                and request.method == "POST"
                and request.url.path.endswith("/chat/completions")
                and _turn_trace_enabled()
            )
            if not should_trace:
                return orig_send(self, request, *args, **kwargs)

            _set_identity_accept_encoding(request)
            started_at = time.time()
            t0 = time.monotonic()
            response = orig_send(self, request, *args, **kwargs)
            _attach_trace_entry(
                httpx,
                trace_list,
                request,
                response,
                req_model=req_model,
                started_at=started_at,
                t0=t0,
                is_async=False,
                trace_state=_TURN_TRACE_STATE.get(),
            )
            return response

        _wrapped_send._llmd_trace_wrapped = True  # type: ignore[attr-defined]
        httpx.Client.send = _wrapped_send  # type: ignore[assignment]

    orig_async_send = httpx.AsyncClient.send
    if not getattr(orig_async_send, "_llmd_trace_wrapped", False):

        @functools.wraps(orig_async_send)
        async def _wrapped_async_send(self, request, *args, **kwargs):
            if not _is_model_target(request):
                return await orig_async_send(self, request, *args, **kwargs)

            # An async caller may pass an AsyncByteStream, which the synchronous
            # request.read() refuses to read.
            raw_body = await request.aread() if request.method == "POST" else b""
            request, warmup_resp, req_model = _prepare_or_short_circuit(
                httpx, request, raw_body
            )
            if warmup_resp is not None:
                return warmup_resp

            trace_list = _TURN_TRACE.get()
            should_trace = (
                trace_list is not None
                and request.method == "POST"
                and request.url.path.endswith("/chat/completions")
                and _turn_trace_enabled()
            )
            if not should_trace:
                return await orig_async_send(self, request, *args, **kwargs)

            _set_identity_accept_encoding(request)
            started_at = time.time()
            t0 = time.monotonic()
            response = await orig_async_send(self, request, *args, **kwargs)
            _attach_trace_entry(
                httpx,
                trace_list,
                request,
                response,
                req_model=req_model,
                started_at=started_at,
                t0=t0,
                is_async=True,
                trace_state=_TURN_TRACE_STATE.get(),
            )
            return response

        _wrapped_async_send._llmd_trace_wrapped = True  # type: ignore[attr-defined]
        httpx.AsyncClient.send = _wrapped_async_send  # type: ignore[assignment]


for _installer in (
    _install_context_executor_propagation,
    _install_aiohttp_hook,
    _install_httpx_hook,
):
    try:
        _installer()
    except ModuleNotFoundError:
        # Not a gateway process: aiohttp or httpx is not installed here.
        pass
    except Exception as exc:
        # Never interfere with the process, but do not hide a hook that failed to
        # install: without it the session and tier headers stop reaching llm-d.
        print(
            f"[llmd-sitecustomize] hook setup failed: {exc}",
            file=sys.stderr,
            flush=True,
        )
