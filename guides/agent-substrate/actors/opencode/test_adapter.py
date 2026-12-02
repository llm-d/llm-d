#!/usr/bin/env python3
"""Unit and integration tests for the OpenCode interactive actor adapter."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import tempfile
import unittest

import aiohttp
from aiohttp import web

import adapter


class PureHelperTests(unittest.TestCase):
    def test_verify_bearer_token(self) -> None:
        self.assertTrue(adapter.verify_bearer_token("Bearer secret-123", "secret-123"))
        self.assertTrue(adapter.verify_bearer_token("bearer secret-123", "secret-123"))
        self.assertFalse(adapter.verify_bearer_token("Bearer wrong", "secret-123"))
        self.assertFalse(adapter.verify_bearer_token("Basic secret-123", "secret-123"))
        self.assertFalse(adapter.verify_bearer_token(None, "secret-123"))
        self.assertFalse(adapter.verify_bearer_token("Bearer ", "secret-123"))

    def test_sanitize_turn_headers(self) -> None:
        headers = {
            "X-Hermes-Session-Id": "sess-oc-1",
            "x-llm-d-inference-objective": "premium-traffic",
            "X-Other": "ignored",
        }
        self.assertEqual(
            adapter.sanitize_turn_headers(headers),
            {
                "x-hermes-session-id": "sess-oc-1",
                "x-llm-d-inference-objective": "premium-traffic",
            },
        )
        bad = {
            "X-Hermes-Session-Id": "bad\r\nheader",
            "x-llm-d-inference-objective": "has spaces",
        }
        self.assertEqual(adapter.sanitize_turn_headers(bad), {})

    def test_extract_latest_user_prompt(self) -> None:
        self.assertEqual(
            adapter.extract_latest_user_prompt(
                {
                    "messages": [
                        {"role": "system", "content": "sys"},
                        {"role": "user", "content": "first"},
                        {"role": "assistant", "content": "reply"},
                        {"role": "user", "content": "second prompt"},
                    ]
                }
            ),
            "second prompt",
        )
        self.assertEqual(
            adapter.extract_latest_user_prompt(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "hello "},
                                {"type": "text", "text": "world"},
                            ],
                        }
                    ]
                }
            ),
            "hello world",
        )
        with self.assertRaises(ValueError):
            adapter.extract_latest_user_prompt({"messages": []})
        with self.assertRaises(ValueError):
            adapter.extract_latest_user_prompt(
                {"messages": [{"role": "assistant", "content": "only assistant"}]}
            )

    def test_build_upstream_url_avoids_duplicate_v1(self) -> None:
        self.assertEqual(
            adapter.build_upstream_url(
                "http://epp.ns.svc:80/v1", "/v1/chat/completions"
            ),
            "http://epp.ns.svc:80/v1/chat/completions",
        )
        self.assertEqual(
            adapter.build_upstream_url(
                "http://epp.ns.svc:80/v1/", "/v1/chat/completions", "foo=bar"
            ),
            "http://epp.ns.svc:80/v1/chat/completions?foo=bar",
        )
        self.assertEqual(
            adapter.build_upstream_url(
                "http://epp.ns.svc:80/v1", "/chat/completions"
            ),
            "http://epp.ns.svc:80/v1/chat/completions",
        )
        self.assertEqual(
            adapter.build_upstream_url(
                "http://epp.ns.svc:80", "/v1/chat/completions"
            ),
            "http://epp.ns.svc:80/v1/chat/completions",
        )

    def test_serialize_turn_trace_truncates_under_6144_bytes(self) -> None:
        calls = [
            {
                "started_at": 1700000000.0 + idx,
                "duration_ms": 12.5,
                "status_code": 200,
                "target_host": "agent-substrate-epp.llm-d-agent-substrate.svc.cluster.local",
                "path": "/v1/chat/completions",
                "model": "Qwen/Qwen3-32B",
                "request_id": f"chatcmpl-{'x' * 120}-{idx}",
                "routed_endpoint": "10.0.0.42:8000",
                "envoy_upstream_ms": 11.2,
                "finish_reason": "stop",
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "total_tokens": 120,
                    "cached_tokens": 80,
                },
            }
            for idx in range(32)
        ]
        encoded = adapter.serialize_turn_trace(calls, turn_server_ms=500.0)
        self.assertLessEqual(len(encoded.encode("utf-8")), 6144)
        parsed = json.loads(encoded)
        self.assertTrue(parsed.get("truncated"))
        self.assertEqual(parsed["llm_call_count"], 32)
        self.assertEqual(parsed["inference_ms"], 400.0)
        self.assertEqual(parsed["actor_exec_ms"], 100.0)
        self.assertLess(len(parsed["calls"]), 32)

    def test_opencode_json_template_preserves_dollar_schema(self) -> None:
        tmpl_path = pathlib.Path(__file__).resolve().parent / "opencode.json.tmpl"
        raw = tmpl_path.read_text(encoding="utf-8")
        rendered = (
            raw.replace("${MODEL_NAME}", json.dumps("Qwen/Qwen3-32B")[1:-1])
            .replace("${CONTEXT_LENGTH}", "65536")
            .replace("${MAX_TOKENS}", "4096")
        )
        parsed = json.loads(rendered)
        self.assertEqual(parsed["$schema"], "https://opencode.ai/config.json")
        self.assertEqual(parsed["model"], "llmd/Qwen/Qwen3-32B")
        self.assertEqual(
            parsed["provider"]["llmd"]["options"]["baseURL"],
            "http://127.0.0.1:8082/v1",
        )
        self.assertEqual(parsed["permission"]["*"], "allow")
        self.assertEqual(parsed["permission"]["question"], "deny")

    def test_config_boundary_validation(self) -> None:
        with self.assertRaises(adapter.AdapterConfigError):
            adapter.AdapterConfig(api_server_key="", model_base_url="http://127.0.0.1:9000/v1")
        with self.assertRaises(adapter.AdapterConfigError):
            adapter.AdapterConfig(api_server_key="k", model_base_url="ftp://bad")
        with self.assertRaises(adapter.AdapterConfigError):
            adapter.AdapterConfig(
                api_server_key="k",
                model_base_url="http://127.0.0.1:9000/v1",
                api_port=70000,
            )

    def test_clamp_max_tokens_for_overflow(self) -> None:
        err = json.dumps(
            {
                "object": "error",
                "message": (
                    "'max_tokens' or 'max_completion_tokens' is too large: 4096. "
                    "This model's maximum context length is 16384 tokens and your "
                    "request has 14003 input tokens (4096 > 16384 - 14003)."
                ),
            }
        ).encode("utf-8")
        req_body = json.dumps(
            {"model": "m", "max_tokens": 4096, "max_completion_tokens": 4096}
        ).encode("utf-8")
        clamped = adapter.clamp_max_tokens_for_overflow(req_body, err)
        self.assertIsNotNone(clamped)
        parsed = json.loads(clamped.decode("utf-8"))
        self.assertEqual(parsed["max_tokens"], 2381)
        self.assertEqual(parsed["max_completion_tokens"], 2381)

        # Too little budget left (< 128) -> propagate 400 so OpenCode compacts.
        tiny_err = (
            b"This model's maximum context length is 16384 tokens and your request has 16300 input tokens"
        )
        self.assertIsNone(adapter.clamp_max_tokens_for_overflow(req_body, tiny_err))

        # Unrelated 400 -> do not retry.
        self.assertIsNone(adapter.clamp_max_tokens_for_overflow(req_body, b"invalid model"))


class AdapterIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.sessions_file = os.path.join(self._tmpdir.name, "opencode-sessions.json")
        self.observed_llmd_headers: list[dict[str, str]] = []
        self.observed_llmd_bodies: list[dict] = []
        self.created_oc_sessions: list[dict] = []
        self.oc_healthy = True
        self.oc_return_error = False
        self.stream_mode = True
        self.llmd_max_context: int | None = None
        self.llmd_simulated_input_tokens: int = 0

        # 1. Mock llm-d OpenAI server.
        llmd_app = web.Application()
        llmd_app.router.add_post("/v1/chat/completions", self._handle_mock_llmd)
        self._llmd_runner = web.AppRunner(llmd_app)
        await self._llmd_runner.setup()
        self._llmd_site = web.TCPSite(self._llmd_runner, "127.0.0.1", 0)
        await self._llmd_site.start()
        llmd_port = self._llmd_site._server.sockets[0].getsockname()[1]
        self.llmd_base_url = f"http://127.0.0.1:{llmd_port}/v1"

        # 2. Adapter (proxy + api + ready) wired to mock opencode + mock llm-d.
        oc_app = web.Application()
        oc_app.router.add_get("/global/health", self._handle_oc_health)
        oc_app.router.add_post("/session", self._handle_oc_create_session)
        oc_app.router.add_post("/session/{id}/message", self._handle_oc_message)
        self._oc_runner = web.AppRunner(oc_app)
        await self._oc_runner.setup()
        self._oc_site = web.TCPSite(self._oc_runner, "127.0.0.1", 0)
        await self._oc_site.start()
        oc_port = self._oc_site._server.sockets[0].getsockname()[1]

        config = adapter.AdapterConfig(
            api_server_key="test-key-secret",
            model_base_url=self.llmd_base_url,
            model_name="Qwen/Qwen3-32B",
            opencode_base_url=f"http://127.0.0.1:{oc_port}",
            session_map_path=self.sessions_file,
        )
        self.actor_adapter = adapter.OpenCodeActorAdapter(config)
        await self.actor_adapter.start()

        self._api_runner = web.AppRunner(self.actor_adapter.create_api_app())
        await self._api_runner.setup()
        self._api_site = web.TCPSite(self._api_runner, "127.0.0.1", 0)
        await self._api_site.start()
        self.api_port = self._api_site._server.sockets[0].getsockname()[1]

        self._ready_runner = web.AppRunner(self.actor_adapter.create_ready_app())
        await self._ready_runner.setup()
        self._ready_site = web.TCPSite(self._ready_runner, "127.0.0.1", 0)
        await self._ready_site.start()
        self.ready_port = self._ready_site._server.sockets[0].getsockname()[1]

        self._proxy_runner = web.AppRunner(self.actor_adapter.create_proxy_app())
        await self._proxy_runner.setup()
        self._proxy_site = web.TCPSite(self._proxy_runner, "127.0.0.1", 0)
        await self._proxy_site.start()
        self.proxy_port = self._proxy_site._server.sockets[0].getsockname()[1]

        self.client = aiohttp.ClientSession()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        for runner in (
            self._proxy_runner,
            self._ready_runner,
            self._api_runner,
            self._oc_runner,
            self._llmd_runner,
        ):
            await runner.cleanup()
        await self.actor_adapter.close()
        self._tmpdir.cleanup()

    async def _handle_mock_llmd(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        self.observed_llmd_headers.append(dict(request.headers))
        self.observed_llmd_bodies.append(body)
        await asyncio.sleep(0.01)

        if self.llmd_max_context is not None:
            req_max = body.get("max_tokens") or body.get("max_completion_tokens") or 0
            remaining = self.llmd_max_context - self.llmd_simulated_input_tokens
            if req_max > remaining:
                return web.json_response(
                    {
                        "object": "error",
                        "message": (
                            f"'max_tokens' or 'max_completion_tokens' is too large: {req_max}. "
                            f"This model's maximum context length is {self.llmd_max_context} tokens "
                            f"and your request has {self.llmd_simulated_input_tokens} input tokens "
                            f"({req_max} > {self.llmd_max_context} - {self.llmd_simulated_input_tokens})."
                        ),
                    },
                    status=400,
                )

        if self.stream_mode and body.get("stream"):
            resp = web.StreamResponse(
                status=200,
                headers={
                    "Content-Type": "text/event-stream",
                    "x-llm-d-endpoint": "10.0.0.7:8000",
                    "x-envoy-upstream-service-time": "12",
                },
            )
            await resp.prepare(request)
            c1 = json.dumps(
                {
                    "id": "chatcmpl-stream-1",
                    "object": "chat.completion.chunk",
                    "model": "Qwen/Qwen3-32B",
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hello"}}],
                }
            )
            c2 = json.dumps(
                {
                    "id": "chatcmpl-stream-1",
                    "object": "chat.completion.chunk",
                    "model": "Qwen/Qwen3-32B",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {
                        "prompt_tokens": 50,
                        "completion_tokens": 10,
                        "total_tokens": 60,
                        "prompt_tokens_details": {"cached_tokens": 32},
                    },
                }
            )
            await resp.write(f"data: {c1}\n\n".encode("utf-8"))
            await resp.write(f"data: {c2}\n\ndata: [DONE]\n\n".encode("utf-8"))
            await resp.write_eof()
            return resp

        return web.json_response(
            {
                "id": "chatcmpl-json-1",
                "object": "chat.completion",
                "model": "Qwen/Qwen3-32B",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Buffered OK"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 25,
                    "completion_tokens": 5,
                    "total_tokens": 30,
                    "prompt_tokens_details": {"cached_tokens": 16},
                },
            },
            headers={"x-selected-pod": "vllm-decode-0"},
        )

    async def _handle_oc_health(self, request: web.Request) -> web.Response:
        del request
        if self.oc_healthy:
            return web.json_response({"healthy": True, "version": "1.19.6"})
        return web.json_response({"healthy": False}, status=503)

    async def _handle_oc_create_session(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.created_oc_sessions.append(body)
        return web.json_response({"id": f"ses_mock_{len(self.created_oc_sessions)}"})

    async def _handle_oc_message(self, request: web.Request) -> web.Response:
        oc_id = request.match_info["id"]
        body = await request.json()
        prompt = body["parts"][0]["text"]
        if self.oc_return_error:
            return web.json_response(
                {
                    "info": {
                        "id": "msg_err",
                        "sessionID": oc_id,
                        "error": {"name": "APIError", "message": "upstream boom"},
                    },
                    "parts": [],
                }
            )

        # Simulate OpenCode making an outbound OpenAI call through 127.0.0.1:8082.
        proxy_url = f"http://127.0.0.1:{self.proxy_port}/v1/chat/completions"
        async with self.client.post(
            proxy_url,
            json={
                "model": "Qwen/Qwen3-32B",
                "stream": self.stream_mode,
                "messages": [{"role": "user", "content": prompt}],
            },
        ) as resp:
            self.assertEqual(resp.status, 200)
            await resp.read()

        return web.json_response(
            {
                "info": {"id": "msg_ok_1", "sessionID": oc_id, "role": "assistant"},
                "parts": [
                    {"type": "step-start"},
                    {"type": "text", "text": f"Echo from {oc_id}: {prompt}"},
                    {"type": "step-finish"},
                ],
            }
        )

    async def test_ready_reflects_opencode_health(self) -> None:
        async with self.client.get(f"http://127.0.0.1:{self.ready_port}/ready") as resp:
            self.assertEqual(resp.status, 200)
            data = await resp.json()
            self.assertTrue(data["ready"])

        self.oc_healthy = False
        async with self.client.get(f"http://127.0.0.1:{self.ready_port}/ready") as resp:
            self.assertEqual(resp.status, 503)

    async def test_auth_and_validation_boundaries(self) -> None:
        url = f"http://127.0.0.1:{self.api_port}/v1/chat/completions"
        async with self.client.post(url, json={"messages": [{"role": "user", "content": "hi"}]}) as resp:
            self.assertEqual(resp.status, 401)

        async with self.client.post(
            url,
            headers={"Authorization": "Bearer test-key-secret"},
            json={"messages": []},
        ) as resp:
            self.assertEqual(resp.status, 400)

    async def test_streaming_and_buffered_turns_propagate_headers_and_trace(self) -> None:
        url = f"http://127.0.0.1:{self.api_port}/v1/chat/completions"
        headers = {
            "Authorization": "Bearer test-key-secret",
            "X-Hermes-Session-Id": "sess-oc-1",
            "x-llm-d-inference-objective": "premium-traffic",
        }

        # Turn 1: streaming SSE through loopback proxy.
        self.stream_mode = True
        async with self.client.post(
            url,
            headers=headers,
            json={"model": "Qwen/Qwen3-32B", "messages": [{"role": "user", "content": "ping"}]},
        ) as resp:
            self.assertEqual(resp.status, 200)
            trace_raw = resp.headers.get("X-Hermes-Turn-Trace")
            self.assertIsNotNone(trace_raw)
            self.assertLessEqual(len(trace_raw.encode("utf-8")), 6144)
            body = await resp.json()

        self.assertEqual(body["choices"][0]["message"]["content"], "Echo from ses_mock_1: ping")
        self.assertEqual(body["usage"]["prompt_tokens"], 50)
        self.assertEqual(body["usage"]["completion_tokens"], 10)

        trace = json.loads(trace_raw)
        self.assertEqual(trace["llm_call_count"], 1)
        self.assertGreater(trace["turn_server_ms"], 0)
        self.assertGreater(trace["inference_ms"], 0)
        call = trace["calls"][0]
        self.assertEqual(call["request_id"], "chatcmpl-stream-1")
        self.assertEqual(call["routed_endpoint"], "10.0.0.7:8000")
        self.assertEqual(call["finish_reason"], "stop")
        self.assertEqual(call["usage"]["cached_tokens"], 32)
        self.assertEqual(self.observed_llmd_headers[0].get("X-Hermes-Session-Id"), "sess-oc-1")
        self.assertEqual(
            self.observed_llmd_headers[0].get("x-llm-d-inference-objective"), "premium-traffic"
        )
        self.assertEqual(
            self.observed_llmd_bodies[0].get("chat_template_kwargs"), {"enable_thinking": False}
        )
        self.assertEqual(
            self.observed_llmd_bodies[0].get("stream_options"), {"include_usage": True}
        )

        # Verify session persistence across turns (no duplicate POST /session).
        persisted = json.loads(pathlib.Path(self.sessions_file).read_text(encoding="utf-8"))
        self.assertEqual(persisted, {"sess-oc-1": "ses_mock_1"})

        # Turn 2: buffered JSON through loopback proxy reuses ses_mock_1.
        self.stream_mode = False
        async with self.client.post(
            url,
            headers=headers,
            json={"model": "Qwen/Qwen3-32B", "messages": [{"role": "user", "content": "pong"}]},
        ) as resp:
            self.assertEqual(resp.status, 200)
            trace2 = json.loads(resp.headers["X-Hermes-Turn-Trace"])
            body2 = await resp.json()

        self.assertEqual(len(self.created_oc_sessions), 1)
        self.assertEqual(body2["choices"][0]["message"]["content"], "Echo from ses_mock_1: pong")
        self.assertEqual(trace2["calls"][0]["routed_endpoint"], "vllm-decode-0")
        self.assertEqual(trace2["calls"][0]["usage"]["cached_tokens"], 16)

    async def test_opencode_info_error_fails_hard_502(self) -> None:
        self.oc_return_error = True
        url = f"http://127.0.0.1:{self.api_port}/v1/chat/completions"
        async with self.client.post(
            url,
            headers={
                "Authorization": "Bearer test-key-secret",
                "X-Hermes-Session-Id": "sess-err-1",
            },
            json={"messages": [{"role": "user", "content": "fail"}]},
        ) as resp:
            self.assertEqual(resp.status, 502)
            data = await resp.json()
            self.assertIn("upstream boom", data["error"]["message"])

    async def test_proxy_clamps_vllm_max_tokens_overflow_and_retries_once(self) -> None:
        proxy_url = f"http://127.0.0.1:{self.proxy_port}/v1/chat/completions"
        self.stream_mode = False
        self.llmd_max_context = 16384
        self.llmd_simulated_input_tokens = 14003

        async with self.client.post(
            proxy_url,
            json={
                "model": "Qwen/Qwen3-32B",
                "max_tokens": 4096,
                "messages": [{"role": "user", "content": "large prompt"}],
            },
        ) as resp:
            self.assertEqual(resp.status, 200)
            body = await resp.json()
            self.assertEqual(body["choices"][0]["message"]["content"], "Buffered OK")

        self.assertEqual(len(self.observed_llmd_bodies), 2)
        self.assertEqual(self.observed_llmd_bodies[0]["max_tokens"], 4096)
        self.assertEqual(self.observed_llmd_bodies[1]["max_tokens"], 2381)

        # When remaining context is below 128 tokens, 400 propagates with no retry.
        self.observed_llmd_bodies.clear()
        self.llmd_simulated_input_tokens = 16320
        async with self.client.post(
            proxy_url,
            json={
                "model": "Qwen/Qwen3-32B",
                "max_tokens": 4096,
                "messages": [{"role": "user", "content": "full prompt"}],
            },
        ) as resp:
            self.assertEqual(resp.status, 400)
        self.assertEqual(len(self.observed_llmd_bodies), 1)


if __name__ == "__main__":
    unittest.main()
