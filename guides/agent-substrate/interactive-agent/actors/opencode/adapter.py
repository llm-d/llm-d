#!/usr/bin/env python3
"""2-port interactive actor adapter + loopback tracing proxy for OpenCode.

Implements the exact same Agent Substrate interactive actor contract as
`actors/hermes/`:
  1. Port 80 (`POST /v1/chat/completions`, `GET /healthz`):
     - Validates `Authorization: Bearer <API_SERVER_KEY>` (constant-time).
     - Maps `X-Hermes-Session-Id` -> OpenCode session ID (persisted atomically
       in `/data/opencode-sessions.json`).
     - Executes turns synchronously against local `opencode serve` (`127.0.0.1:4096`)
       under a per-actor lock so trace attribution is deterministic.
     - Returns an OpenAI `chat.completion` response with the `X-Hermes-Turn-Trace`
       JSON header (`<= 6144` bytes, exact schema expected by `session-gateway`).
  2. Loopback port 8082 (`127.0.0.1:8082`):
     - Proxies OpenCode's outbound OpenAI calls (`/v1/...`) to `MODEL_BASE_URL`
       (preserving SSE streaming and buffered JSON transparently).
     - Injects `X-Hermes-Session-Id` and `x-llm-d-inference-objective`.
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
from typing import Any
import urllib.parse
import uuid

import aiohttp
from aiohttp import web

LOGGER = logging.getLogger("opencode-adapter")

_SAFE_HEADER_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_FORWARDED_HEADERS = (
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
    return hmac.compare_digest(token, expected_key)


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


def build_upstream_url(model_base_url: str, req_path: str, query_string: str = "") -> str:
    """Join a loopback proxy path onto `MODEL_BASE_URL` without duplicating `/v1`."""
    base = model_base_url.rstrip("/")
    path = req_path if req_path.startswith("/") else f"/{req_path}"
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


def serialize_turn_trace(
    calls: list[dict[str, Any]],
    *,
    turn_server_ms: float,
) -> str:
    """Serialize `X-Hermes-Turn-Trace` matching `actors/hermes/sitecustomize.py`."""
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
    """Atomic JSON file mapping `X-Hermes-Session-Id` -> OpenCode session ID."""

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

    async def handle_chat_completions(self, request: web.Request) -> web.Response:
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
        session_key = turn_headers.get("x-hermes-session-id") or "default"

        async with self._turn_lock:
            trace_calls: list[dict[str, Any]] = []
            self._active_turn_headers = turn_headers
            self._active_turn_calls = trace_calls
            turn_start = time.monotonic()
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
                async with self.http_client.post(
                    msg_url,
                    json=msg_body,
                    headers=self._opencode_headers(),
                    timeout=timeout,
                ) as resp:
                    raw_resp = await resp.text()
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

                if oc_error and not assistant_text:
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
                    headers={"X-Hermes-Turn-Trace": trace_header},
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
        upstream_url = build_upstream_url(
            self.config.model_base_url, request.path, request.query_string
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

        # Inject active turn routing headers (`X-Hermes-Session-Id`, `x-llm-d-inference-objective`).
        active_headers = dict(self._active_turn_headers)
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
            return web.json_response(
                {"error": {"message": "Upstream llm-d timed out", "type": "timeout_error"}},
                status=504,
            )
        except Exception as exc:
            LOGGER.error(
                "Upstream llm-d error for %s %s: %s", request.method, upstream_url, exc
            )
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
