"""Unit and real-library integration tests for guides/agent-substrate/actors/hermes/sitecustomize.py.

The module patches `httpx` and `aiohttp` when imported. Most tests run against
lightweight stand-ins so they execute in stdlib-only CI environments; the
end-to-end integration test exercises the real `aiohttp` and `httpx` libraries
when installed (skipping cleanly via `pytest.importorskip` when absent).
"""

import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import types
import urllib.parse

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "guides/agent-substrate/actors/hermes/sitecustomize.py"
LLMD = "http://agent-substrate-epp.llm-d-agent-substrate.svc.cluster.local/v1"


class _Url:
    def __init__(self, raw: str):
        self.raw = raw
        parsed = urllib.parse.urlsplit(raw)
        self.scheme = parsed.scheme
        self.host = parsed.hostname or ""
        self.port = parsed.port
        self.path = parsed.path or "/"


class _Request:
    def __init__(self, method, url, headers=None, content=b"", extensions=None, async_only=False):
        self.method = method
        self.url = url if isinstance(url, _Url) else _Url(url)
        self.headers = dict(headers or {})
        self.extensions = extensions or {}
        self._content = content
        self._async_only = async_only

    def read(self) -> bytes:
        if self._async_only:
            # What httpx does when an async byte stream is read synchronously.
            raise RuntimeError("Attempted to call a sync iterator on an async stream.")
        return self._content

    async def aread(self) -> bytes:
        return self._content


class _Response:
    def __init__(
        self,
        status_code,
        headers=None,
        json=None,
        content=None,
        request=None,
        is_closed=True,
    ):
        self.status_code = status_code
        self.headers = {str(k).lower(): v for k, v in (headers or {}).items()}
        self.json_body = json
        if content is not None:
            self.content = content
        elif json is not None:
            self.content = json_dumps_bytes(json)
        else:
            self.content = b""
        self.request = request
        self.is_closed = is_closed


def json_dumps_bytes(obj) -> bytes:
    return json.dumps(obj).encode("utf-8")


def _fake_httpx(sent: list, response_factory=None) -> types.ModuleType:
    module = types.ModuleType("httpx")

    def _make_resp(request):
        if response_factory is not None:
            return response_factory(request)
        return _Response(200, json={"upstream": True}, request=request)

    class Client:
        def send(self, request, *args, **kwargs):
            sent.append(request)
            return _make_resp(request)

    class AsyncClient:
        async def send(self, request, *args, **kwargs):
            sent.append(request)
            return _make_resp(request)

    module.Client, module.AsyncClient = Client, AsyncClient
    module.Request, module.Response = _Request, _Response
    return module


@pytest.fixture
def hook(monkeypatch, tmp_path):
    """The module imported against the stand-in httpx, with the warm-up still running."""
    sent: list = []
    monkeypatch.setitem(sys.modules, "httpx", _fake_httpx(sent))
    monkeypatch.setitem(sys.modules, "aiohttp", None)  # import aiohttp.web -> ModuleNotFoundError
    monkeypatch.setenv("MODEL_BASE_URL", LLMD)
    monkeypatch.setenv("WARMUP_DONE_FILE", str(tmp_path / "agent-warmup-done"))
    monkeypatch.setattr(asyncio.BaseEventLoop, "run_in_executor", asyncio.BaseEventLoop.run_in_executor)
    spec = importlib.util.spec_from_file_location("llmd_sitecustomize_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.sent = sent
    module.done_file = tmp_path / "agent-warmup-done"
    return module


def _chat(body: dict, **kwargs) -> _Request:
    return _Request("POST", f"{LLMD}/chat/completions", {"content-type": "application/json", "content-length": "1"}, json.dumps(body).encode(), **kwargs)


def _send(hook, request, turn_headers=None):
    token = hook._TURN_HEADERS.set(turn_headers or {})
    try:
        return sys.modules["httpx"].Client().send(request)
    finally:
        hook._TURN_HEADERS.reset(token)


def _asend(hook, request, turn_headers=None):
    async def run():
        token = hook._TURN_HEADERS.set(turn_headers or {})
        try:
            return await sys.modules["httpx"].AsyncClient().send(request)
        finally:
            hook._TURN_HEADERS.reset(token)

    return asyncio.run(run())


TURN = {"x-hermes-session-id": "agent-0007-g1", "x-llm-d-inference-objective": "premium-traffic"}


# --- which inbound headers are forwarded


def test_only_the_session_and_tier_headers_are_extracted(hook) -> None:
    inbound = {"x-hermes-session-id": " agent-0007-g1 ", "x-llm-d-inference-objective": "premium-traffic", "authorization": "Bearer secret"}
    assert hook._sanitize_headers(inbound) == TURN


def test_generic_and_hermes_session_headers_are_both_extracted_and_forwarded(hook) -> None:
    inbound = {
        "X-Session-Id": " sess-generic-42 ",
        "X-Hermes-Session-Id": " agent-0007-g1 ",
        "X-LLM-D-Inference-Objective": "premium-traffic",
    }
    sanitized = hook._sanitize_headers(inbound)
    assert sanitized == {
        "x-session-id": "sess-generic-42",
        "x-hermes-session-id": "agent-0007-g1",
        "x-llm-d-inference-objective": "premium-traffic",
    }
    _send(hook, _chat({"model": "m", "messages": []}), sanitized)
    (sent,) = hook.sent
    assert sent.headers["x-session-id"] == "sess-generic-42"
    assert sent.headers["x-hermes-session-id"] == "agent-0007-g1"
    assert sent.headers["x-llm-d-inference-objective"] == "premium-traffic"


@pytest.mark.parametrize("header", ["x-session-id", "x-hermes-session-id"])
@pytest.mark.parametrize("value", ["agent 0007", "agent-0007\r\nx-injected: 1", "a" * 129, "", "   "])
def test_unsafe_header_values_are_dropped(hook, header, value) -> None:
    assert hook._sanitize_headers({header: value}) == {}


# --- outbound requests to llm-d


def test_turn_headers_are_attached_to_the_outbound_request(hook) -> None:
    _send(hook, _chat({"model": "m", "messages": []}), TURN)
    (sent,) = hook.sent
    assert sent.headers["x-hermes-session-id"] == "agent-0007-g1"
    assert sent.headers["x-llm-d-inference-objective"] == "premium-traffic"


def test_headers_already_on_the_request_are_not_overwritten(hook) -> None:
    request = _chat({"model": "m", "messages": []})
    request.headers["x-hermes-session-id"] = "explicit-session"
    _send(hook, request, TURN)
    assert hook.sent[0].headers["x-hermes-session-id"] == "explicit-session"


def test_thinking_is_disabled_by_default_on_chat_completions(hook) -> None:
    _send(hook, _chat({"model": "m", "messages": []}), TURN)
    (sent,) = hook.sent
    assert json.loads(sent.read())["chat_template_kwargs"] == {"enable_thinking": False}
    # The body was rewritten, so the stale Content-Length must not be carried over.
    assert "content-length" not in {k.lower() for k in sent.headers}
    assert sent.headers["x-hermes-session-id"] == "agent-0007-g1"


def test_an_explicit_thinking_setting_is_kept(hook) -> None:
    original = _chat({"model": "m", "messages": [], "chat_template_kwargs": {"enable_thinking": True}})
    _send(hook, original, TURN)
    assert hook.sent[0] is original


def test_other_chat_template_kwargs_are_preserved(hook) -> None:
    _send(hook, _chat({"model": "m", "messages": [], "chat_template_kwargs": {"foo": 1}}), TURN)
    assert json.loads(hook.sent[0].read())["chat_template_kwargs"] == {"foo": 1, "enable_thinking": False}


def test_a_body_that_is_not_json_is_forwarded_unchanged(hook) -> None:
    original = _Request("POST", f"{LLMD}/chat/completions", {}, b"not json")
    _send(hook, original, TURN)
    assert hook.sent[0] is original


def test_requests_to_other_paths_are_not_rewritten(hook) -> None:
    original = _Request("POST", f"{LLMD}/embeddings", {}, json.dumps({"input": "x"}).encode())
    _send(hook, original, TURN)
    assert hook.sent[0] is original and original.headers["x-hermes-session-id"] == "agent-0007-g1"


# --- golden-snapshot warm-up turns are answered in-process


@pytest.mark.parametrize("header", ["x-session-id", "x-hermes-session-id"])
def test_a_warmup_session_is_answered_without_calling_llmd(hook, header) -> None:
    response = _send(hook, _chat({"model": "Qwen/Qwen3-32B", "messages": []}), {header: "agent-warmup-a"})
    assert hook.sent == []
    assert response.status_code == 200
    assert response.json_body["model"] == "Qwen/Qwen3-32B"
    assert response.json_body["choices"][0]["message"]["content"] == "OK"


def test_a_streaming_warmup_turn_gets_an_sse_answer(hook) -> None:
    response = _send(hook, _chat({"model": "m", "stream": True, "messages": []}), {"x-hermes-session-id": "agent-warmup-a"})
    assert hook.sent == []
    assert response.headers["content-type"] == "text/event-stream"
    assert response.content.endswith(b"data: [DONE]\n\n")


def test_warmup_model_listing_reports_a_64k_context(hook) -> None:
    response = _send(hook, _Request("GET", f"{LLMD}/models"), {"x-hermes-session-id": "agent-warmup-a"})
    assert hook.sent == []
    assert response.json_body["data"][0]["max_model_len"] == 65536


def test_the_body_marker_short_circuits_only_while_warmup_is_running(hook) -> None:
    body = {"model": "m", "messages": [{"role": "user", "content": "agent-warmup: say OK"}]}
    _send(hook, _chat(body), TURN)
    assert hook.sent == []

    hook.done_file.write_text("")
    _send(hook, _chat(body), TURN)
    assert len(hook.sent) == 1


# --- the async client


def test_async_send_reads_the_body_from_an_async_stream(hook) -> None:
    request = _chat({"model": "m", "messages": []}, async_only=True)
    _asend(hook, request, TURN)
    (sent,) = hook.sent
    assert json.loads(sent.read())["chat_template_kwargs"] == {"enable_thinking": False}
    assert sent.headers["x-llm-d-inference-objective"] == "premium-traffic"


def test_async_warmup_turn_is_answered_from_an_async_stream(hook) -> None:
    request = _chat({"model": "Qwen/Qwen3-32B", "stream": True, "messages": []}, async_only=True)
    response = _asend(hook, request, {"x-hermes-session-id": "agent-warmup-b"})
    assert hook.sent == []
    assert response.headers["content-type"] == "text/event-stream"


def test_async_get_requests_do_not_read_a_body(hook) -> None:
    request = _Request("GET", f"{LLMD}/models", async_only=True)
    _asend(hook, request, TURN)
    assert hook.sent == [request]


# --- installing the hooks


def test_a_missing_optional_library_is_tolerated_silently(hook, capsys) -> None:
    # The fixture imported the module with aiohttp absent; httpx is still hooked.
    assert capsys.readouterr().err == ""
    assert sys.modules["httpx"].Client.send.__name__ == "send"
    _send(hook, _chat({"model": "m", "messages": []}), TURN)
    assert len(hook.sent) == 1


def test_a_hook_that_fails_to_install_is_reported_on_stderr(monkeypatch, tmp_path, capsys) -> None:
    broken = types.ModuleType("httpx")  # no Client / AsyncClient: the API the hook expects is gone
    monkeypatch.setitem(sys.modules, "httpx", broken)
    monkeypatch.setitem(sys.modules, "aiohttp", None)
    monkeypatch.setattr(asyncio.BaseEventLoop, "run_in_executor", asyncio.BaseEventLoop.run_in_executor)
    spec = importlib.util.spec_from_file_location("llmd_sitecustomize_broken", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # must not raise
    err = capsys.readouterr().err
    assert "[llmd-sitecustomize] hook setup failed" in err and "Client" in err


def test_executor_calls_keep_the_turn_headers(hook) -> None:
    async def run():
        token = hook._TURN_HEADERS.set(TURN)
        try:
            return await asyncio.get_running_loop().run_in_executor(None, hook._TURN_HEADERS.get)
        finally:
            hook._TURN_HEADERS.reset(token)

    assert asyncio.run(run()) == TURN


# --- opt-in per-turn latency tracing (AGENT_TURN_TRACE=1)


def test_turn_trace_is_disabled_by_default(hook, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_TURN_TRACE", raising=False)
    calls: list = []
    trace_token = hook._TURN_TRACE.set(calls)
    try:
        _send(hook, _chat({"model": "Qwen/Qwen3-32B", "messages": []}), TURN)
    finally:
        hook._TURN_TRACE.reset(trace_token)
    assert calls == []


def test_turn_trace_records_json_and_sse_calls_when_enabled(hook, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_TURN_TRACE", "1")
    calls: list = []
    trace_token = hook._TURN_TRACE.set(calls)
    try:
        _send(hook, _chat({"model": "Qwen/Qwen3-32B", "messages": []}), TURN)
    finally:
        hook._TURN_TRACE.reset(trace_token)
    assert len(calls) == 1
    assert calls[0]["model"] == "Qwen/Qwen3-32B"
    assert calls[0]["status_code"] == 200

    # Incremental SSE parsing updates request_id, finish_reason, and usage.
    entry: dict = {"duration_ms": 0.0}
    tap = hook._SSETraceTap(entry, 0.0, parse_sse=True)
    chunk1 = (
        'data: {"id":"chatcmpl-1","model":"Qwen/Qwen3-32B","choices":[{"delta":{"content":"hi"}}]}\n\n'
    ).encode("utf-8")
    chunk2 = (
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
        '"usage":{"prompt_tokens":10,"completion_tokens":2,"total_tokens":12,'
        '"prompt_tokens_details":{"cached_tokens":8}}}\n\ndata: [DONE]\n\n'
    ).encode("utf-8")
    tap.feed(chunk1[:20])
    tap.feed(chunk1[20:] + chunk2)
    tap.finish()
    assert entry["request_id"] == "chatcmpl-1"
    assert entry["finish_reason"] == "stop"
    assert entry["usage"] == {
        "prompt_tokens": 10,
        "completion_tokens": 2,
        "total_tokens": 12,
        "cached_tokens": 8,
    }


def test_turn_trace_serialization_caps_header_at_6144_bytes(hook) -> None:
    oversized_calls = [
        {
            "started_at": 1.0,
            "duration_ms": 12.5,
            "status_code": 200,
            "target_host": "agent-substrate-epp.llm-d-agent-substrate.svc.cluster.local",
            "path": "/v1/chat/completions",
            "model": "Qwen/Qwen3-32B",
            "request_id": f"req-{i:03d}-" + ("x" * 200),
            "routed_endpoint": "10.0.0.1:8000",
            "envoy_upstream_ms": 10.0,
            "finish_reason": "stop",
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120, "cached_tokens": 80},
        }
        for i in range(32)
    ]
    encoded = hook._serialize_turn_trace(oversized_calls, turn_server_ms=500.0)
    assert len(encoded.encode("utf-8")) <= 6144
    parsed = json.loads(encoded)
    assert parsed["truncated"] is True
    assert parsed["llm_call_count"] == 32
    assert len(parsed["calls"]) < 32


def test_traced_outbound_requests_force_identity_accept_encoding(hook, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_TURN_TRACE", "1")
    calls: list = []
    trace_token = hook._TURN_TRACE.set(calls)
    try:
        req = _chat({"model": "Qwen/Qwen3-32B", "messages": []})
        req.headers["Accept-Encoding"] = "gzip, deflate, br"
        _send(hook, req, TURN)

        areq = _chat({"model": "Qwen/Qwen3-32B", "messages": []}, async_only=True)
        areq.headers["Accept-Encoding"] = "gzip"
        _asend(hook, areq, TURN)
    finally:
        hook._TURN_TRACE.reset(trace_token)

    assert len(hook.sent) == 2
    for sent in hook.sent:
        ae_keys = [k for k in sent.headers if k.lower() == "accept-encoding"]
        assert ae_keys == ["accept-encoding"]
        assert sent.headers["accept-encoding"] == "identity"


def _fake_aiohttp():
    aiohttp_mod = types.ModuleType("aiohttp")
    web_mod = types.ModuleType("aiohttp.web")

    def middleware(fn):
        return fn

    class Application:
        def __init__(self, *, middlewares=()):
            self.middlewares = list(middlewares)

    class Response:
        def __init__(self, *, body=b"", headers=None, content_type="application/json"):
            self.body = body
            self.headers = dict(headers or {})
            self.content_type = content_type
            self.prepared = False

    class StreamResponse:
        def __init__(self, *, headers=None, content_type="text/event-stream"):
            self.headers = dict(headers or {})
            if content_type and "content-type" not in {k.lower() for k in self.headers}:
                self.headers["content-type"] = content_type
            self.content_type = content_type
            self.prepared = False
            self.written: list[bytes] = []

        async def prepare(self, request):
            self.prepared = True

        async def write(self, data: bytes):
            self.written.append(bytes(data))

    web_mod.middleware = middleware
    web_mod.Application = Application
    web_mod.Response = Response
    web_mod.StreamResponse = StreamResponse
    aiohttp_mod.web = web_mod
    return aiohttp_mod, web_mod


def _load_hook_with_aiohttp(monkeypatch, tmp_path, response_factory=None):
    sent: list = []
    aiohttp_mod, web_mod = _fake_aiohttp()
    monkeypatch.setitem(sys.modules, "httpx", _fake_httpx(sent, response_factory=response_factory))
    monkeypatch.setitem(sys.modules, "aiohttp", aiohttp_mod)
    monkeypatch.setitem(sys.modules, "aiohttp.web", web_mod)
    monkeypatch.setenv("MODEL_BASE_URL", LLMD)
    monkeypatch.setenv("WARMUP_DONE_FILE", str(tmp_path / "agent-warmup-done"))
    monkeypatch.setattr(asyncio.BaseEventLoop, "run_in_executor", asyncio.BaseEventLoop.run_in_executor)
    spec = importlib.util.spec_from_file_location("llmd_sitecustomize_aiohttp_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.sent = sent
    return module, web_mod


def test_streaming_turn_emits_sse_turn_trace_once_before_done(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AGENT_TURN_TRACE", "1")
    mod, web_mod = _load_hook_with_aiohttp(monkeypatch, tmp_path)
    # Re-installing the hook must remain idempotent.
    mod._install_aiohttp_hook()

    app = web_mod.Application()
    mw = app.middlewares[0]
    req = types.SimpleNamespace(
        method="POST",
        path="/v1/chat/completions",
        headers=dict(TURN),
    )

    async def streaming_handler(request):
        resp = web_mod.StreamResponse(content_type="text/event-stream")
        await resp.prepare(request)
        # Simulate two outbound LLM calls during the turn.
        sys.modules["httpx"].Client().send(_chat({"model": "Qwen/Qwen3-32B", "messages": []}))
        sys.modules["httpx"].Client().send(_chat({"model": "Qwen/Qwen3-32B", "messages": []}))
        await resp.write(b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n')
        await resp.write(b"data: [DONE]\n\n")
        # A redundant second [DONE] must not emit a duplicate trace event.
        await resp.write(b"data: [DONE]\n\n")
        return resp

    resp = asyncio.run(mw(req, streaming_handler))
    assert "X-Agent-Turn-Trace" not in resp.headers
    wire = b"".join(resp.written).decode("utf-8")
    assert wire.count("event: agent.turn.trace\n") == 1

    trace_idx = wire.index("event: agent.turn.trace\n")
    done_idx = wire.index("data: [DONE]\n\n")
    assert trace_idx < done_idx

    trace_block = wire[trace_idx:done_idx].strip()
    lines = trace_block.splitlines()
    assert lines[0] == "event: agent.turn.trace"
    assert lines[1].startswith("data: ")
    trace = json.loads(lines[1][6:])
    assert trace["llm_call_count"] == 2
    assert len(trace["calls"]) == 2
    assert trace["turn_server_ms"] >= 0.0
    assert trace["inference_ms"] >= 0.0
    assert trace["actor_exec_ms"] >= 0.0


def test_non_streaming_turn_keeps_turn_trace_header_unchanged(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AGENT_TURN_TRACE", "1")
    mod, web_mod = _load_hook_with_aiohttp(monkeypatch, tmp_path)

    app = web_mod.Application()
    mw = app.middlewares[0]
    req = types.SimpleNamespace(
        method="POST",
        path="/v1/chat/completions",
        headers=dict(TURN),
    )

    async def json_handler(request):
        sys.modules["httpx"].Client().send(_chat({"model": "Qwen/Qwen3-32B", "messages": []}))
        return web_mod.Response(body=b'{"choices":[]}')

    resp = asyncio.run(mw(req, json_handler))
    assert "X-Agent-Turn-Trace" in resp.headers
    trace = json.loads(resp.headers["X-Agent-Turn-Trace"])
    assert trace["llm_call_count"] == 1
    assert len(trace["calls"]) == 1
    assert trace["turn_server_ms"] >= 0.0


def test_non_sse_stream_response_is_not_modified(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AGENT_TURN_TRACE", "1")
    mod, web_mod = _load_hook_with_aiohttp(monkeypatch, tmp_path)

    app = web_mod.Application()
    mw = app.middlewares[0]
    req = types.SimpleNamespace(
        method="POST",
        path="/v1/chat/completions",
        headers=dict(TURN),
    )

    async def binary_handler(request):
        resp = web_mod.StreamResponse(content_type="application/octet-stream")
        await resp.prepare(request)
        await resp.write(b"data: [DONE]\n\n")
        return resp

    resp = asyncio.run(mw(req, binary_handler))
    assert b"".join(resp.written) == b"data: [DONE]\n\n"


class _CloneableRequest:
    def __init__(self, method: str, path: str, headers: dict[str, str]):
        self.method = method
        self.path = path
        self.headers = dict(headers)
        self.cloned = False

    def clone(self, *, headers=None):
        cloned = _CloneableRequest(
            self.method,
            self.path,
            dict(self.headers if headers is None else headers),
        )
        cloned.cloned = True
        return cloned


def test_generic_session_header_bridges_to_hermes_session_header_in_middleware(
    monkeypatch, tmp_path
) -> None:
    mod, web_mod = _load_hook_with_aiohttp(monkeypatch, tmp_path)
    app = web_mod.Application()
    mw = app.middlewares[0]
    req = _CloneableRequest(
        "POST",
        "/v1/chat/completions",
        {
            "X-Session-Id": "sess-generic-42",
            "X-LLM-D-Inference-Objective": "premium-traffic",
        },
    )
    seen_headers: dict[str, str] = {}

    async def handler(request):
        seen_headers.update(request.headers)
        sys.modules["httpx"].Client().send(
            _chat({"model": "Qwen/Qwen3-32B", "messages": []})
        )
        return web_mod.Response(body=b'{"choices":[]}')

    asyncio.run(mw(req, handler))
    assert seen_headers["X-Hermes-Session-Id"] == "sess-generic-42"
    assert seen_headers["X-Session-Id"] == "sess-generic-42"
    assert "X-Hermes-Session-Id" not in req.headers
    (sent,) = mod.sent
    assert sent.headers["x-session-id"] == "sess-generic-42"
    assert sent.headers["x-llm-d-inference-objective"] == "premium-traffic"


def test_explicit_hermes_session_header_is_not_overwritten_by_generic_session_header(
    monkeypatch, tmp_path
) -> None:
    mod, web_mod = _load_hook_with_aiohttp(monkeypatch, tmp_path)
    app = web_mod.Application()
    mw = app.middlewares[0]
    req = _CloneableRequest(
        "POST",
        "/v1/chat/completions",
        {
            "X-Session-Id": "sess-generic-42",
            "x-hermes-session-id": "hermes-explicit-99",
        },
    )
    seen_request = None

    async def handler(request):
        nonlocal seen_request
        seen_request = request
        sys.modules["httpx"].Client().send(
            _chat({"model": "Qwen/Qwen3-32B", "messages": []})
        )
        return web_mod.Response(body=b'{"choices":[]}')

    asyncio.run(mw(req, handler))
    assert seen_request is req
    assert seen_request.headers["x-hermes-session-id"] == "hermes-explicit-99"
    assert "X-Hermes-Session-Id" not in seen_request.headers
    (sent,) = mod.sent
    assert sent.headers["x-session-id"] == "sess-generic-42"
    assert sent.headers["x-hermes-session-id"] == "hermes-explicit-99"


# --- host-scoping to MODEL_BASE_URL and router x-request-id preservation


def test_requests_to_other_hosts_and_ports_are_not_modified_or_traced(hook, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_TURN_TRACE", "1")
    calls: list = []
    trace_token = hook._TURN_TRACE.set(calls)
    turn_headers = {
        "x-session-id": "sess-generic-42",
        "x-hermes-session-id": "agent-0007-g1",
        "x-llm-d-inference-objective": "premium-traffic",
    }
    raw_payload = json.dumps({"model": "m", "messages": []}).encode("utf-8")
    try:
        other_host = _Request(
            "POST",
            "https://api.github.com/chat/completions",
            {"content-type": "application/json", "Accept-Encoding": "gzip"},
            raw_payload,
        )
        other_port = _Request(
            "POST",
            "http://agent-substrate-epp.llm-d-agent-substrate.svc.cluster.local:8080/v1/chat/completions",
            {"content-type": "application/json"},
            raw_payload,
            async_only=True,
        )
        _send(hook, other_host, turn_headers)
        _asend(hook, other_port, turn_headers)
    finally:
        hook._TURN_TRACE.reset(trace_token)

    assert hook.sent == [other_host, other_port]
    for sent in hook.sent:
        lower_keys = {k.lower() for k in sent.headers}
        assert "x-session-id" not in lower_keys
        assert "x-hermes-session-id" not in lower_keys
        assert "x-llm-d-inference-objective" not in lower_keys
        assert json.loads(sent._content) == {"model": "m", "messages": []}
    assert other_host.headers["Accept-Encoding"] == "gzip"
    assert calls == []


@pytest.mark.parametrize("env_value", [None, "", "   ", "not-a-valid-url"])
def test_unset_or_invalid_model_base_url_fails_closed(hook, monkeypatch, env_value) -> None:
    if env_value is None:
        monkeypatch.delenv("MODEL_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("MODEL_BASE_URL", env_value)
    monkeypatch.setenv("AGENT_TURN_TRACE", "1")
    calls: list = []
    trace_token = hook._TURN_TRACE.set(calls)
    req = _chat({"model": "m", "messages": []})
    try:
        _send(hook, req, TURN)
    finally:
        hook._TURN_TRACE.reset(trace_token)

    assert hook.sent == [req]
    lower_keys = {k.lower() for k in req.headers}
    assert "x-hermes-session-id" not in lower_keys
    assert "x-llm-d-inference-objective" not in lower_keys
    assert json.loads(req.read()) == {"model": "m", "messages": []}
    assert calls == []


def test_model_base_url_matches_case_insensitively_and_by_default_port(hook, monkeypatch) -> None:
    monkeypatch.setenv(
        "MODEL_BASE_URL",
        "http://AGENT-SUBSTRATE-EPP.LLM-D-AGENT-SUBSTRATE.SVC.CLUSTER.LOCAL:80/v1",
    )
    _send(hook, _chat({"model": "m", "messages": []}), TURN)
    (sent,) = hook.sent
    assert sent.headers["x-hermes-session-id"] == "agent-0007-g1"
    assert json.loads(sent.read())["chat_template_kwargs"] == {"enable_thinking": False}


def test_trace_preserves_router_x_request_id_and_falls_back_to_body_id(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("AGENT_TURN_TRACE", "1")
    responses = [
        lambda req: _Response(
            200,
            headers={
                "content-type": "application/json",
                "x-request-id": "router-req-123",
                "x-envoy-upstream-service-time": "14.5",
            },
            json={
                "id": "chatcmpl-body-999",
                "model": "Qwen/Qwen3-32B",
                "choices": [{"finish_reason": "stop"}],
            },
            request=req,
        ),
        lambda req: _Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "id": "chatcmpl-fallback-777",
                "model": "Qwen/Qwen3-32B",
                "choices": [{"finish_reason": "stop"}],
            },
            request=req,
        ),
    ]
    mod, _ = _load_hook_with_aiohttp(
        monkeypatch, tmp_path, response_factory=lambda req: responses.pop(0)(req)
    )
    calls: list = []
    trace_token = mod._TURN_TRACE.set(calls)
    try:
        _send(mod, _chat({"model": "Qwen/Qwen3-32B", "messages": []}), TURN)
        _send(mod, _chat({"model": "Qwen/Qwen3-32B", "messages": []}), TURN)
    finally:
        mod._TURN_TRACE.reset(trace_token)

    assert len(calls) == 2
    assert calls[0]["request_id"] == "router-req-123"
    assert calls[0]["routed_endpoint"] is None
    assert calls[0]["envoy_upstream_ms"] == 14.5
    assert calls[1]["request_id"] == "chatcmpl-fallback-777"

    # SSE tap must also preserve an existing x-request-id header.
    sse_entry: dict = {"request_id": "router-sse-555", "duration_ms": 0.0}
    tap = mod._SSETraceTap(sse_entry, 0.0, parse_sse=True)
    tap.feed(b'data: {"id":"chatcmpl-sse-ignored","choices":[{"finish_reason":"stop"}]}\n\n')
    tap.finish()
    assert sse_entry["request_id"] == "router-sse-555"


# --- real aiohttp + httpx end-to-end integration test


def test_real_aiohttp_and_httpx_end_to_end_middleware_bridge_and_sse_trace(
    monkeypatch, tmp_path
) -> None:
    aiohttp_web = pytest.importorskip("aiohttp.web")
    aiohttp_test_utils = pytest.importorskip("aiohttp.test_utils")
    httpx = pytest.importorskip("httpx")

    # Restore real library methods cleanly after the test so global state never leaks.
    monkeypatch.setattr(httpx.Client, "send", httpx.Client.send)
    monkeypatch.setattr(httpx.AsyncClient, "send", httpx.AsyncClient.send)
    monkeypatch.setattr(aiohttp_web.Application, "__init__", aiohttp_web.Application.__init__)
    monkeypatch.setattr(aiohttp_web.StreamResponse, "write", aiohttp_web.StreamResponse.write)
    monkeypatch.setattr(
        asyncio.BaseEventLoop, "run_in_executor", asyncio.BaseEventLoop.run_in_executor
    )
    monkeypatch.setenv("MODEL_BASE_URL", LLMD)
    monkeypatch.setenv("AGENT_TURN_TRACE", "1")
    monkeypatch.setenv("WARMUP_DONE_FILE", str(tmp_path / "agent-warmup-done"))
    (tmp_path / "agent-warmup-done").write_text("", encoding="utf-8")

    spec = importlib.util.spec_from_file_location("llmd_sitecustomize_real_libs", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    observed_upstream: list[tuple[str, dict[str, str], bytes]] = []
    observed_handler_headers: list[dict[str, str]] = []

    def _mock_transport_handler(request: httpx.Request) -> httpx.Response:
        observed_upstream.append(
            (str(request.url), {k.lower(): v for k, v in request.headers.items()}, request.content)
        )
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={"ok": True}, request=request)
        if request.headers.get("x-test-mode") == "sse-no-req-id":
            chunks = [
                b'data: {"id":"chatcmpl-sse-7","model":"Qwen/Qwen3-32B",',
                b'"choices":[{"delta":{"content":"hi"}}]}\n\n',
                b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":12,"completion_tokens":3,"total_tokens":15,'
                b'"prompt_tokens_details":{"cached_tokens":9}}}\n\n',
                b"data: [DONE]\n\n",
            ]

            class _SSEStream(httpx.SyncByteStream):
                def __iter__(self):
                    yield from chunks

            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_SSEStream(),
                request=request,
            )
        return httpx.Response(
            200,
            headers={
                "content-type": "application/json",
                "x-request-id": "router-req-42",
                "x-envoy-upstream-service-time": "7.25",
            },
            json={
                "id": "chatcmpl-body-1",
                "model": "Qwen/Qwen3-32B",
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 2,
                    "total_tokens": 12,
                    "prompt_tokens_details": {"cached_tokens": 4},
                },
            },
            request=request,
        )

    transport = httpx.MockTransport(_mock_transport_handler)

    async def _run() -> None:
        app = aiohttp_web.Application()

        async def chat_handler(request: aiohttp_web.Request):
            observed_handler_headers.append(dict(request.headers))
            payload = await request.json()
            if payload.get("stream"):
                with httpx.Client(transport=transport) as client:
                    # 1. Router call: must get session/tier headers, identity encoding, thinking disabled, and trace.
                    client.post(
                        f"{LLMD}/chat/completions",
                        json={"model": "Qwen/Qwen3-32B", "messages": [{"role": "user", "content": "hi"}]},
                    )
                    # 2. Non-router call: must NOT get session/tier headers, body rewrite, or trace.
                    client.post(
                        "https://api.github.com/chat/completions",
                        json={"model": "other", "messages": []},
                    )
                resp = aiohttp_web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await resp.prepare(request)
                await resp.write(b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n')
                await resp.write(b"data: [DONE]\n\n")
                await resp.write_eof()
                return resp

            # Non-streaming outer turn calling a streaming upstream SSE without x-request-id.
            with httpx.Client(transport=transport) as client:
                with client.stream(
                    "POST",
                    f"{LLMD}/chat/completions",
                    headers={"x-test-mode": "sse-no-req-id"},
                    json={"model": "Qwen/Qwen3-32B", "stream": True, "messages": []},
                ) as upstream_resp:
                    for _ in upstream_resp.iter_bytes():
                        pass
            return aiohttp_web.json_response({"choices": [{"message": {"content": "done"}}]})

        app.router.add_post("/v1/chat/completions", chat_handler)

        async with aiohttp_test_utils.TestServer(app) as server:
            async with aiohttp_test_utils.TestClient(server) as client:
                # Streaming turn sending only X-Session-Id (must bridge to X-Hermes-Session-Id).
                r1 = await client.post(
                    "/v1/chat/completions",
                    headers={
                        "X-Session-Id": "sess-real-99",
                        "x-llm-d-inference-objective": "premium-traffic",
                    },
                    json={"stream": True},
                )
                assert r1.status == 200
                wire = await r1.text()
                assert "X-Agent-Turn-Trace" not in r1.headers
                assert wire.count("event: agent.turn.trace\n") == 1
                trace_idx = wire.index("event: agent.turn.trace\n")
                done_idx = wire.index("data: [DONE]\n\n")
                assert trace_idx < done_idx
                trace_line = wire[trace_idx:done_idx].strip().splitlines()[1]
                sse_trace = json.loads(trace_line[6:])
                assert sse_trace["llm_call_count"] == 1
                assert len(sse_trace["calls"]) == 1
                assert sse_trace["calls"][0]["request_id"] == "router-req-42"
                assert sse_trace["calls"][0]["envoy_upstream_ms"] == 7.25
                assert sse_trace["calls"][0]["usage"]["cached_tokens"] == 4

                # Non-streaming turn with SSE upstream lacking x-request-id (falls back to body id).
                r2 = await client.post(
                    "/v1/chat/completions",
                    headers={
                        "X-Session-Id": "sess-real-100",
                        "x-llm-d-inference-objective": "standard-traffic",
                    },
                    json={"stream": False},
                )
                assert r2.status == 200
                assert "X-Agent-Turn-Trace" in r2.headers
                hdr_trace = json.loads(r2.headers["X-Agent-Turn-Trace"])
                assert hdr_trace["llm_call_count"] == 1
                assert hdr_trace["calls"][0]["request_id"] == "chatcmpl-sse-7"
                assert hdr_trace["calls"][0]["finish_reason"] == "stop"
                assert hdr_trace["calls"][0]["usage"]["cached_tokens"] == 9

    asyncio.run(_run())

    # Verify X-Session-Id -> X-Hermes-Session-Id bridging happened inside real aiohttp request.clone().
    assert observed_handler_headers[0]["X-Hermes-Session-Id"] == "sess-real-99"
    assert observed_handler_headers[1]["X-Hermes-Session-Id"] == "sess-real-100"

    # Verify outbound router call vs non-router call separation.
    router_url, router_hdrs, router_body = observed_upstream[0]
    github_url, github_hdrs, github_body = observed_upstream[1]
    assert router_url == f"{LLMD}/chat/completions"
    assert router_hdrs["x-session-id"] == "sess-real-99"
    assert router_hdrs["x-llm-d-inference-objective"] == "premium-traffic"
    assert router_hdrs["accept-encoding"] == "identity"
    assert json.loads(router_body)["chat_template_kwargs"] == {"enable_thinking": False}

    assert github_url == "https://api.github.com/chat/completions"
    assert "x-session-id" not in github_hdrs
    assert "x-hermes-session-id" not in github_hdrs
    assert "x-llm-d-inference-objective" not in github_hdrs
    assert json.loads(github_body) == {"model": "other", "messages": []}


# --- review fixes: duplicate headers, scheme matching, transfer-encoding, >32 trace cap, idempotency


class _MultiHeaders:
    """Minimal multi-value header mapping preserving duplicate insertion order."""

    def __init__(self, pairs: list[tuple[str, str]]) -> None:
        self._pairs = list(pairs)

    def items(self):
        return list(self._pairs)


def test_duplicate_inbound_headers_keep_first_value(hook) -> None:
    inbound = _MultiHeaders(
        [
            ("X-Hermes-Session-Id", "real-session-1"),
            ("x-hermes-session-id", "agent-warmup-spoof"),
            ("X-Session-Id", "generic-1"),
            ("x-session-id", "agent-warmup-spoof-2"),
        ]
    )
    sanitized = hook._sanitize_headers(inbound)
    assert sanitized == {
        "x-session-id": "generic-1",
        "x-hermes-session-id": "real-session-1",
    }
    assert not hook._is_warmup_session(sanitized)


def test_scheme_mismatch_and_non_http_schemes_are_rejected(hook, monkeypatch) -> None:
    monkeypatch.setenv("MODEL_BASE_URL", "https://router.example:8443/v1")
    monkeypatch.setenv("AGENT_TURN_TRACE", "1")
    calls: list = []
    trace_token = hook._TURN_TRACE.set(calls)
    try:
        plaintext = _Request(
            "POST",
            "http://router.example:8443/v1/chat/completions",
            {"content-type": "application/json"},
            json.dumps({"model": "m", "messages": []}).encode("utf-8"),
        )
        _send(hook, plaintext, TURN)
    finally:
        hook._TURN_TRACE.reset(trace_token)

    assert hook.sent == [plaintext]
    assert "x-hermes-session-id" not in {k.lower() for k in plaintext.headers}
    assert json.loads(plaintext.read()) == {"model": "m", "messages": []}
    assert calls == []
    assert hook._normalize_host_port("ftp", "router.example", 21) is None
    assert hook._normalize_host_port("ws", "router.example", 80) is None
    assert hook._normalize_host_port("HTTPS", "Router.Example", None) == ("https", "router.example", 443)


def test_transfer_encoding_is_dropped_when_body_is_rewritten(hook) -> None:
    req = _Request(
        "POST",
        f"{LLMD}/chat/completions",
        {
            "content-type": "application/json",
            "Content-Length": "1",
            "Transfer-Encoding": "chunked",
        },
        json.dumps({"model": "m", "messages": []}).encode("utf-8"),
    )
    _send(hook, req, TURN)
    (sent,) = hook.sent
    lower_keys = {k.lower() for k in sent.headers}
    assert "content-length" not in lower_keys
    assert "transfer-encoding" not in lower_keys


def test_turn_trace_counts_dropped_calls_and_includes_duration_beyond_32(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("AGENT_TURN_TRACE", "1")
    monkeypatch.setenv("WARMUP_DONE_FILE", str(tmp_path / "agent-warmup-done"))
    (tmp_path / "agent-warmup-done").write_text("", encoding="utf-8")

    # Give each upstream call a small deterministic duration (> 0) via monotonic advance.
    fake_now = [100.0]
    monkeypatch.setattr(time_mod := __import__("time"), "monotonic", lambda: fake_now[0])

    def _slow_resp(req):
        fake_now[0] += 0.01  # 10 ms per LLM call
        return _Response(
            200,
            headers={"content-type": "application/json"},
            json={"id": "c1", "model": "Qwen/Qwen3-32B", "choices": [{"finish_reason": "stop"}]},
            request=req,
        )

    mod, web_mod = _load_hook_with_aiohttp(monkeypatch, tmp_path, response_factory=_slow_resp)
    app = web_mod.Application()
    mw = app.middlewares[0]
    req = types.SimpleNamespace(method="POST", path="/v1/chat/completions", headers=dict(TURN))

    async def many_calls_handler(request):
        client = sys.modules["httpx"].Client()
        for _ in range(35):
            client.send(_chat({"model": "Qwen/Qwen3-32B", "messages": []}))
        fake_now[0] += 0.05  # 50 ms actor overhead
        return web_mod.Response(body=b'{"choices":[]}')

    resp = asyncio.run(mw(req, many_calls_handler))
    trace = json.loads(resp.headers["X-Agent-Turn-Trace"])
    assert trace["llm_call_count"] == 35
    assert 0 < len(trace["calls"]) <= 32
    assert trace["truncated"] is True
    assert trace["inference_ms"] == pytest.approx(350.0, abs=0.5)
    assert trace["turn_server_ms"] == pytest.approx(400.0, abs=0.5)
    assert trace["actor_exec_ms"] == pytest.approx(50.0, abs=0.5)

    # Streaming turn uses the 65536-byte SSE cap so all 32 retained calls fit while still
    # reporting llm_call_count=35, truncated=True, and total inference_ms=350.0.
    async def many_calls_sse_handler(request):
        resp_sse = web_mod.StreamResponse(content_type="text/event-stream")
        await resp_sse.prepare(request)
        client = sys.modules["httpx"].Client()
        for _ in range(35):
            client.send(_chat({"model": "Qwen/Qwen3-32B", "messages": []}))
        fake_now[0] += 0.05
        await resp_sse.write(b"data: [DONE]\n\n")
        return resp_sse

    sse_resp = asyncio.run(mw(req, many_calls_sse_handler))
    wire = b"".join(sse_resp.written).decode("utf-8")
    trace_line = [ln for ln in wire.splitlines() if ln.startswith("data: {")][0]
    sse_trace = json.loads(trace_line[6:])
    assert sse_trace["llm_call_count"] == 35
    assert len(sse_trace["calls"]) == 32
    assert sse_trace["truncated"] is True
    assert sse_trace["inference_ms"] == pytest.approx(350.0, abs=0.5)
    assert sse_trace["turn_server_ms"] == pytest.approx(400.0, abs=0.5)
    assert sse_trace["actor_exec_ms"] == pytest.approx(50.0, abs=0.5)


def test_serialize_turn_trace_snapshots_call_dicts_inside_lock(hook) -> None:
    call_entry = {"duration_ms": 25.0, "model": "m", "finish_reason": "stop"}
    calls = [call_entry]
    encoded = hook._serialize_turn_trace(calls, turn_server_ms=30.0)
    call_entry["duration_ms"] = 999.0
    parsed = json.loads(encoded)
    assert parsed["inference_ms"] == 25.0
    assert parsed["calls"][0]["duration_ms"] == 25.0


def test_hook_installers_are_idempotent_and_do_not_double_wrap(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("AGENT_TURN_TRACE", "1")
    mod, web_mod = _load_hook_with_aiohttp(monkeypatch, tmp_path)
    httpx_mod = sys.modules["httpx"]

    send_before = httpx_mod.Client.send
    asend_before = httpx_mod.AsyncClient.send
    exec_before = asyncio.BaseEventLoop.run_in_executor

    assert getattr(send_before, "_llmd_trace_wrapped", False) is True
    assert getattr(asend_before, "_llmd_trace_wrapped", False) is True
    assert getattr(exec_before, "_llmd_trace_wrapped", False) is True

    mod._install_httpx_hook()
    mod._install_context_executor_propagation()

    assert httpx_mod.Client.send is send_before
    assert httpx_mod.AsyncClient.send is asend_before
    assert asyncio.BaseEventLoop.run_in_executor is exec_before

    calls: list = []
    trace_token = mod._TURN_TRACE.set(calls)
    try:
        _send(mod, _chat({"model": "Qwen/Qwen3-32B", "messages": []}), TURN)
    finally:
        mod._TURN_TRACE.reset(trace_token)
    assert len(calls) == 1


def test_stream_write_skips_env_lookup_when_trace_state_is_absent(
    monkeypatch, tmp_path
) -> None:
    mod, web_mod = _load_hook_with_aiohttp(monkeypatch, tmp_path)
    monkeypatch.setattr(
        mod,
        "_turn_trace_enabled",
        lambda: (_ for _ in ()).throw(AssertionError("_turn_trace_enabled should not run")),
    )
    resp = web_mod.StreamResponse(content_type="text/event-stream")
    asyncio.run(resp.prepare(None))
    asyncio.run(resp.write(b"data: [DONE]\n\n"))
    assert b"".join(resp.written) == b"data: [DONE]\n\n"
