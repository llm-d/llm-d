"""Unit tests for guides/agent-substrate/actors/hermes/sitecustomize.py.

The module patches `httpx` and `aiohttp` when it is imported. Neither library
is installed in CI, so each test imports it against a small stand-in `httpx`
that models only what the hook touches.
"""

import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import types

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "guides/agent-substrate/actors/hermes/sitecustomize.py"
LLMD = "http://agent-substrate-epp.llm-d-agent-substrate.svc.cluster.local/v1"


class _Url:
    def __init__(self, raw: str):
        self.raw = raw
        self.path = "/" + raw.split("://", 1)[-1].split("/", 1)[-1]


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
    def __init__(self, status_code, headers=None, json=None, content=None, request=None):
        self.status_code = status_code
        self.headers = headers or {}
        self.json_body = json
        self.content = content
        self.request = request


def _fake_httpx(sent: list) -> types.ModuleType:
    module = types.ModuleType("httpx")

    class Client:
        def send(self, request, *args, **kwargs):
            sent.append(request)
            return _Response(200, json={"upstream": True}, request=request)

    class AsyncClient:
        async def send(self, request, *args, **kwargs):
            sent.append(request)
            return _Response(200, json={"upstream": True}, request=request)

    module.Client, module.AsyncClient = Client, AsyncClient
    module.Request, module.Response = _Request, _Response
    return module


@pytest.fixture
def hook(monkeypatch, tmp_path):
    """The module imported against the stand-in httpx, with the warm-up still running."""
    sent: list = []
    monkeypatch.setitem(sys.modules, "httpx", _fake_httpx(sent))
    monkeypatch.setitem(sys.modules, "aiohttp", None)  # import aiohttp.web -> ModuleNotFoundError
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


def _load_hook_with_aiohttp(monkeypatch, tmp_path):
    sent: list = []
    aiohttp_mod, web_mod = _fake_aiohttp()
    monkeypatch.setitem(sys.modules, "httpx", _fake_httpx(sent))
    monkeypatch.setitem(sys.modules, "aiohttp", aiohttp_mod)
    monkeypatch.setitem(sys.modules, "aiohttp.web", web_mod)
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
