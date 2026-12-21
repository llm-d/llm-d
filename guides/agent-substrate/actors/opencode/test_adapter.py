#!/usr/bin/env python3
"""Unit and integration tests for the OpenCode interactive actor adapter."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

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
        self.assertFalse(adapter.verify_bearer_token("Bearer token-\u00e9", "secret-123"))
        self.assertTrue(adapter.verify_bearer_token("Bearer token-\u00e9", "token-\u00e9"))

    def test_sanitize_turn_headers(self) -> None:
        headers = {
            "X-Session-Id": "sess-oc-1",
            "X-Hermes-Session-Id": "sess-hermes-1",
            "x-llm-d-inference-objective": "premium-traffic",
            "X-Other": "ignored",
        }
        self.assertEqual(
            adapter.sanitize_turn_headers(headers),
            {
                "x-session-id": "sess-oc-1",
                "x-hermes-session-id": "sess-hermes-1",
                "x-llm-d-inference-objective": "premium-traffic",
            },
        )
        bad = {
            "X-Session-Id": "bad\r\nheader",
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
        self.assertEqual(
            adapter.build_upstream_url(
                "http://epp.ns.svc:80/v1", "/v1/files%2Ffoo%23bar"
            ),
            "http://epp.ns.svc:80/v1/files%2Ffoo%23bar",
        )
        for bad_path in ("/v1/../metrics", "/v1/%2e%2e/metrics", "/v1/%2e%2e%2fmetrics"):
            with self.assertRaises(ValueError):
                adapter.build_upstream_url("http://epp.ns.svc:80/v1", bad_path)

    def test_apply_completion_payload_preserves_router_request_id(self) -> None:
        entry_with_header = {"request_id": "router-req-123"}
        adapter._apply_completion_payload(
            entry_with_header, {"id": "chatcmpl-vllm-456", "model": "m"}
        )
        self.assertEqual(entry_with_header["request_id"], "router-req-123")

        entry_without_header: dict = {"request_id": None}
        adapter._apply_completion_payload(
            entry_without_header, {"id": "chatcmpl-vllm-456", "model": "m"}
        )
        self.assertEqual(entry_without_header["request_id"], "chatcmpl-vllm-456")

    def test_entrypoint_unsets_api_server_key_for_opencode_serve(self) -> None:
        entrypoint_path = pathlib.Path(__file__).resolve().parent / "entrypoint.sh"
        content = entrypoint_path.read_text(encoding="utf-8")
        self.assertIn("env -u API_SERVER_KEY opencode serve", content)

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

    def test_sse_event_parser_handles_chunk_splits_and_comments(self) -> None:
        parser = adapter._SSEEventParser()
        raw = (
            b": keepalive\n\n"
            b'data: {"type":"server.connected","properties":{}}\r\n\r\n'
            b'data: {"type":"message.part.delta",\n'
            b'data: "properties":{"delta":"hi"}}\n\n'
            b"data: not-valid-json\n\n"
            b"data: [DONE]\n\n"
        )
        events = []
        for idx in range(0, len(raw), 7):
            events.extend(parser.feed(raw[idx : idx + 7]))
        events.extend(parser.flush())
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["type"], "server.connected")
        self.assertEqual(events[1]["type"], "message.part.delta")
        self.assertEqual(events[1]["properties"]["delta"], "hi")

    def test_sse_event_parser_drops_oversized_frames_cleanly(self) -> None:
        parser = adapter._SSEEventParser(max_buf_bytes=64)
        # Multi-line frame whose combined data lines exceed 64 bytes is dropped,
        # while the next valid frame parses cleanly.
        multi_line_oversized = (
            b'data: {"type":"a","pad":"' + b"x" * 30 + b'"\n'
            b'data: ,"extra":"' + b"y" * 30 + b'"}\n\n'
            b'data: {"type":"ok","id":1}\n\n'
        )
        events = parser.feed(multi_line_oversized)
        self.assertEqual(events, [{"type": "ok", "id": 1}])

        # Single line without newline exceeding 64 bytes enters drop-frame state
        # so its tail containing a fake `data:` prefix is discarded until blank line.
        single_line_oversized = (
            b'data: "' + b"z" * 80 + b'\ndata: {"type":"injected"}\n\n'
            b'data: {"type":"after","id":2}\n\n'
        )
        events2 = []
        for idx in range(0, len(single_line_oversized), 19):
            events2.extend(parser.feed(single_line_oversized[idx : idx + 19]))
        events2.extend(parser.flush())
        self.assertEqual(events2, [{"type": "after", "id": 2}])

    def test_opencode_event_translator_filters_and_deduplicates(self) -> None:
        tr = adapter.OpenCodeEventTranslator(
            session_id="ses_1",
            completion_id="chatcmpl-test",
            created=1700000000,
            model="Qwen/Qwen3-32B",
        )

        # Other session event ignored.
        self.assertEqual(
            tr.handle_event(
                {
                    "type": "message.updated",
                    "properties": {
                        "info": {"id": "msg_other", "sessionID": "ses_other", "role": "assistant"}
                    },
                },
                now_mono=1.0,
            ),
            [],
        )

        # User message echoed text ignored.
        tr.handle_event(
            {
                "type": "message.updated",
                "properties": {"info": {"id": "msg_u1", "sessionID": "ses_1", "role": "user"}},
            },
            now_mono=1.0,
        )
        self.assertEqual(
            tr.handle_event(
                {
                    "type": "message.part.delta",
                    "properties": {
                        "sessionID": "ses_1",
                        "messageID": "msg_u1",
                        "partID": "prt_u1",
                        "field": "text",
                        "delta": "echoed user prompt",
                    },
                },
                now_mono=1.1,
            ),
            [],
        )
        self.assertFalse(tr.streamed_any_text)

        # Assistant message + reasoning part ignored + text part streamed.
        tr.handle_event(
            {
                "type": "message.updated",
                "properties": {"info": {"id": "msg_a1", "sessionID": "ses_1", "role": "assistant"}},
            },
            now_mono=1.2,
        )
        tr.handle_event(
            {
                "type": "message.part.updated",
                "properties": {
                    "part": {
                        "id": "prt_r1",
                        "sessionID": "ses_1",
                        "messageID": "msg_a1",
                        "type": "reasoning",
                    }
                },
            },
            now_mono=1.2,
        )
        self.assertEqual(
            tr.handle_event(
                {
                    "type": "message.part.delta",
                    "properties": {
                        "sessionID": "ses_1",
                        "messageID": "msg_a1",
                        "partID": "prt_r1",
                        "field": "text",
                        "delta": "hidden reasoning",
                    },
                },
                now_mono=1.3,
            ),
            [],
        )

        # Delta for an undeclared partID is ignored until declared as type="text".
        self.assertEqual(
            tr.handle_event(
                {
                    "type": "message.part.delta",
                    "properties": {
                        "sessionID": "ses_1",
                        "messageID": "msg_a1",
                        "partID": "prt_unknown",
                        "field": "text",
                        "delta": "should drop",
                    },
                },
                now_mono=1.35,
            ),
            [],
        )
        self.assertFalse(tr.streamed_any_text)

        tr.handle_event(
            {
                "type": "message.part.updated",
                "properties": {
                    "part": {
                        "id": "prt_text_ok",
                        "sessionID": "ses_1",
                        "messageID": "msg_a1",
                        "type": "text",
                    }
                },
            },
            now_mono=1.4,
        )
        text_frames = tr.handle_event(
            {
                "type": "message.part.delta",
                "properties": {
                    "sessionID": "ses_1",
                    "messageID": "msg_a1",
                    "partID": "prt_text_ok",
                    "field": "text",
                    "delta": "visible",
                },
            },
            now_mono=1.45,
        )
        self.assertEqual(len(text_frames), 1)
        self.assertTrue(tr.streamed_any_text)

        # Tool pending (no label) -> running (upgrades label) -> running (duplicate suppressed) -> completed.
        f1 = tr.handle_event(
            {
                "type": "message.part.updated",
                "properties": {
                    "part": {
                        "id": "prt_t1",
                        "sessionID": "ses_1",
                        "messageID": "msg_a1",
                        "type": "tool",
                        "callID": "call_1",
                        "tool": "bash",
                        "state": {"status": "pending", "input": {}},
                    }
                },
            },
            now_mono=2.0,
        )
        self.assertEqual(len(f1), 1)
        self.assertIn(b"event: agent.tool.progress\n", f1[0])
        ev1 = json.loads(f1[0].decode("utf-8").split("data: ", 1)[1])
        self.assertEqual(ev1, {"tool": "bash", "label": "", "toolCallId": "call_1", "status": "running"})

        long_cmd = "echo " + ("x" * 200)
        f2 = tr.handle_event(
            {
                "type": "message.part.updated",
                "properties": {
                    "part": {
                        "id": "prt_t1",
                        "sessionID": "ses_1",
                        "messageID": "msg_a1",
                        "type": "tool",
                        "callID": "call_1",
                        "tool": "bash",
                        "state": {"status": "running", "input": {"command": long_cmd}},
                    }
                },
            },
            now_mono=2.1,
        )
        self.assertEqual(len(f2), 1)
        ev2 = json.loads(f2[0].decode("utf-8").split("data: ", 1)[1])
        self.assertLessEqual(len(ev2["label"]), 160)
        self.assertTrue(ev2["label"].endswith("..."))

        # Subsequent running stdout update suppressed.
        self.assertEqual(
            tr.handle_event(
                {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "id": "prt_t1",
                            "sessionID": "ses_1",
                            "messageID": "msg_a1",
                            "type": "tool",
                            "callID": "call_1",
                            "tool": "bash",
                            "state": {
                                "status": "running",
                                "input": {"command": long_cmd},
                                "metadata": {"output": "partial"},
                            },
                        }
                    },
                },
                now_mono=2.2,
            ),
            [],
        )

        f3 = tr.handle_event(
            {
                "type": "message.part.updated",
                "properties": {
                    "part": {
                        "id": "prt_t1",
                        "sessionID": "ses_1",
                        "messageID": "msg_a1",
                        "type": "tool",
                        "callID": "call_1",
                        "tool": "bash",
                        "state": {
                            "status": "completed",
                            "title": "Echo check",
                            "time": {"start": 1000, "end": 1125},
                        },
                    }
                },
            },
            now_mono=2.3,
        )
        self.assertEqual(len(f3), 1)
        ev3 = json.loads(f3[0].decode("utf-8").split("data: ", 1)[1])
        self.assertEqual(
            ev3,
            {
                "tool": "bash",
                "label": "Echo check",
                "toolCallId": "call_1",
                "status": "completed",
                "duration_ms": 125.0,
                "is_error": False,
            },
        )
        # Duplicate completed suppressed.
        self.assertEqual(
            tr.handle_event(
                {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "id": "prt_t1",
                            "sessionID": "ses_1",
                            "messageID": "msg_a1",
                            "type": "tool",
                            "callID": "call_1",
                            "tool": "bash",
                            "state": {"status": "completed"},
                        }
                    },
                },
                now_mono=2.4,
            ),
            [],
        )

        # Tool error computes wall-clock duration when state.time is absent.
        tr.handle_event(
            {
                "type": "message.part.updated",
                "properties": {
                    "part": {
                        "id": "prt_t2",
                        "sessionID": "ses_1",
                        "messageID": "msg_a1",
                        "type": "tool",
                        "callID": "call_2",
                        "tool": "read",
                        "state": {"status": "running", "input": {"filePath": "/workspace/a.py"}},
                    }
                },
            },
            now_mono=3.0,
        )
        f_err = tr.handle_event(
            {
                "type": "message.part.updated",
                "properties": {
                    "part": {
                        "id": "prt_t2",
                        "sessionID": "ses_1",
                        "messageID": "msg_a1",
                        "type": "tool",
                        "callID": "call_2",
                        "tool": "read",
                        "state": {"status": "error"},
                    }
                },
            },
            now_mono=3.25,
        )
        self.assertEqual(len(f_err), 1)
        ev_err = json.loads(f_err[0].decode("utf-8").split("data: ", 1)[1])
        self.assertEqual(
            ev_err,
            {
                "tool": "read",
                "label": "/workspace/a.py",
                "toolCallId": "call_2",
                "status": "error",
                "duration_ms": 250.0,
                "is_error": True,
            },
        )

    def test_serialize_turn_trace_supports_64kib_sse_budget(self) -> None:
        calls = [
            {
                "started_at": 1700000000.0 + idx,
                "duration_ms": 10.0,
                "status_code": 200,
                "target_host": "agent-substrate-epp.llm-d-agent-substrate.svc.cluster.local",
                "path": "/v1/chat/completions",
                "model": "Qwen/Qwen3-32B",
                "request_id": f"chatcmpl-{'x' * 120}-{idx}",
                "routed_endpoint": "10.0.0.42:8000",
                "envoy_upstream_ms": 9.5,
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
        encoded = adapter.serialize_turn_trace(
            calls, turn_server_ms=500.0, max_bytes=adapter._MAX_TRACE_SSE_BYTES
        )
        self.assertLessEqual(len(encoded.encode("utf-8")), 65536)
        parsed = json.loads(encoded)
        self.assertFalse(parsed.get("truncated", False))
        self.assertEqual(len(parsed["calls"]), 32)


class AdapterIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.sessions_file = os.path.join(self._tmpdir.name, "opencode-sessions.json")
        self.observed_llmd_headers: list[dict[str, str]] = []
        self.observed_llmd_bodies: list[dict] = []
        self.observed_llmd_raw_paths: list[str] = []
        self.observed_event_headers: list[dict[str, str]] = []
        self.created_oc_sessions: list[dict] = []
        self.aborted_oc_sessions: list[str] = []
        self.oc_event_queues: list[asyncio.Queue[dict | None]] = []
        self.oc_message_events_builder = None
        self.oc_message_async_emitter = None
        self.oc_message_delay_seconds: float = 0.0
        self.oc_message_started: asyncio.Event | None = None
        self.oc_message_release: asyncio.Event | None = None
        self.oc_healthy = True
        self.oc_return_error = False
        self.oc_error_with_partial_text = False
        self.stream_mode = True
        self.llmd_max_context: int | None = None
        self.llmd_simulated_input_tokens: int = 0
        self.llmd_response_headers: dict[str, str] = {}
        self.llmd_redirect_location: str | None = None
        self.llmd_stream_drop_mid_sse = False

        # 1. Mock llm-d OpenAI server.
        llmd_app = web.Application()
        llmd_app.router.add_post("/v1/chat/completions", self._handle_mock_llmd)
        llmd_app.router.add_route("*", "/{path_info:.*}", self._handle_mock_llmd_other)
        self._llmd_runner = web.AppRunner(llmd_app)
        await self._llmd_runner.setup()
        self._llmd_site = web.TCPSite(self._llmd_runner, "127.0.0.1", 0)
        await self._llmd_site.start()
        llmd_port = self._llmd_site._server.sockets[0].getsockname()[1]
        self.llmd_base_url = f"http://127.0.0.1:{llmd_port}/v1"

        # 2. Adapter (proxy + api + ready) wired to mock opencode + mock llm-d.
        oc_app = web.Application()
        oc_app.router.add_get("/global/health", self._handle_oc_health)
        oc_app.router.add_get("/event", self._handle_oc_event)
        oc_app.router.add_post("/session", self._handle_oc_create_session)
        oc_app.router.add_post("/session/{id}/message", self._handle_oc_message)
        oc_app.router.add_post("/session/{id}/abort", self._handle_oc_abort)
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
        if self.oc_message_release is not None:
            self.oc_message_release.set()
        for q in list(self.oc_event_queues):
            await q.put(None)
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

    async def _handle_mock_llmd_other(self, request: web.Request) -> web.Response:
        self.observed_llmd_headers.append(dict(request.headers))
        self.observed_llmd_raw_paths.append(request.raw_path)
        if self.llmd_redirect_location is not None:
            return web.Response(
                status=302,
                headers={"Location": self.llmd_redirect_location},
            )
        return web.json_response({"raw_path": request.raw_path})

    async def _handle_mock_llmd(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        self.observed_llmd_headers.append(dict(request.headers))
        self.observed_llmd_bodies.append(body)
        self.observed_llmd_raw_paths.append(request.raw_path)
        await asyncio.sleep(0.01)

        if self.llmd_redirect_location is not None:
            return web.Response(
                status=302,
                headers={"Location": self.llmd_redirect_location},
            )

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
            headers = {
                "Content-Type": "text/event-stream",
                "x-llm-d-endpoint": "10.0.0.7:8000",
                "x-envoy-upstream-service-time": "12",
                **self.llmd_response_headers,
            }
            resp = web.StreamResponse(status=200, headers=headers)
            await resp.prepare(request)
            c1 = json.dumps(
                {
                    "id": "chatcmpl-stream-1",
                    "object": "chat.completion.chunk",
                    "model": "Qwen/Qwen3-32B",
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hello"}}],
                }
            )
            await resp.write(f"data: {c1}\n\n".encode("utf-8"))
            if self.llmd_stream_drop_mid_sse:
                resp.force_close()
                if request.transport is not None:
                    request.transport.close()
                return resp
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
            headers={"x-selected-pod": "vllm-decode-0", **self.llmd_response_headers},
        )

    async def _handle_oc_health(self, request: web.Request) -> web.Response:
        del request
        if self.oc_healthy:
            return web.json_response({"healthy": True, "version": "1.19.6"})
        return web.json_response({"healthy": False}, status=503)

    async def _handle_oc_event(self, request: web.Request) -> web.StreamResponse:
        self.observed_event_headers.append(dict(request.headers))
        resp = web.StreamResponse(
            status=200,
            headers={"Content-Type": "text/event-stream; charset=utf-8"},
        )
        await resp.prepare(request)
        q: asyncio.Queue[dict | None] = asyncio.Queue()
        self.oc_event_queues.append(q)
        try:
            await resp.write(
                b'data: {"type":"server.connected","properties":{}}\n\n'
            )
            while True:
                evt = await q.get()
                if evt is None:
                    break
                await resp.write(f"data: {json.dumps(evt)}\n\n".encode("utf-8"))
        except (ConnectionResetError, aiohttp.ClientConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            if q in self.oc_event_queues:
                self.oc_event_queues.remove(q)
        return resp

    async def _publish_oc_event(self, evt: dict) -> None:
        for q in list(self.oc_event_queues):
            await q.put(evt)

    async def _handle_oc_create_session(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.created_oc_sessions.append(body)
        return web.json_response({"id": f"ses_mock_{len(self.created_oc_sessions)}"})

    async def _handle_oc_abort(self, request: web.Request) -> web.Response:
        oc_id = request.match_info["id"]
        self.aborted_oc_sessions.append(oc_id)
        return web.json_response(True)

    async def _handle_oc_message(self, request: web.Request) -> web.Response:
        oc_id = request.match_info["id"]
        body = await request.json()
        prompt = body["parts"][0]["text"]
        started_ev = self.oc_message_started
        release_ev = self.oc_message_release
        if started_ev is not None:
            started_ev.set()
        if release_ev is not None:
            await release_ev.wait()

        if self.oc_message_async_emitter is not None:
            await self.oc_message_async_emitter(oc_id, prompt)

        if self.oc_return_error:
            if self.oc_message_events_builder is not None:
                for evt in self.oc_message_events_builder(oc_id, prompt):
                    await self._publish_oc_event(evt)
                    await asyncio.sleep(0)
            parts = (
                [{"type": "text", "text": "partial step "}]
                if self.oc_error_with_partial_text
                else []
            )
            return web.json_response(
                {
                    "info": {
                        "id": "msg_err",
                        "sessionID": oc_id,
                        "error": {"name": "APIError", "message": "upstream boom"},
                    },
                    "parts": parts,
                }
            )

        if self.oc_message_delay_seconds > 0:
            await asyncio.sleep(self.oc_message_delay_seconds)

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

        if self.oc_message_events_builder is not None:
            for evt in self.oc_message_events_builder(oc_id, prompt):
                await self._publish_oc_event(evt)
                await asyncio.sleep(0)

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

        # Non-ASCII Bearer token must return HTTP 401, never HTTP 500.
        async with self.client.post(
            url,
            headers={"Authorization": "Bearer wrong-\u00e9"},
            json={"messages": [{"role": "user", "content": "hi"}]},
        ) as resp:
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
            "X-Session-Id": "sess-oc-1",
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
            trace_raw = resp.headers.get("X-Agent-Turn-Trace")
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
        self.assertEqual(self.observed_llmd_headers[0].get("X-Session-Id"), "sess-oc-1")
        self.assertIsNone(self.observed_llmd_headers[0].get("X-Hermes-Session-Id"))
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
            trace2 = json.loads(resp.headers["X-Agent-Turn-Trace"])
            body2 = await resp.json()

        self.assertEqual(len(self.created_oc_sessions), 1)
        self.assertEqual(body2["choices"][0]["message"]["content"], "Echo from ses_mock_1: pong")
        self.assertEqual(trace2["calls"][0]["routed_endpoint"], "vllm-decode-0")
        self.assertEqual(trace2["calls"][0]["usage"]["cached_tokens"], 16)

    async def test_legacy_hermes_session_header_fallback_propagates_both(self) -> None:
        url = f"http://127.0.0.1:{self.api_port}/v1/chat/completions"
        self.stream_mode = False
        async with self.client.post(
            url,
            headers={
                "Authorization": "Bearer test-key-secret",
                "X-Hermes-Session-Id": "sess-fallback-hermes",
                "x-llm-d-inference-objective": "premium-traffic",
            },
            json={"model": "Qwen/Qwen3-32B", "messages": [{"role": "user", "content": "hi"}]},
        ) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIsNotNone(resp.headers.get("X-Agent-Turn-Trace"))

        self.assertEqual(
            self.observed_llmd_headers[-1].get("X-Session-Id"), "sess-fallback-hermes"
        )
        self.assertEqual(
            self.observed_llmd_headers[-1].get("X-Hermes-Session-Id"),
            "sess-fallback-hermes",
        )
        persisted = json.loads(pathlib.Path(self.sessions_file).read_text(encoding="utf-8"))
        self.assertIn("sess-fallback-hermes", persisted)

    async def test_opencode_info_error_fails_hard_502(self) -> None:
        self.oc_return_error = True
        url = f"http://127.0.0.1:{self.api_port}/v1/chat/completions"
        async with self.client.post(
            url,
            headers={
                "Authorization": "Bearer test-key-secret",
                "X-Session-Id": "sess-err-1",
            },
            json={"messages": [{"role": "user", "content": "fail"}]},
        ) as resp:
            self.assertEqual(resp.status, 502)
            data = await resp.json()
            self.assertIn("upstream boom", data["error"]["message"])

        # Partial assistant text from an earlier step must NOT suppress info.error.
        self.oc_error_with_partial_text = True
        async with self.client.post(
            url,
            headers={
                "Authorization": "Bearer test-key-secret",
                "X-Session-Id": "sess-err-1",
            },
            json={"messages": [{"role": "user", "content": "fail partial"}]},
        ) as resp:
            self.assertEqual(resp.status, 502)
            data_partial = await resp.json()
            self.assertIn("upstream boom", data_partial["error"]["message"])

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

    @staticmethod
    def _parse_sse_stream(raw: bytes) -> tuple[list[tuple[str | None, str]], list[str]]:
        frames: list[tuple[str | None, str]] = []
        comments: list[str] = []
        event_name: str | None = None
        data_lines: list[str] = []
        for raw_line in raw.decode("utf-8").splitlines():
            if raw_line == "":
                if data_lines:
                    frames.append((event_name, "\n".join(data_lines)))
                event_name = None
                data_lines = []
                continue
            if raw_line.startswith(":"):
                comments.append(raw_line[1:].strip())
                continue
            if raw_line.startswith("event:"):
                event_name = raw_line[6:].strip()
            elif raw_line.startswith("data:"):
                val = raw_line[5:]
                if val.startswith(" "):
                    val = val[1:]
                data_lines.append(val)
        if data_lines:
            frames.append((event_name, "\n".join(data_lines)))
        return frames, comments

    async def test_streaming_chat_completions_tokens_tools_and_turn_trace(self) -> None:
        def _build_events(oc_id: str, prompt: str) -> list[dict]:
            return [
                # Event for a different session must be ignored.
                {
                    "type": "message.updated",
                    "properties": {
                        "info": {"id": "msg_other", "sessionID": "ses_other", "role": "assistant"}
                    },
                },
                {
                    "type": "message.part.delta",
                    "properties": {
                        "sessionID": "ses_other",
                        "messageID": "msg_other",
                        "partID": "prt_other",
                        "field": "text",
                        "delta": "LEAKED",
                    },
                },
                # Echoed user message must never be streamed.
                {
                    "type": "message.updated",
                    "properties": {
                        "info": {"id": "msg_user_1", "sessionID": oc_id, "role": "user"}
                    },
                },
                {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "id": "prt_user_1",
                            "sessionID": oc_id,
                            "messageID": "msg_user_1",
                            "type": "text",
                            "text": prompt,
                        }
                    },
                },
                {
                    "type": "message.part.delta",
                    "properties": {
                        "sessionID": oc_id,
                        "messageID": "msg_user_1",
                        "partID": "prt_user_1",
                        "field": "text",
                        "delta": prompt,
                    },
                },
                # Assistant turn starts.
                {
                    "type": "message.updated",
                    "properties": {
                        "info": {"id": "msg_asst_1", "sessionID": oc_id, "role": "assistant"}
                    },
                },
                # Reasoning part must be ignored.
                {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "id": "prt_reason",
                            "sessionID": oc_id,
                            "messageID": "msg_asst_1",
                            "type": "reasoning",
                            "text": "",
                        }
                    },
                },
                {
                    "type": "message.part.delta",
                    "properties": {
                        "sessionID": oc_id,
                        "messageID": "msg_asst_1",
                        "partID": "prt_reason",
                        "field": "text",
                        "delta": "internal chain of thought",
                    },
                },
                # Tool 1: pending (empty label) -> running (command) -> running (stdout) -> completed.
                {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "id": "prt_tool_1",
                            "sessionID": oc_id,
                            "messageID": "msg_asst_1",
                            "type": "tool",
                            "callID": "call_bash_1",
                            "tool": "bash",
                            "state": {"status": "pending", "input": {}},
                        }
                    },
                },
                {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "id": "prt_tool_1",
                            "sessionID": oc_id,
                            "messageID": "msg_asst_1",
                            "type": "tool",
                            "callID": "call_bash_1",
                            "tool": "bash",
                            "state": {"status": "running", "input": {"command": "ls -la"}},
                        }
                    },
                },
                {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "id": "prt_tool_1",
                            "sessionID": oc_id,
                            "messageID": "msg_asst_1",
                            "type": "tool",
                            "callID": "call_bash_1",
                            "tool": "bash",
                            "state": {
                                "status": "running",
                                "input": {"command": "ls -la"},
                                "metadata": {"output": "README.md\n"},
                            },
                        }
                    },
                },
                {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "id": "prt_tool_1",
                            "sessionID": oc_id,
                            "messageID": "msg_asst_1",
                            "type": "tool",
                            "callID": "call_bash_1",
                            "tool": "bash",
                            "state": {
                                "status": "completed",
                                "title": "List files",
                                "time": {"start": 1700000000000, "end": 1700000000145},
                            },
                        }
                    },
                },
                # Tool 2: running -> error (wall-clock fallback).
                {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "id": "prt_tool_2",
                            "sessionID": oc_id,
                            "messageID": "msg_asst_1",
                            "type": "tool",
                            "callID": "call_read_2",
                            "tool": "read",
                            "state": {
                                "status": "running",
                                "input": {"filePath": "/workspace/missing.py"},
                            },
                        }
                    },
                },
                {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "id": "prt_tool_2",
                            "sessionID": oc_id,
                            "messageID": "msg_asst_1",
                            "type": "tool",
                            "callID": "call_read_2",
                            "tool": "read",
                            "state": {"status": "error"},
                        }
                    },
                },
                # Assistant text deltas in order.
                {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "id": "prt_text_1",
                            "sessionID": oc_id,
                            "messageID": "msg_asst_1",
                            "type": "text",
                            "text": "",
                        }
                    },
                },
                {
                    "type": "message.part.delta",
                    "properties": {
                        "sessionID": oc_id,
                        "messageID": "msg_asst_1",
                        "partID": "prt_text_1",
                        "field": "text",
                        "delta": "Hello",
                    },
                },
                {
                    "type": "message.part.delta",
                    "properties": {
                        "sessionID": oc_id,
                        "messageID": "msg_asst_1",
                        "partID": "prt_text_1",
                        "field": "text",
                        "delta": " world!",
                    },
                },
                {
                    "type": "session.idle",
                    "properties": {"sessionID": oc_id},
                },
            ]

        self.oc_message_events_builder = _build_events
        url = f"http://127.0.0.1:{self.api_port}/v1/chat/completions"
        headers = {
            "Authorization": "Bearer test-key-secret",
            "X-Session-Id": "sess-stream-1",
            "x-llm-d-inference-objective": "premium-traffic",
        }

        with mock.patch.dict(os.environ, {"AGENT_TURN_TRACE": "1"}):
            async with self.client.post(
                url,
                headers=headers,
                json={
                    "model": "Qwen/Qwen3-32B",
                    "stream": True,
                    "messages": [{"role": "user", "content": "check workspace"}],
                },
            ) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
                self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
                self.assertEqual(resp.headers.get("X-Accel-Buffering"), "no")
                raw = await resp.read()

        self.assertTrue(self.observed_event_headers)
        self.assertEqual(
            self.observed_event_headers[0].get("x-opencode-directory"), "/workspace"
        )

        frames, _ = self._parse_sse_stream(raw)
        self.assertGreaterEqual(len(frames), 6)

        # First frame is OpenAI assistant role chunk.
        role_evt, role_data = frames[0]
        self.assertIsNone(role_evt)
        role_chunk = json.loads(role_data)
        self.assertEqual(role_chunk["object"], "chat.completion.chunk")
        self.assertEqual(role_chunk["choices"][0]["delta"], {"role": "assistant"})
        self.assertIsNone(role_chunk["choices"][0]["finish_reason"])

        # Last two frames are agent.turn.trace followed immediately by [DONE].
        self.assertEqual(frames[-1], (None, "[DONE]"))
        trace_evt, trace_data = frames[-2]
        self.assertEqual(trace_evt, "agent.turn.trace")
        self.assertLessEqual(len(trace_data.encode("utf-8")), 65536)
        trace = json.loads(trace_data)
        self.assertEqual(trace["llm_call_count"], 1)
        self.assertGreater(trace["turn_server_ms"], 0)
        self.assertGreater(trace["inference_ms"], 0)
        self.assertGreaterEqual(trace["actor_exec_ms"], 0)
        self.assertEqual(trace["calls"][0]["routed_endpoint"], "10.0.0.7:8000")

        # Collect tool progress events and text deltas.
        tool_events = [
            json.loads(data)
            for evt, data in frames
            if evt == "agent.tool.progress"
        ]
        self.assertEqual(len(tool_events), 5)
        self.assertEqual(
            tool_events[0],
            {"tool": "bash", "label": "", "toolCallId": "call_bash_1", "status": "running"},
        )
        self.assertEqual(
            tool_events[1],
            {"tool": "bash", "label": "ls -la", "toolCallId": "call_bash_1", "status": "running"},
        )
        self.assertEqual(
            tool_events[2],
            {
                "tool": "bash",
                "label": "List files",
                "toolCallId": "call_bash_1",
                "status": "completed",
                "duration_ms": 145.0,
                "is_error": False,
            },
        )
        self.assertEqual(
            tool_events[3],
            {
                "tool": "read",
                "label": "/workspace/missing.py",
                "toolCallId": "call_read_2",
                "status": "running",
            },
        )
        self.assertEqual(tool_events[4]["tool"], "read")
        self.assertEqual(tool_events[4]["label"], "/workspace/missing.py")
        self.assertEqual(tool_events[4]["toolCallId"], "call_read_2")
        self.assertEqual(tool_events[4]["status"], "error")
        self.assertTrue(tool_events[4]["is_error"])
        self.assertGreaterEqual(tool_events[4]["duration_ms"], 0.0)

        openai_chunks = [
            json.loads(data)
            for evt, data in frames
            if evt is None and data != "[DONE]"
        ]
        content_deltas = [
            c["choices"][0]["delta"]["content"]
            for c in openai_chunks
            if "content" in c["choices"][0]["delta"]
        ]
        self.assertEqual(content_deltas, ["Hello", " world!"])

        # Finish chunk has finish_reason=stop and aggregated usage.
        finish_chunk = openai_chunks[-1]
        self.assertEqual(finish_chunk["choices"][0]["finish_reason"], "stop")
        self.assertEqual(
            finish_chunk["usage"],
            {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
        )
        # All chunks in the stream share the same completion ID.
        self.assertEqual(len({c["id"] for c in openai_chunks}), 1)

    async def test_streaming_chat_completions_omits_trace_when_disabled(self) -> None:
        self.oc_message_events_builder = lambda oc_id, _p: [
            {
                "type": "message.updated",
                "properties": {
                    "info": {"id": "msg_a1", "sessionID": oc_id, "role": "assistant"}
                },
            },
            {
                "type": "message.part.updated",
                "properties": {
                    "part": {
                        "id": "prt_t1",
                        "sessionID": oc_id,
                        "messageID": "msg_a1",
                        "type": "text",
                        "text": "",
                    }
                },
            },
            {
                "type": "message.part.delta",
                "properties": {
                    "sessionID": oc_id,
                    "messageID": "msg_a1",
                    "partID": "prt_t1",
                    "field": "text",
                    "delta": "No trace",
                },
            },
            {"type": "session.idle", "properties": {"sessionID": oc_id}},
        ]
        url = f"http://127.0.0.1:{self.api_port}/v1/chat/completions"
        with mock.patch.dict(os.environ, {"AGENT_TURN_TRACE": "0"}):
            async with self.client.post(
                url,
                headers={
                    "Authorization": "Bearer test-key-secret",
                    "X-Session-Id": "sess-no-trace",
                },
                json={
                    "model": "Qwen/Qwen3-32B",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            ) as resp:
                self.assertEqual(resp.status, 200)
                raw = await resp.read()

        frames, _ = self._parse_sse_stream(raw)
        self.assertFalse(any(evt == "agent.turn.trace" for evt, _ in frames))
        self.assertEqual(frames[-1], (None, "[DONE]"))
        openai_chunks = [
            json.loads(data)
            for evt, data in frames
            if evt is None and data != "[DONE]"
        ]
        streamed = "".join(
            c["choices"][0]["delta"].get("content", "") for c in openai_chunks
        )
        self.assertEqual(streamed, "No trace")

    async def test_streaming_chat_completions_falls_back_to_final_message_text(self) -> None:
        # Emit zero message.part.delta events; adapter must emit final /message text.
        self.oc_message_events_builder = lambda oc_id, _p: [
            {"type": "session.idle", "properties": {"sessionID": oc_id}},
        ]
        url = f"http://127.0.0.1:{self.api_port}/v1/chat/completions"
        async with self.client.post(
            url,
            headers={
                "Authorization": "Bearer test-key-secret",
                "X-Session-Id": "sess-fallback-1",
            },
            json={
                "model": "Qwen/Qwen3-32B",
                "stream": True,
                "messages": [{"role": "user", "content": "fallback test"}],
            },
        ) as resp:
            self.assertEqual(resp.status, 200)
            raw = await resp.read()

        frames, _ = self._parse_sse_stream(raw)
        openai_chunks = [
            json.loads(data)
            for evt, data in frames
            if evt is None and data != "[DONE]"
        ]
        content = "".join(
            c["choices"][0]["delta"].get("content", "") for c in openai_chunks
        )
        self.assertEqual(content, "Echo from ses_mock_1: fallback test")
        self.assertEqual(openai_chunks[-1]["choices"][0]["finish_reason"], "stop")
        self.assertEqual(frames[-1], (None, "[DONE]"))

    async def test_streaming_chat_completions_emits_keepalive_and_explicit_non_stream(self) -> None:
        # Shorten keepalive interval so a delayed turn emits `: keepalive`.
        orig_cfg = self.actor_adapter.config
        self.actor_adapter.config = adapter.AdapterConfig(
            api_server_key=orig_cfg.api_server_key,
            model_base_url=orig_cfg.model_base_url,
            model_name=orig_cfg.model_name,
            opencode_base_url=orig_cfg.opencode_base_url,
            session_map_path=orig_cfg.session_map_path,
            sse_keepalive_seconds=0.05,
        )
        self.oc_message_delay_seconds = 0.14
        url = f"http://127.0.0.1:{self.api_port}/v1/chat/completions"
        async with self.client.post(
            url,
            headers={
                "Authorization": "Bearer test-key-secret",
                "X-Session-Id": "sess-keepalive-1",
            },
            json={
                "model": "Qwen/Qwen3-32B",
                "stream": True,
                "messages": [{"role": "user", "content": "slow turn"}],
            },
        ) as resp:
            self.assertEqual(resp.status, 200)
            raw = await resp.read()

        _, comments = self._parse_sse_stream(raw)
        self.assertIn("keepalive", comments)

        # Explicit stream: false stays plain JSON + X-Agent-Turn-Trace header.
        self.oc_message_delay_seconds = 0.0
        async with self.client.post(
            url,
            headers={
                "Authorization": "Bearer test-key-secret",
                "X-Session-Id": "sess-keepalive-1",
            },
            json={
                "model": "Qwen/Qwen3-32B",
                "stream": False,
                "messages": [{"role": "user", "content": "plain json"}],
            },
        ) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("application/json", resp.headers.get("Content-Type", ""))
            self.assertIsNotNone(resp.headers.get("X-Agent-Turn-Trace"))
            body = await resp.json()
        self.assertEqual(body["object"], "chat.completion")
        self.assertEqual(
            body["choices"][0]["message"]["content"],
            "Echo from ses_mock_1: plain json",
        )

        # String "false" for stream must NOT be treated as streaming.
        async with self.client.post(
            url,
            headers={
                "Authorization": "Bearer test-key-secret",
                "X-Session-Id": "sess-keepalive-1",
            },
            json={
                "model": "Qwen/Qwen3-32B",
                "stream": "false",
                "messages": [{"role": "user", "content": "string false"}],
            },
        ) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("application/json", resp.headers.get("Content-Type", ""))
            body_str_false = await resp.json()
        self.assertEqual(body_str_false["object"], "chat.completion")

    async def test_streaming_keepalive_not_starved_by_suppressed_tool_updates(self) -> None:
        orig_cfg = self.actor_adapter.config
        self.actor_adapter.config = adapter.AdapterConfig(
            api_server_key=orig_cfg.api_server_key,
            model_base_url=orig_cfg.model_base_url,
            model_name=orig_cfg.model_name,
            opencode_base_url=orig_cfg.opencode_base_url,
            session_map_path=orig_cfg.session_map_path,
            sse_keepalive_seconds=0.05,
        )

        async def _emit_suppressed_tool_updates(oc_id: str, _prompt: str) -> None:
            await self._publish_oc_event(
                {
                    "type": "message.updated",
                    "properties": {
                        "info": {"id": "msg_ka", "sessionID": oc_id, "role": "assistant"}
                    },
                }
            )
            # Initial running event with label is emitted.
            await self._publish_oc_event(
                {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "id": "prt_tool_ka",
                            "sessionID": oc_id,
                            "messageID": "msg_ka",
                            "type": "tool",
                            "callID": "call_ka_1",
                            "tool": "bash",
                            "state": {"status": "running", "input": {"command": "go test ./..."}},
                        }
                    },
                }
            )
            # Send suppressed running updates every 15ms (faster than 50ms keepalive) for 180ms.
            for idx in range(12):
                await asyncio.sleep(0.015)
                await self._publish_oc_event(
                    {
                        "type": "message.part.updated",
                        "properties": {
                            "part": {
                                "id": "prt_tool_ka",
                                "sessionID": oc_id,
                                "messageID": "msg_ka",
                                "type": "tool",
                                "callID": "call_ka_1",
                                "tool": "bash",
                                "state": {
                                    "status": "running",
                                    "input": {"command": "go test ./..."},
                                    "metadata": {"output": f"line {idx}\n"},
                                },
                            }
                        },
                    }
                )
            await self._publish_oc_event(
                {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "id": "prt_tool_ka",
                            "sessionID": oc_id,
                            "messageID": "msg_ka",
                            "type": "tool",
                            "callID": "call_ka_1",
                            "tool": "bash",
                            "state": {"status": "completed", "title": "go test"},
                        }
                    },
                }
            )
            await self._publish_oc_event({"type": "session.idle", "properties": {"sessionID": oc_id}})

        self.oc_message_async_emitter = _emit_suppressed_tool_updates
        url = f"http://127.0.0.1:{self.api_port}/v1/chat/completions"
        async with self.client.post(
            url,
            headers={
                "Authorization": "Bearer test-key-secret",
                "X-Session-Id": "sess-keepalive-starve",
            },
            json={
                "model": "Qwen/Qwen3-32B",
                "stream": True,
                "messages": [{"role": "user", "content": "long tool"}],
            },
        ) as resp:
            self.assertEqual(resp.status, 200)
            raw = await resp.read()

        frames, comments = self._parse_sse_stream(raw)
        self.assertIn("keepalive", comments)
        tool_events = [
            json.loads(data)
            for evt, data in frames
            if evt == "agent.tool.progress"
        ]
        # Only initial running + final completed emitted (12 intermediate updates suppressed).
        self.assertEqual(len(tool_events), 2)
        self.assertEqual(tool_events[0]["status"], "running")
        self.assertEqual(tool_events[1]["status"], "completed")
        self.assertEqual(frames[-1], (None, "[DONE]"))

    async def test_streaming_upstream_error_and_client_disconnect_release_lock(self) -> None:
        orig_cfg = self.actor_adapter.config
        self.actor_adapter.config = adapter.AdapterConfig(
            api_server_key=orig_cfg.api_server_key,
            model_base_url=orig_cfg.model_base_url,
            model_name=orig_cfg.model_name,
            opencode_base_url=orig_cfg.opencode_base_url,
            session_map_path=orig_cfg.session_map_path,
            sse_keepalive_seconds=0.05,
        )
        url = f"http://127.0.0.1:{self.api_port}/v1/chat/completions"
        headers = {
            "Authorization": "Bearer test-key-secret",
            "X-Session-Id": "sess-err-stream",
        }

        # 1. Upstream OpenCode info.error emits SSE error frame + [DONE] even when
        #    both earlier SSE text and final /message parts contain partial text,
        #    and releases lock.
        self.oc_return_error = True
        self.oc_error_with_partial_text = True
        self.oc_message_events_builder = lambda oc_id, _p: [
            {
                "type": "message.updated",
                "properties": {
                    "info": {"id": "msg_step1", "sessionID": oc_id, "role": "assistant"}
                },
            },
            {
                "type": "message.part.updated",
                "properties": {
                    "part": {
                        "id": "prt_step1",
                        "sessionID": oc_id,
                        "messageID": "msg_step1",
                        "type": "text",
                        "text": "",
                    }
                },
            },
            {
                "type": "message.part.delta",
                "properties": {
                    "sessionID": oc_id,
                    "messageID": "msg_step1",
                    "partID": "prt_step1",
                    "field": "text",
                    "delta": "partial step ",
                },
            },
            {"type": "session.idle", "properties": {"sessionID": oc_id}},
        ]
        async with self.client.post(
            url,
            headers=headers,
            json={"stream": True, "messages": [{"role": "user", "content": "boom"}]},
        ) as resp:
            self.assertEqual(resp.status, 200)
            raw = await resp.read()

        frames, _ = self._parse_sse_stream(raw)
        err_frames = [json.loads(d) for evt, d in frames if evt == "error"]
        self.assertEqual(len(err_frames), 1)
        self.assertIn("upstream boom", err_frames[0]["error"]["message"])
        self.assertFalse(
            any(
                evt is None
                and d != "[DONE]"
                and json.loads(d)["choices"][0].get("finish_reason") == "stop"
                for evt, d in frames
            )
        )
        self.assertEqual(frames[-1], (None, "[DONE]"))
        self.assertFalse(self.actor_adapter._turn_lock.locked())

        # 2. Mid-turn client disconnect while /message is gated on an Event must trigger
        #    keepalive-detected abort (including POST /session/{id}/abort) and release
        #    _turn_lock BEFORE the gate is opened.
        self.oc_return_error = False
        self.oc_error_with_partial_text = False
        self.oc_message_events_builder = None
        started_ev = asyncio.Event()
        gate_ev = asyncio.Event()
        self.oc_message_started = started_ev
        self.oc_message_release = gate_ev
        try:
            resp_disc = await self.client.post(
                url,
                headers=headers,
                json={"stream": True, "messages": [{"role": "user", "content": "abort me"}]},
            )
            self.assertEqual(resp_disc.status, 200)
            await asyncio.wait_for(started_ev.wait(), timeout=2.0)
            first_chunk = await resp_disc.content.readline()
            self.assertTrue(first_chunk.startswith(b"data:"))
            self.assertTrue(self.actor_adapter._turn_lock.locked())
            resp_disc.close()

            # Wait for keepalive write failure to abort the turn and release _turn_lock
            # while gate_ev is still unset.
            for _ in range(40):
                if not self.actor_adapter._turn_lock.locked():
                    break
                await asyncio.sleep(0.05)
            self.assertFalse(self.actor_adapter._turn_lock.locked())
            self.assertIn("ses_mock_1", self.aborted_oc_sessions)

            # 3. Subsequent turn acquires lock cleanly and succeeds even while gate_ev
            #    from the aborted turn remains unset.
            self.oc_message_started = None
            self.oc_message_release = None
            async with self.client.post(
                url,
                headers=headers,
                json={"stream": False, "messages": [{"role": "user", "content": "after disconnect"}]},
            ) as resp_ok:
                self.assertEqual(resp_ok.status, 200)
                body = await resp_ok.json()
            self.assertIn("after disconnect", body["choices"][0]["message"]["content"])
        finally:
            gate_ev.set()
            self.oc_message_started = None
            self.oc_message_release = None

    async def test_non_streaming_timeout_aborts_opencode_session(self) -> None:
        orig_cfg = self.actor_adapter.config
        self.actor_adapter.config = adapter.AdapterConfig(
            api_server_key=orig_cfg.api_server_key,
            model_base_url=orig_cfg.model_base_url,
            model_name=orig_cfg.model_name,
            opencode_base_url=orig_cfg.opencode_base_url,
            session_map_path=orig_cfg.session_map_path,
            turn_timeout_seconds=0.05,
        )
        gate_ev = asyncio.Event()
        self.oc_message_release = gate_ev
        url = f"http://127.0.0.1:{self.api_port}/v1/chat/completions"
        try:
            async with self.client.post(
                url,
                headers={
                    "Authorization": "Bearer test-key-secret",
                    "X-Session-Id": "sess-timeout-abort",
                },
                json={"stream": False, "messages": [{"role": "user", "content": "hang"}]},
            ) as resp:
                self.assertEqual(resp.status, 504)
            self.assertEqual(self.aborted_oc_sessions, ["ses_mock_1"])
            self.assertFalse(self.actor_adapter._turn_lock.locked())
        finally:
            gate_ev.set()
            self.oc_message_release = None

    async def test_proxy_security_and_mid_stream_error_handling(self) -> None:
        # 1. Router x-request-id response header takes precedence over body id in trace.
        self.llmd_response_headers = {"x-request-id": "router-req-xyz"}
        self.stream_mode = True
        async with self.client.post(
            f"http://127.0.0.1:{self.api_port}/v1/chat/completions",
            headers={
                "Authorization": "Bearer test-key-secret",
                "X-Session-Id": "sess-reqid",
                "x-llm-d-inference-objective": "premium-traffic",
            },
            json={"stream": False, "messages": [{"role": "user", "content": "reqid"}]},
        ) as resp:
            self.assertEqual(resp.status, 200)
            trace = json.loads(resp.headers["X-Agent-Turn-Trace"])
        self.assertEqual(trace["calls"][0]["request_id"], "router-req-xyz")
        self.llmd_response_headers = {}

        # 2. Traversal segments (`..` and `%2e%2e`) are rejected with HTTP 400
        #    (send raw HTTP requests because aiohttp/yarl normalizes `..` client-side).
        for bad_path in ("/v1/../metrics", "/v1/%2e%2e/metrics", "/v1/%2e%2e%2fmetrics"):
            reader, writer = await asyncio.open_connection("127.0.0.1", self.proxy_port)
            try:
                writer.write(
                    f"GET {bad_path} HTTP/1.1\r\nHost: 127.0.0.1:{self.proxy_port}\r\nConnection: close\r\n\r\n".encode(
                        "ascii"
                    )
                )
                await writer.drain()
                status_line = await reader.readline()
                self.assertIn(b" 400 ", status_line, msg=f"path={bad_path} line={status_line!r}")
            finally:
                writer.close()
                await writer.wait_closed()

        # 3. Percent-encoded %2F and %23 stay un-decoded in upstream request path.
        self.observed_llmd_raw_paths.clear()
        async with self.client.get(
            f"http://127.0.0.1:{self.proxy_port}/v1/files%2Ffoo%23bar"
        ) as resp:
            self.assertEqual(resp.status, 200)
        self.assertEqual(self.observed_llmd_raw_paths[-1], "/v1/files%2Ffoo%23bar")

        # 4. Redirects (302) are returned directly and never followed (allow_redirects=False).
        self.llmd_redirect_location = "https://evil.example.com/steal"
        async with self.client.get(
            f"http://127.0.0.1:{self.proxy_port}/v1/models",
            allow_redirects=False,
        ) as resp:
            self.assertEqual(resp.status, 302)
            self.assertEqual(resp.headers.get("Location"), "https://evil.example.com/steal")
        self.llmd_redirect_location = None

        # 5. Mid-SSE upstream drop after prepare() closes transport without injecting
        #    raw HTTP 502 JSON into the active SSE stream.
        self.stream_mode = True
        self.llmd_stream_drop_mid_sse = True
        proxy_url = f"http://127.0.0.1:{self.proxy_port}/v1/chat/completions"
        with self.assertRaises((aiohttp.ClientPayloadError, aiohttp.ClientError)):
            async with self.client.post(
                proxy_url,
                json={
                    "model": "Qwen/Qwen3-32B",
                    "stream": True,
                    "messages": [{"role": "user", "content": "drop mid sse"}],
                },
            ) as resp:
                self.assertEqual(resp.status, 200)
                await resp.read()
        self.llmd_stream_drop_mid_sse = False


if __name__ == "__main__":
    unittest.main()
