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
  2. Captures validated inbound `X-Hermes-Session-Id` and
     `x-llm-d-inference-objective` headers on the `aiohttp` request context
     (including worker-thread handoffs via `run_in_executor`) and attaches them
     to outbound `httpx` requests to llm-d.
  3. Defaults `chat_template_kwargs.enable_thinking = False` on outbound
     `/chat/completions` payloads so reasoning-default models (`Qwen/Qwen3-32B`)
     emit concise visible replies within per-turn `max_tokens` budgets.
  4. When `HERMES_TURN_TRACE=1` (off by default), records empirically measured
     wall-clock latency, routing headers, finish reasons, and token usage for
     every non-warmup outbound LLM call in a turn (streaming SSE or JSON) and
     attaches a bounded `X-Hermes-Turn-Trace` JSON header (<= 6144 bytes) to
     the inbound `/v1/chat/completions` HTTP response.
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
from typing import Any

_WARMUP_MARKER = "agent-warmup"
_WARMUP_BYTES = _WARMUP_MARKER.encode("utf-8")
# Written by warmup.py when the warm-up turns are done. It is part of the golden
# snapshot's root filesystem, so it exists in every actor restored from it.
_WARMUP_DONE_FILE = os.environ.get("WARMUP_DONE_FILE", "/tmp/agent-warmup-done")
_SAFE_HEADER_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_FORWARDED_HEADERS = (
    "x-hermes-session-id",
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

_TURN_HEADERS: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar(
    "llmd_hermes_turn_headers", default={}
)
_TURN_TRACE: contextvars.ContextVar[list[dict[str, Any]] | None] = (
    contextvars.ContextVar("llmd_hermes_turn_trace", default=None)
)
_TRACE_APPEND_LOCK = threading.Lock()


def _turn_trace_enabled() -> bool:
    return (os.environ.get("HERMES_TURN_TRACE") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _sanitize_headers(raw_headers) -> dict[str, str]:
    extracted: dict[str, str] = {}
    for name in _FORWARDED_HEADERS:
        val = (raw_headers.get(name) or "").strip()
        if val and _SAFE_HEADER_RE.fullmatch(val):
            extracted[name] = val
    return extracted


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


def _extract_request_model(raw_body: bytes) -> str | None:
    if not raw_body:
        return None
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
        if isinstance(parsed, dict) and parsed.get("model"):
            return str(parsed["model"])
    except Exception:
        pass
    return None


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
    if parsed.get("id"):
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

    def __init__(self, entry: dict[str, Any], t0: float, *, parse_sse: bool) -> None:
        self._entry = entry
        self._t0 = t0
        self._parse_sse = parse_sse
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
                self._entry["duration_ms"] = duration_ms
        except Exception:
            pass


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
            "routed_endpoint": _extract_routed_endpoint(headers),
            "envoy_upstream_ms": _parse_envoy_upstream_ms(headers),
            "finish_reason": None,
            "usage": None,
        }

        content_type = (headers.get("content-type") or "").lower()
        content_encoding = (headers.get("content-encoding") or "").strip().lower()
        is_closed = bool(getattr(response, "is_closed", False))

        if (
            is_closed
            and "text/event-stream" not in content_type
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
        elif not is_closed:
            parse_sse = (
                "text/event-stream" in content_type
                and content_encoding in ("", "identity")
            )
            tap = _SSETraceTap(entry, t0, parse_sse=parse_sse)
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

        with _TRACE_APPEND_LOCK:
            if len(trace_list) < _MAX_TRACE_CALLS:
                trace_list.append(entry)
    except Exception:
        # Tracing must never interfere with returning the LLM response.
        pass


def _serialize_turn_trace(
    calls: list[dict[str, Any]],
    *,
    turn_server_ms: float,
) -> str:
    with _TRACE_APPEND_LOCK:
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
    if len(encoded.encode("utf-8")) <= _MAX_TRACE_HEADER_BYTES:
        return encoded

    # Trim trailing call details cleanly while keeping exact turn totals.
    trimmed = list(snapshot)
    while trimmed:
        trimmed.pop()
        payload["calls"] = trimmed
        payload["truncated"] = True
        encoded = json.dumps(payload, separators=(",", ":"))
        if len(encoded.encode("utf-8")) <= _MAX_TRACE_HEADER_BYTES:
            return encoded

    payload["calls"] = []
    payload["truncated"] = True
    return json.dumps(payload, separators=(",", ":"))


def _install_context_executor_propagation() -> None:
    orig_run_in_executor = asyncio.BaseEventLoop.run_in_executor

    @functools.wraps(orig_run_in_executor)
    def _wrapped_run_in_executor(self, executor, func, *args):
        ctx = contextvars.copy_context()
        return orig_run_in_executor(self, executor, ctx.run, func, *args)

    asyncio.BaseEventLoop.run_in_executor = _wrapped_run_in_executor  # type: ignore[assignment]


def _install_aiohttp_hook() -> None:
    import aiohttp.web  # type: ignore[import-not-found]

    @aiohttp.web.middleware
    async def _llmd_header_middleware(request, handler):
        headers = _sanitize_headers(request.headers)
        is_warmup = headers.get("x-hermes-session-id", "").startswith(
            _WARMUP_MARKER
        )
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
        turn_start = 0.0
        if should_trace:
            trace_calls = []
            turn_start = time.monotonic()
            trace_token = _TURN_TRACE.set(trace_calls)

        try:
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
                resp.headers["X-Hermes-Turn-Trace"] = _serialize_turn_trace(
                    trace_calls,
                    turn_server_ms=turn_server_ms,
                )
            return resp
        finally:
            if trace_token is not None:
                _TURN_TRACE.reset(trace_token)
            if header_token is not None:
                _TURN_HEADERS.reset(header_token)

    orig_init = aiohttp.web.Application.__init__

    @functools.wraps(orig_init)
    def _wrapped_init(self, *args, **kwargs):
        middlewares = list(kwargs.get("middlewares") or ())
        middlewares.insert(0, _llmd_header_middleware)
        kwargs["middlewares"] = middlewares
        orig_init(self, *args, **kwargs)

    aiohttp.web.Application.__init__ = _wrapped_init  # type: ignore[assignment]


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


def _prepare_or_short_circuit(httpx_mod, request, raw_body: bytes):
    """`raw_body` is the request body the caller already read: `request.read()`
    on the sync path, `await request.aread()` on the async path."""
    turn_headers = _TURN_HEADERS.get()
    for k, v in turn_headers.items():
        if k not in request.headers:
            request.headers[k] = v

    if turn_headers.get("x-hermes-session-id", "").startswith(_WARMUP_MARKER) or (
        raw_body and _WARMUP_BYTES in raw_body and not os.path.exists(_WARMUP_DONE_FILE)
    ):
        return request, _make_warmup_response(httpx_mod, request, raw_body)

    if request.method == "POST" and request.url.path.endswith("/chat/completions"):
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            if isinstance(payload, dict):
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
                        if k.lower() != "content-length"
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
    return request, None


def _install_httpx_hook() -> None:
    import httpx  # type: ignore[import-not-found]

    orig_send = httpx.Client.send
    orig_async_send = httpx.AsyncClient.send

    @functools.wraps(orig_send)
    def _wrapped_send(self, request, *args, **kwargs):
        raw_body = request.read() if request.method == "POST" else b""
        request, warmup_resp = _prepare_or_short_circuit(httpx, request, raw_body)
        if warmup_resp is not None:
            return warmup_resp

        trace_list = _TURN_TRACE.get() if _turn_trace_enabled() else None
        should_trace = (
            trace_list is not None
            and request.method == "POST"
            and request.url.path.endswith("/chat/completions")
        )
        if not should_trace:
            return orig_send(self, request, *args, **kwargs)

        req_model = _extract_request_model(raw_body)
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
        )
        return response

    @functools.wraps(orig_async_send)
    async def _wrapped_async_send(self, request, *args, **kwargs):
        # An async caller may pass an AsyncByteStream, which the synchronous
        # request.read() refuses to read.
        raw_body = await request.aread() if request.method == "POST" else b""
        request, warmup_resp = _prepare_or_short_circuit(httpx, request, raw_body)
        if warmup_resp is not None:
            return warmup_resp

        trace_list = _TURN_TRACE.get() if _turn_trace_enabled() else None
        should_trace = (
            trace_list is not None
            and request.method == "POST"
            and request.url.path.endswith("/chat/completions")
        )
        if not should_trace:
            return await orig_async_send(self, request, *args, **kwargs)

        req_model = _extract_request_model(raw_body)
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
        )
        return response

    httpx.Client.send = _wrapped_send  # type: ignore[assignment]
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
