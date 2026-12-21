"""Streaming SSE turn handler for Session Gateway."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any

import aiohttp
from aiohttp import web

from .config import (
    ACTOR_STATE_RUNNING,
    ACTOR_STATE_UNKNOWN,
    _MAX_TOOL_EVENTS,
    _MAX_TURN_TRACE_BYTES,
    _UpstreamStreamError,
)
from .parsers import (
    _SSEFrameParser,
    _extract_upstream_sse_error,
    extract_assistant_reply,
    parse_turn_trace_header,
    sanitize_tool_event,
)

if TYPE_CHECKING:
    from .gateway import SessionGateway

LOGGER = logging.getLogger("session-gateway")


async def handle_post_message_stream(
    gateway: SessionGateway,
    *,
    request: web.Request,
    session_id: str,
    session: dict[str, Any],
    actor_name: str,
    content: str,
    model_name: str,
    objective: str,
    api_key: str,
    user_msg: dict[str, Any],
    was_suspended: bool,
    prior_state: str,
    failure_state: str,
    now: float,
    t0: float,
    release_inflight,
    apply_security_headers,
) -> web.StreamResponse:
    stream_resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )
    apply_security_headers(stream_resp, no_store=True)

    write_lock = asyncio.Lock()
    wake_poller_task: asyncio.Task[None] | None = None
    keepalive_task: asyncio.Task[None] | None = None
    upstream_connected = False
    client_disconnected = False
    handler_task = asyncio.current_task()

    async def _emit_sse(
        event: str | None,
        data: Any | None = None,
        *,
        comment: str | None = None,
    ) -> None:
        if comment is not None:
            raw = f": {comment}\n\n".encode("utf-8")
        else:
            encoded = json.dumps(data, separators=(",", ":"))
            raw = f"event: {event}\ndata: {encoded}\n\n".encode("utf-8")
        async with write_lock:
            await stream_resp.write(raw)

    def _signal_disconnect() -> None:
        nonlocal client_disconnected
        if not client_disconnected:
            client_disconnected = True
            if handler_task is not None and not handler_task.done():
                handler_task.cancel()

    async def _stop_task(task: asyncio.Task[None] | None) -> None:
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _emit_error_best_effort(payload_dict: dict[str, Any]) -> None:
        nonlocal wake_poller_task, keepalive_task
        await _stop_task(wake_poller_task)
        wake_poller_task = None
        await _stop_task(keepalive_task)
        keepalive_task = None
        try:
            await _emit_sse("turn.error", payload_dict)
            async with write_lock:
                await stream_resp.write_eof()
        except Exception:
            pass

    try:
        await stream_resp.prepare(request)

        current_sess = gateway.store.get_session(session_id) or session
        await _emit_sse(
            "turn.started",
            {
                "user_message": user_msg,
                "woke_actor": was_suspended,
                "actor_name": actor_name,
                "session": gateway._enrich_session(
                    current_sess, gateway._actor_cache, now
                ),
            },
        )
        await _emit_sse(
            "turn.status",
            {
                "phase": "waking" if was_suspended else "running",
                "message": (
                    f"Waking {actor_name} from MEMORY snapshot..."
                    if was_suspended
                    else f"Connecting to {actor_name}..."
                ),
                "actor_name": actor_name,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
            },
        )

        async def _poll_wake_status() -> None:
            announced_running = False
            while not announced_running:
                await asyncio.sleep(gateway.wake_poll_interval_seconds)
                try:
                    info = await gateway.controller.get_actor(actor_name)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    continue
                if info is None:
                    continue
                if info.state == ACTOR_STATE_RUNNING:
                    gateway._actor_cache[actor_name] = info
                    gateway._mark_actor_mutated(actor_name)
                    announced_running = True
                    loc = info.worker_pod or info.worker or ""
                    node_part = f" ({info.node})" if info.node else ""
                    msg = (
                        f"Actor running on {loc}{node_part}"
                        if loc
                        else f"Actor {actor_name} is RUNNING; calling model..."
                    )
                    try:
                        await _emit_sse(
                            "turn.status",
                            {
                                "phase": "running",
                                "message": msg,
                                "actor_name": actor_name,
                                "worker_pod": loc,
                                "node": info.node,
                                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                            },
                        )
                    except (ConnectionResetError, aiohttp.ClientConnectionResetError):
                        _signal_disconnect()
                        return

        async def _keepalive_loop() -> None:
            while True:
                await asyncio.sleep(gateway.sse_keepalive_seconds)
                try:
                    await _emit_sse(None, comment="keepalive")
                except (ConnectionResetError, aiohttp.ClientConnectionResetError):
                    _signal_disconnect()
                    return

        if was_suspended:
            wake_poller_task = asyncio.create_task(
                _poll_wake_status(), name=f"wake-poll-{actor_name}"
            )
        keepalive_task = asyncio.create_task(
            _keepalive_loop(), name=f"sse-keepalive-{actor_name}"
        )

        router_url = f"{gateway.config.router_base_url}/v1/chat/completions"
        ssl_param = gateway._tls_provider.get_ssl_param(gateway.config.router_base_url)
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "Authorization": f"Bearer {api_key}",
            "ate-target-actor": f"{gateway.config.atespace}/{actor_name}",
            gateway.config.session_id_header: session_id,
            "x-llm-d-inference-objective": objective,
        }
        req_body = {
            "model": model_name,
            "messages": [{"role": "user", "content": content}],
            "stream": True,
        }
        max_attempts = (
            gateway.config.wake_retry_attempts if was_suspended else 1
        )
        deadline = t0 + gateway.config.router_timeout_seconds

        reply_parts: list[str] = []
        parsed_trace: dict[str, Any] | None = None
        tool_events_by_id: dict[str, dict[str, Any]] = {}
        tool_events_order: list[str] = []
        tool_start_mono: dict[str, float] = {}
        active_tool_ids: set[str] = set()
        next_synthetic_tool_seq = 0
        current_phase = "waking" if was_suspended else "running"

        def _allocate_tool_call_id() -> str:
            nonlocal next_synthetic_tool_seq
            while True:
                next_synthetic_tool_seq += 1
                candidate = f"tool-{next_synthetic_tool_seq}"
                if candidate not in tool_events_by_id:
                    return candidate

        def _find_latest_active_tool_id(tool_name: str) -> str | None:
            for cid in reversed(tool_events_order):
                if cid in active_tool_ids and tool_events_by_id[cid]["tool"] == tool_name:
                    return cid
            return None

        async def _handle_sse_frame(
            evt_name: str | None, data_str: str
        ) -> bool:
            nonlocal parsed_trace, current_phase
            if data_str.strip() == "[DONE]":
                return True
            if evt_name == "error":
                err_msg, err_detail = _extract_upstream_sse_error(data_str)
                raise _UpstreamStreamError(err_msg, detail=err_detail)
            if evt_name == "agent.turn.trace":
                parsed_trace = parse_turn_trace_header(
                    data_str, max_bytes=_MAX_TURN_TRACE_BYTES
                )
                return False
            if evt_name in ("agent.tool.progress", "hermes.tool.progress"):
                try:
                    raw_ev = json.loads(data_str)
                except ValueError:
                    return False
                ev = sanitize_tool_event(raw_ev)
                if ev is None:
                    return False

                explicit_id = ev["toolCallId"]
                if explicit_id:
                    call_id = explicit_id
                elif ev["status"] != "running":
                    matched_id = _find_latest_active_tool_id(ev["tool"])
                    if matched_id is not None:
                        call_id = matched_id
                    elif len(tool_events_order) >= _MAX_TOOL_EVENTS:
                        return False
                    else:
                        call_id = _allocate_tool_call_id()
                else:
                    if len(tool_events_order) >= _MAX_TOOL_EVENTS:
                        return False
                    call_id = _allocate_tool_call_id()

                if call_id not in tool_events_by_id and len(tool_events_order) >= _MAX_TOOL_EVENTS:
                    return False

                ev["toolCallId"] = call_id
                if ev["status"] == "running":
                    tool_start_mono.setdefault(call_id, time.monotonic())
                    active_tool_ids.add(call_id)
                    if call_id not in tool_events_by_id:
                        tool_events_order.append(call_id)
                        tool_events_by_id[call_id] = dict(ev)
                    else:
                        if ev["label"]:
                            tool_events_by_id[call_id]["label"] = ev["label"]
                        tool_events_by_id[call_id]["status"] = "running"
                    out_ev = dict(tool_events_by_id[call_id])
                    await _emit_sse("tool.progress", out_ev)
                    current_phase = "tool_running"
                    label_part = f" ({out_ev['label']})" if out_ev.get("label") else ""
                    await _emit_sse(
                        "turn.status",
                        {
                            "phase": "tool_running",
                            "message": f"Running tool: {out_ev['tool']}{label_part}",
                            "actor_name": actor_name,
                            "tool": out_ev["tool"],
                            "label": out_ev.get("label"),
                            "toolCallId": call_id,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                        },
                    )
                else:
                    active_tool_ids.discard(call_id)
                    if ev["duration_ms"] is None and call_id in tool_start_mono:
                        ev["duration_ms"] = round(
                            (time.monotonic() - tool_start_mono[call_id]) * 1000.0, 1
                        )
                    if call_id not in tool_events_by_id:
                        tool_events_order.append(call_id)
                        tool_events_by_id[call_id] = dict(ev)
                    else:
                        existing = tool_events_by_id[call_id]
                        if ev["label"] is not None:
                            existing["label"] = ev["label"]
                        existing["status"] = ev["status"]
                        existing["is_error"] = ev["is_error"]
                        if ev["duration_ms"] is not None:
                            existing["duration_ms"] = ev["duration_ms"]
                    out_ev = dict(tool_events_by_id[call_id])
                    await _emit_sse("tool.progress", out_ev)
                    if not active_tool_ids:
                        current_phase = "thinking"
                        await _emit_sse(
                            "turn.status",
                            {
                                "phase": "thinking",
                                "message": "Tool finished; awaiting model response...",
                                "actor_name": actor_name,
                                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                            },
                        )
                return False

            # Standard OpenAI chat.completion.chunk
            try:
                chunk_obj = json.loads(data_str)
            except ValueError:
                return False
            if not isinstance(chunk_obj, dict):
                return False
            if chunk_obj.get("error"):
                err_msg, err_detail = _extract_upstream_sse_error(data_str)
                raise _UpstreamStreamError(err_msg, detail=err_detail)
            choices = chunk_obj.get("choices")
            if not isinstance(choices, list) or not choices:
                return False
            first = choices[0]
            if not isinstance(first, dict):
                return False
            delta = first.get("delta")
            token: str | None = None
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                token = delta["content"]
            elif isinstance(first.get("message"), dict) and isinstance(
                first["message"].get("content"), str
            ):
                token = first["message"]["content"]
            if token:
                reply_parts.append(token)
                if current_phase != "streaming":
                    current_phase = "streaming"
                    await _emit_sse(
                        "turn.status",
                        {
                            "phase": "streaming",
                            "message": "Streaming response...",
                            "actor_name": actor_name,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                        },
                    )
                await _emit_sse("assistant.delta", {"delta": token})
            return False

        for attempt in range(1, max_attempts + 1):
            remaining_timeout = deadline - time.monotonic()
            if remaining_timeout <= 0:
                raise asyncio.TimeoutError()
            timeout = aiohttp.ClientTimeout(
                total=remaining_timeout, sock_read=remaining_timeout
            )
            async with gateway.http_client.post(
                router_url,
                json=req_body,
                headers=headers,
                ssl=ssl_param,
                timeout=timeout,
            ) as resp:
                if resp.status == 504:
                    raw_err = await resp.text()
                    if not raw_err.strip() and attempt < max_attempts:
                        LOGGER.warning(
                            "atenet-router cold-wake 504 for %s/%s (attempt %d/%d); retrying",
                            gateway.config.atespace,
                            actor_name,
                            attempt,
                            max_attempts,
                        )
                        await _emit_sse(
                            "turn.status",
                            {
                                "phase": "wake_retry",
                                "message": (
                                    f"Actor cold wake still in progress "
                                    f"(attempt {attempt}/{max_attempts}); retrying..."
                                ),
                                "actor_name": actor_name,
                                "attempt": attempt,
                                "max_attempts": max_attempts,
                                "elapsed_ms": round(
                                    (time.monotonic() - t0) * 1000.0, 1
                                ),
                            },
                        )
                        delay = min(
                            gateway.config.wake_retry_delay_seconds,
                            max(0.0, deadline - time.monotonic()),
                        )
                        if delay > 0:
                            await asyncio.sleep(delay)
                        continue
                    LOGGER.error(
                        "atenet-router error for %s/%s: HTTP 504",
                        gateway.config.atespace,
                        actor_name,
                    )
                    release_inflight(failure_state)
                    await _emit_error_best_effort(
                        {
                            "error": "Router returned HTTP 504",
                            "detail": raw_err[:500],
                            "user_message": user_msg,
                        }
                    )
                    return stream_resp

                if resp.status != 200:
                    raw_err = await resp.text()
                    LOGGER.error(
                        "atenet-router error for %s/%s: HTTP %d",
                        gateway.config.atespace,
                        actor_name,
                        resp.status,
                    )
                    release_inflight(failure_state)
                    await _emit_error_best_effort(
                        {
                            "error": f"Router returned HTTP {resp.status}",
                            "detail": raw_err[:500],
                            "user_message": user_msg,
                        }
                    )
                    return stream_resp

                upstream_connected = True
                await _stop_task(wake_poller_task)
                wake_poller_task = None

                content_type = (resp.headers.get("Content-Type") or "").lower()
                if "text/event-stream" not in content_type:
                    raw_reply = await resp.text()
                    reply_text_fallback = extract_assistant_reply(raw_reply)
                    parsed_trace = parse_turn_trace_header(
                        resp.headers.get("X-Agent-Turn-Trace")
                    )
                    if reply_text_fallback:
                        reply_parts.append(reply_text_fallback)
                        await _emit_sse(
                            "turn.status",
                            {
                                "phase": "streaming",
                                "message": "Streaming response...",
                                "actor_name": actor_name,
                                "elapsed_ms": round(
                                    (time.monotonic() - t0) * 1000.0, 1
                                ),
                            },
                        )
                        await _emit_sse(
                            "assistant.delta", {"delta": reply_text_fallback}
                        )
                else:
                    current_phase = "thinking"
                    await _emit_sse(
                        "turn.status",
                        {
                            "phase": "thinking",
                            "message": "Calling llm-d...",
                            "actor_name": actor_name,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                        },
                    )
                    sse_parser = _SSEFrameParser()
                    done_seen = False
                    async for chunk in resp.content.iter_any():
                        if time.monotonic() > deadline:
                            raise asyncio.TimeoutError()
                        for evt_name, data_str in sse_parser.feed(chunk):
                            if await _handle_sse_frame(evt_name, data_str):
                                done_seen = True
                                break
                        if done_seen:
                            break
                    if not done_seen:
                        for evt_name, data_str in sse_parser.flush():
                            if await _handle_sse_frame(evt_name, data_str):
                                break
                    if parsed_trace is None:
                        parsed_trace = parse_turn_trace_header(
                            resp.headers.get("X-Agent-Turn-Trace")
                        )
            break

        await _stop_task(wake_poller_task)
        wake_poller_task = None
        await _stop_task(keepalive_task)
        keepalive_task = None

        reply_text = "".join(reply_parts)
        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        ordered_tool_events = [
            tool_events_by_id[cid]
            for cid in tool_events_order
            if cid in tool_events_by_id
        ]
        persisted = gateway._persist_completed_turn(
            session_id=session_id,
            actor_name=actor_name,
            reply_text=reply_text,
            latency_ms=latency_ms,
            was_suspended=was_suspended,
            parsed_trace=parsed_trace,
            tool_events=ordered_tool_events,
        )
        if persisted is None:
            release_inflight()
            await _emit_error_best_effort(
                {"error": "Session not found", "user_message": user_msg}
            )
            return stream_resp

        assistant_msg, trace_record, _ = persisted
        done_at = release_inflight(ACTOR_STATE_RUNNING)
        updated = gateway.store.get_session(session_id)
        enriched_session = (
            gateway._enrich_session(updated, gateway._actor_cache, done_at)
            if updated is not None
            else None
        )
        await _emit_sse(
            "turn.done",
            {
                "user_message": user_msg,
                "assistant_message": assistant_msg,
                "trace": trace_record,
                "latency_ms": latency_ms,
                "woke_actor": was_suspended,
                "session": enriched_session,
            },
        )
        async with write_lock:
            await stream_resp.write_eof()
        return stream_resp

    except _UpstreamStreamError as exc:
        LOGGER.error("Upstream SSE stream error for %s: %s", actor_name, exc.message)
        release_inflight(
            ACTOR_STATE_UNKNOWN if upstream_connected else failure_state
        )
        err_payload: dict[str, Any] = {
            "error": exc.message,
            "user_message": user_msg,
        }
        if exc.detail:
            err_payload["detail"] = exc.detail
        await _emit_error_best_effort(err_payload)
        return stream_resp
    except asyncio.TimeoutError:
        LOGGER.error("Router streaming turn timed out for %s", actor_name)
        release_inflight(ACTOR_STATE_UNKNOWN)
        await _emit_error_best_effort(
            {
                "error": f"Actor turn timed out after {gateway.config.router_timeout_seconds:.0f}s",
                "user_message": user_msg,
            }
        )
        return stream_resp
    except (ConnectionResetError, aiohttp.ClientConnectionResetError):
        LOGGER.info("Client disconnected during streaming turn for %s", actor_name)
        release_inflight(
            ACTOR_STATE_UNKNOWN if upstream_connected else failure_state
        )
        return stream_resp
    except asyncio.CancelledError:
        release_inflight(
            ACTOR_STATE_UNKNOWN if upstream_connected else failure_state
        )
        if client_disconnected:
            return stream_resp
        raise
    except Exception as exc:
        LOGGER.error("Router streaming call failed for %s: %s", actor_name, exc)
        release_inflight(
            ACTOR_STATE_UNKNOWN if upstream_connected else failure_state
        )
        await _emit_error_best_effort(
            {"error": f"Router request failed: {exc}", "user_message": user_msg}
        )
        return stream_resp
    finally:
        await _stop_task(wake_poller_task)
        wake_poller_task = None
        await _stop_task(keepalive_task)
        keepalive_task = None
        release_inflight()
