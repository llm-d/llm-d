#!/usr/bin/env python3
"""Behavioral tests for Session Gateway + Zero-Wake Web UI."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import ssl
import subprocess
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

_GATEWAY_DIR = str(pathlib.Path(__file__).resolve().parent)
if _GATEWAY_DIR not in sys.path:
    sys.path.insert(0, _GATEWAY_DIR)

import server as gw


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FakeSubstrateController(gw.SubstrateController):
    """In-memory SubstrateController recording every control-plane action."""

    def __init__(self) -> None:
        self.actors: dict[str, gw.ActorInfo] = {}
        self.egress_policies: dict[str, str] = {}
        self.calls: list[tuple[str, Any]] = []
        self.created_templates: dict[str, str | None] = {}
        self.templates: list[gw.ActorTemplateInfo] = []
        self.fail_list_templates = False
        self.list_templates_calls = 0
        self.fail_egress_policy = False
        self.suspend_gate: asyncio.Event | None = None
        self.suspend_entered: asyncio.Event | None = None
        self.delete_gate: asyncio.Event | None = None
        self.delete_entered: asyncio.Event | None = None

    async def create_actor(
        self, actor_name: str, *, actor_template: str | None = None
    ) -> None:
        self.calls.append(("create_actor", actor_name))
        self.created_templates[actor_name] = actor_template
        self.actors[actor_name] = gw.ActorInfo(
            name=actor_name, state=gw.ACTOR_STATE_SUSPENDED, version=1
        )

    async def apply_egress_policy(self, actor_name: str, policy_path: str) -> None:
        self.calls.append(("apply_egress_policy", (actor_name, policy_path)))
        if self.fail_egress_policy:
            raise gw.SubstrateCommandError("simulated egress policy error")
        self.egress_policies[actor_name] = policy_path

    async def suspend_actor(self, actor_name: str) -> None:
        self.calls.append(("suspend_actor", actor_name))
        if self.suspend_gate is not None:
            if self.suspend_entered is not None:
                self.suspend_entered.set()
            await self.suspend_gate.wait()
        prev = self.actors.get(actor_name)
        ver = (prev.version + 1) if prev else 1
        self.actors[actor_name] = gw.ActorInfo(
            name=actor_name, state=gw.ACTOR_STATE_SUSPENDED, worker_pod="", version=ver
        )

    async def delete_actor(self, actor_name: str) -> None:
        self.calls.append(("delete_actor", actor_name))
        if self.delete_gate is not None:
            if self.delete_entered is not None:
                self.delete_entered.set()
            await self.delete_gate.wait()
        self.actors.pop(actor_name, None)

    async def delete_egress_policy(self, actor_name: str) -> None:
        self.calls.append(("delete_egress_policy", actor_name))
        self.egress_policies.pop(actor_name, None)

    async def list_actors(self) -> dict[str, gw.ActorInfo]:
        self.calls.append(("list_actors", None))
        return dict(self.actors)

    async def list_actor_templates(self) -> list[gw.ActorTemplateInfo]:
        self.list_templates_calls += 1
        if self.fail_list_templates:
            raise gw.SubstrateCommandError("simulated template discovery error")
        return list(self.templates)

    def mark_running(self, actor_name: str, worker_pod: str = "ate-system/worker-0") -> None:
        prev = self.actors.get(actor_name)
        ver = (prev.version + 1) if prev else 1
        self.actors[actor_name] = gw.ActorInfo(
            name=actor_name,
            state=gw.ACTOR_STATE_RUNNING,
            worker_pod=worker_pod,
            version=ver,
        )


class MockRouterServer:
    """Local HTTP stub for atenet-router bound strictly to 127.0.0.1."""

    def __init__(self, controller: FakeSubstrateController) -> None:
        self.controller = controller
        self.requests: list[dict[str, Any]] = []
        self.gate: asyncio.Event | None = None
        self.entered_gate: asyncio.Event | None = None
        self.gate_match_substring: str | None = None
        self.auto_mark_running: bool = True
        self.next_status: int = 200
        self.scripted_responses: list[tuple[int, str]] = []
        self.fail_match_substring: str | None = None
        self.reply_text: str = "Benchmark complete: 142 ns/op, 2 allocs/op."
        self.next_response_headers: dict[str, str] = {}
        self.response_delay_seconds: float = 0.0
        self.sse_chunks: list[bytes] | None = None
        self.sse_chunk_delay_seconds: float = 0.0
        self.sse_mid_gate: asyncio.Event | None = None
        self.sse_mid_entered: asyncio.Event | None = None
        self._server: TestServer | None = None

    async def _handle_chat(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        captured = {
            "headers": {k.lower(): v for k, v in request.headers.items()},
            "body": body,
        }
        self.requests.append(captured)

        prompt_text = ""
        msgs = body.get("messages")
        if isinstance(msgs, list) and msgs and isinstance(msgs[0], dict):
            prompt_text = str(msgs[0].get("content", ""))

        target = request.headers.get("ate-target-actor", "")
        if self.auto_mark_running and "/" in target:
            _, actor_name = target.split("/", 1)
            self.controller.mark_running(actor_name)

        if self.fail_match_substring and self.fail_match_substring in prompt_text:
            return web.Response(status=500, text="simulated upstream 500")

        should_gate = self.gate is not None and (
            self.gate_match_substring is None
            or self.gate_match_substring in prompt_text
        )
        if should_gate and self.gate is not None:
            if self.entered_gate is not None:
                self.entered_gate.set()
            await self.gate.wait()

        if self.scripted_responses:
            status_code, body_text = self.scripted_responses.pop(0)
            if status_code != 200:
                return web.Response(status=status_code, text=body_text)

        if self.next_status != 200:
            return web.Response(status=self.next_status, text="upstream router error")

        if self.response_delay_seconds > 0:
            await asyncio.sleep(self.response_delay_seconds)

        if self.sse_chunks is not None:
            resp = web.StreamResponse(
                status=200,
                headers={"Content-Type": "text/event-stream; charset=utf-8"},
            )
            await resp.prepare(request)
            for idx, chunk in enumerate(self.sse_chunks):
                if idx == 1 and self.sse_mid_gate is not None:
                    if self.sse_mid_entered is not None:
                        self.sse_mid_entered.set()
                    await self.sse_mid_gate.wait()
                await resp.write(chunk)
                if self.sse_chunk_delay_seconds > 0:
                    await asyncio.sleep(self.sse_chunk_delay_seconds)
            await resp.write_eof()
            return resp

        headers = dict(self.next_response_headers) if self.next_response_headers else None
        return web.json_response(
            {
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": self.reply_text},
                        "finish_reason": "stop",
                    }
                ],
            },
            headers=headers,
        )

    async def start(self) -> str:
        app = web.Application()
        app.router.add_post("/v1/chat/completions", self._handle_chat)
        self._server = TestServer(app, host="127.0.0.1")
        await self._server.start_server()
        return f"http://127.0.0.1:{self._server.port}"

    async def close(self) -> None:
        if self._server is not None:
            await self._server.close()


class ParserUnitTests(unittest.TestCase):
    """Pure unit tests for Prometheus vLLM and kubectl-ate JSON parsers."""

    def test_vllm_prometheus_metrics_parser_multi_replica(self) -> None:
        pod_a = """
# HELP vllm:prefix_cache_hits_total Prefix cache hits
# TYPE vllm:prefix_cache_hits_total counter
vllm:prefix_cache_hits_total{engine="0",model_name="Qwen/Qwen3-32B"} 3000.0
vllm:prefix_cache_queries_total{engine="0",model_name="Qwen/Qwen3-32B"} 4000.0
vllm:kv_offload_total_bytes_total{engine="0",transfer_type="CPU_to_GPU"} 1.073741824e+09 1700000001000
vllm:kv_offload_total_bytes_total{engine="0",transfer_type="GPU_to_CPU"} 2.147483648e+09
"""
        pod_b = """
vllm:prefix_cache_hits_total 1000
vllm:prefix_cache_queries_total 4000
vllm:kv_offload_total_bytes_total{transfer_type="CPU_to_GPU"} 536870912
vllm:kv_offload_read_bytes_total 1000
"""
        snap = gw.aggregate_vllm_metrics([("pod-a", pod_a), ("pod-b", pod_b)])
        self.assertEqual(snap.pods_scraped, 2)
        self.assertEqual(snap.pod_names, ["pod-a", "pod-b"])
        self.assertAlmostEqual(snap.prefix_cache_hits_total, 4000.0)
        self.assertAlmostEqual(snap.prefix_cache_queries_total, 8000.0)
        self.assertAlmostEqual(snap.prefix_cache_hit_rate or 0.0, 0.5)
        self.assertEqual(snap.to_dict()["prefix_cache_hit_pct"], 50.0)
        self.assertAlmostEqual(
            snap.kv_offload_cpu_to_gpu_bytes, 1073741824.0 + 536870912.0 + 1000.0
        )
        self.assertAlmostEqual(snap.kv_offload_gpu_to_cpu_bytes, 2147483648.0)
        self.assertAlmostEqual(
            snap.kv_offload_total_bytes,
            1073741824.0 + 2147483648.0 + 536870912.0 + 1000.0,
        )

    def test_vllm_metrics_unlabeled_direction_tokens(self) -> None:
        # "load" in "vllm:kv_offload_*" must not shadow gpu_to_cpu/write/store counters.
        raw = """
vllm:kv_offload_gpu_to_cpu_bytes_total 100
vllm:kv_offload_write_bytes_total 200
vllm:kv_offload_store_bytes_total 300
vllm:kv_offload_cpu_to_gpu_bytes_total 40
vllm:kv_offload_read_bytes_total 50
vllm:kv_offload_load_bytes_total 60
"""
        snap = gw.parse_vllm_prometheus_metrics(raw)
        self.assertAlmostEqual(snap.kv_offload_gpu_to_cpu_bytes, 600.0)
        self.assertAlmostEqual(snap.kv_offload_cpu_to_gpu_bytes, 150.0)
        self.assertAlmostEqual(snap.kv_offload_total_bytes, 750.0)

    def test_vllm_metrics_zero_queries_has_none_hit_rate(self) -> None:
        snap = gw.parse_vllm_prometheus_metrics(
            "vllm:prefix_cache_hits_total 0\nvllm:prefix_cache_queries_total 0\n"
        )
        self.assertIsNone(snap.prefix_cache_hit_rate)
        self.assertIsNone(snap.to_dict()["prefix_cache_hit_pct"])
        self.assertIsNone(snap.num_requests_running)
        self.assertIsNone(snap.num_requests_waiting)
        self.assertIsNone(snap.avg_e2e_ms)
        self.assertIsNone(snap.avg_ttft_ms)

    def test_vllm_metrics_expanded_queue_and_latency_histograms(self) -> None:
        pod_a = """
vllm:num_requests_running{model_name="Qwen/Qwen3-32B"} 3
vllm:num_requests_waiting{model_name="Qwen/Qwen3-32B"} 1
vllm:e2e_request_latency_seconds_sum{model_name="Qwen/Qwen3-32B"} 12.5
vllm:e2e_request_latency_seconds_count{model_name="Qwen/Qwen3-32B"} 5
vllm:time_to_first_token_seconds_sum{model_name="Qwen/Qwen3-32B"} 0.8
vllm:time_to_first_token_seconds_count{model_name="Qwen/Qwen3-32B"} 4
"""
        pod_b = """
vllm:num_requests_running{model_name="Qwen/Qwen3-32B"} 2
vllm:num_requests_waiting{model_name="Qwen/Qwen3-32B"} 4
vllm:e2e_request_latency_seconds_sum{model_name="Qwen/Qwen3-32B"} 7.5
vllm:e2e_request_latency_seconds_count{model_name="Qwen/Qwen3-32B"} 5
vllm:time_to_first_token_seconds_sum{model_name="Qwen/Qwen3-32B"} 1.2
vllm:time_to_first_token_seconds_count{model_name="Qwen/Qwen3-32B"} 6
"""
        snap = gw.aggregate_vllm_metrics([("pod-a", pod_a), ("pod-b", pod_b)])
        self.assertEqual(snap.num_requests_running, 5.0)
        self.assertEqual(snap.num_requests_waiting, 5.0)
        self.assertAlmostEqual(snap.avg_e2e_ms or 0.0, 2000.0)
        self.assertAlmostEqual(snap.avg_ttft_ms or 0.0, 200.0)
        d = snap.to_dict()
        self.assertEqual(d["num_requests_running"], 5.0)
        self.assertEqual(d["num_requests_waiting"], 5.0)
        self.assertAlmostEqual(d["avg_e2e_ms"], 2000.0)
        self.assertAlmostEqual(d["avg_ttft_ms"], 200.0)

        zero_cnt = gw.parse_vllm_prometheus_metrics(
            "vllm:e2e_request_latency_seconds_sum 0\n"
            "vllm:e2e_request_latency_seconds_count 0\n"
            "vllm:time_to_first_token_seconds_sum 0\n"
            "vllm:time_to_first_token_seconds_count 0\n"
        )
        self.assertIsNone(zero_cnt.avg_e2e_ms)
        self.assertIsNone(zero_cnt.avg_ttft_ms)

    def test_parse_kubectl_ate_actors_json_worker_and_node_variants(self) -> None:
        raw = json.dumps(
            {
                "actors": [
                    {
                        "metadata": {"name": "agent-aaaa1111", "version": "2"},
                        "status": {
                            "state": "ACTOR_STATE_RUNNING",
                            "worker": "worker-pod-a",
                            "assignedNode": "gke-node-pool-1",
                        },
                    },
                    {
                        "metadata": {"name": "agent-bbbb2222", "version": "4"},
                        "status": {
                            "state": "ACTOR_STATE_RUNNING",
                            "workerPod": "worker-pod-b",
                            "nodeName": "gke-node-pool-2",
                        },
                    },
                ]
            }
        )
        parsed = gw.parse_kubectl_ate_actors_json(raw)
        self.assertEqual(parsed["agent-aaaa1111"].worker, "worker-pod-a")
        self.assertEqual(parsed["agent-aaaa1111"].worker_pod, "worker-pod-a")
        self.assertEqual(parsed["agent-aaaa1111"].node, "gke-node-pool-1")
        self.assertEqual(parsed["agent-bbbb2222"].worker, "worker-pod-b")
        self.assertEqual(parsed["agent-bbbb2222"].node, "gke-node-pool-2")

    def test_parse_kubectl_ate_actors_json_protojson(self) -> None:
        raw = json.dumps(
            {
                "actors": [
                    {
                        "metadata": {
                            "atespace": "agent-hermes-interactive",
                            "name": "agent-deadbeef",
                            "version": "3",
                        },
                        "status": {
                            "state": "ACTOR_STATE_RUNNING",
                            "workerAssignment": {
                                "workerNamespace": "ate-system",
                                "workerPod": "hermes-worker-7",
                            },
                        },
                    },
                    {
                        "metadata": {
                            "atespace": "agent-hermes-interactive",
                            "name": "agent-00112233",
                            "version": "1",
                        },
                        "status": {"state": "ACTOR_STATE_SUSPENDED"},
                    },
                ]
            }
        )
        parsed = gw.parse_kubectl_ate_actors_json(raw)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed["agent-deadbeef"].state, "ACTOR_STATE_RUNNING")
        self.assertEqual(parsed["agent-deadbeef"].worker_pod, "ate-system/hermes-worker-7")
        self.assertEqual(parsed["agent-deadbeef"].version, 3)
        self.assertEqual(parsed["agent-00112233"].state, "ACTOR_STATE_SUSPENDED")
        self.assertEqual(parsed["agent-00112233"].worker_pod, "")
        self.assertEqual(gw.parse_kubectl_ate_actors_json("{}"), {})

    def test_parse_actor_templates_json_extracts_fields_and_never_leaks_secrets(self) -> None:
        raw = json.dumps(
            {
                "actorTemplates": [
                    {
                        "metadata": {"name": "hermes-dev-e2e"},
                        "containers": [
                            {
                                "name": "hermes",
                                "image": "us-central1-docker.pkg.dev/my-proj/repo/hermes-dev@sha256:0123456789abcdef",
                                "env": [
                                    {"name": "API_SERVER_KEY", "value": "top-secret-key-xyz"},
                                    {"name": "MODEL_NAME", "value": "Qwen/Qwen3-32B"},
                                    {"name": "OTHER_SECRET", "value": "do-not-expose"},
                                ],
                            }
                        ],
                        "status": {
                            "goldenSnapshotStatus": {
                                "goldenTag": {"name": "golden-1"},
                                "error": "",
                            }
                        },
                    },
                    {
                        "metadata": {"name": "opencode-e2e"},
                        "containers": [
                            {
                                "name": "opencode",
                                "image": "opencode-actor:v1.19.6",
                                "env": [
                                    {"name": "API_SERVER_KEY", "value": "another-secret"},
                                    {"name": "MODEL_NAME", "value": "Qwen/Qwen3-32B"},
                                ],
                            }
                        ],
                        "status": {
                            "goldenSnapshotStatus": {
                                "goldenTag": {"name": "golden-2"},
                            }
                        },
                    },
                    {
                        "metadata": {"name": "building-tpl"},
                        "containers": [
                            {"name": "app", "image": "localhost:5000/custom-agent:latest"}
                        ],
                        "status": {"goldenSnapshotStatus": {}},
                    },
                    {
                        "metadata": {"name": "failed-tpl"},
                        "containers": [{"name": "app", "image": "broken-agent"}],
                        "status": {
                            "goldenSnapshotStatus": {
                                "goldenTag": {"name": "golden-bad"},
                                "error": "snapshot capture failed: wakeupProbe 503",
                            }
                        },
                    },
                    {
                        "metadata": {"name": "INVALID_NAME!"},
                        "status": {
                            "goldenSnapshotStatus": {"goldenTag": {"name": "g"}}
                        },
                    },
                ]
            }
        )
        parsed = gw.parse_actor_templates_json(raw)
        self.assertEqual(
            [t.name for t in parsed],
            ["hermes-dev-e2e", "opencode-e2e", "building-tpl", "failed-tpl"],
        )
        by_name = {t.name: t for t in parsed}
        self.assertTrue(by_name["hermes-dev-e2e"].ready)
        self.assertEqual(by_name["hermes-dev-e2e"].error, "")
        self.assertEqual(by_name["hermes-dev-e2e"].image_name, "hermes-dev")
        self.assertEqual(by_name["hermes-dev-e2e"].model_name, "Qwen/Qwen3-32B")

        self.assertTrue(by_name["opencode-e2e"].ready)
        self.assertEqual(by_name["opencode-e2e"].image_name, "opencode-actor")
        self.assertEqual(by_name["opencode-e2e"].model_name, "Qwen/Qwen3-32B")

        self.assertFalse(by_name["building-tpl"].ready)
        self.assertEqual(by_name["building-tpl"].error, "")
        self.assertEqual(by_name["building-tpl"].image_name, "custom-agent")

        self.assertFalse(by_name["failed-tpl"].ready)
        self.assertIn("wakeupProbe 503", by_name["failed-tpl"].error)
        self.assertEqual(by_name["failed-tpl"].image_name, "broken-agent")

        serialized = json.dumps([t.to_dict() for t in parsed])
        self.assertNotIn("top-secret-key-xyz", serialized)
        self.assertNotIn("another-secret", serialized)
        self.assertNotIn("do-not-expose", serialized)
        self.assertNotIn("API_SERVER_KEY", serialized)
        self.assertNotIn("OTHER_SECRET", serialized)
        self.assertEqual(gw.parse_actor_templates_json(""), [])
        self.assertEqual(gw.parse_actor_templates_json("{}"), [])

    def test_gateway_config_actor_templates_parsing_and_validation(self) -> None:
        cfg_empty = gw.GatewayConfig.from_env({"ACTOR_TEMPLATE": "hermes-dev-e2e"})
        self.assertEqual(cfg_empty.actor_templates, ())

        cfg_prepend = gw.GatewayConfig.from_env(
            {
                "ACTOR_TEMPLATE": "hermes-dev-e2e",
                "ACTOR_TEMPLATES": "opencode-e2e, custom-agent",
            }
        )
        self.assertEqual(
            cfg_prepend.actor_templates,
            ("hermes-dev-e2e", "opencode-e2e", "custom-agent"),
        )

        cfg_dedup = gw.GatewayConfig.from_env(
            {
                "ACTOR_TEMPLATE": "hermes-dev-e2e",
                "ACTOR_TEMPLATES": "opencode-e2e, hermes-dev-e2e, opencode-e2e",
            }
        )
        self.assertEqual(
            cfg_dedup.actor_templates,
            ("opencode-e2e", "hermes-dev-e2e"),
        )

        with self.assertRaises(gw.GatewayValidationError):
            gw.GatewayConfig.from_env({"ACTOR_TEMPLATES": "valid-tpl,BAD_TPL!"})


class SessionGatewayIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end HTTP tests exercising SQLite, mock router, telemetry, and IdleSuspender."""

    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmpdir.name)
        self.db_path = str(self.tmp_path / "sessions.db")
        self.egress_policy_path = self.tmp_path / "egress-policy.yaml"
        self.egress_policy_path.write_text(
            "rules:\n  - http:\n      hostnames: [\"llmd.local\"]\n      ports:\n        numbers: [80]\n",
            encoding="utf-8",
        )
        self.clock = FakeClock()
        self.controller = FakeSubstrateController()
        self.router = MockRouterServer(self.controller)
        self.router_url = await self.router.start()

        # Start a local mock vLLM metrics server on 127.0.0.1.
        self.vllm_metrics_body = (
            'vllm:prefix_cache_hits_total{engine="0"} 7500\n'
            'vllm:prefix_cache_queries_total{engine="0"} 10000\n'
            'vllm:kv_offload_total_bytes_total{engine="0",transfer_type="CPU_to_GPU"} 268435456\n'
            'vllm:kv_offload_total_bytes_total{engine="0",transfer_type="GPU_to_CPU"} 536870912\n'
        )
        async def _handle_metrics(_req: web.Request) -> web.Response:
            return web.Response(text=self.vllm_metrics_body)

        vllm_app = web.Application()
        vllm_app.router.add_get("/metrics", _handle_metrics)
        self.vllm_server = TestServer(vllm_app, host="127.0.0.1")
        await self.vllm_server.start_server()
        vllm_url = f"http://127.0.0.1:{self.vllm_server.port}/metrics"

        self.api_key = "test-hermes-secret-key-0123456789"
        self.config = gw.GatewayConfig(
            port=8080,
            host="127.0.0.1",
            db_path=self.db_path,
            atenet_addr=self.router_url,
            atespace="agent-hermes-interactive",
            actor_template="hermes-interactive",
            egress_policy_path=str(self.egress_policy_path),
            hermes_api_key=self.api_key,
            model_name="Qwen/Qwen3-32B",
            inference_objective="premium-traffic",
            idle_timeout_seconds=60.0,
            idle_poll_interval_seconds=5.0,
            router_timeout_seconds=30.0,
            vllm_metrics_urls=(vllm_url,),
        )
        self.app = gw.create_app(
            self.config,
            controller=self.controller,
            clock=self.clock,
            start_background_tasks=False,
        )
        self.gateway: gw.SessionGateway = self.app[gw.GATEWAY_KEY]
        self.server = TestServer(self.app, host="127.0.0.1")
        self.client = TestClient(self.server, headers={"X-Gateway-Request": "1"})
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.vllm_server.close()
        await self.router.close()
        self._tmpdir.cleanup()

    async def test_health_ready_and_index_security_headers(self) -> None:
        h = await self.client.get("/healthz")
        self.assertEqual(h.status, 200)
        self.assertEqual((await h.json())["status"], "ok")

        r = await self.client.get("/readyz")
        self.assertEqual(r.status, 200)
        self.assertEqual(await r.json(), {"status": "ready", "db": "ok"})

        idx = await self.client.get("/")
        self.assertEqual(idx.status, 200)
        html = await idx.text()
        csp = idx.headers.get("Content-Security-Policy", "")
        self.assertIn("script-src 'self' 'nonce-", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertEqual(idx.headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(idx.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertNotIn("__CSP_NONCE__", html)
        self.assertNotIn("innerHTML", html)
        self.assertNotIn("\u2014", html)
        self.assertIn('id="btn-view-chat"', html)
        self.assertIn('id="btn-view-dashboard"', html)
        self.assertIn('id="dashboard-pane"', html)
        self.assertIn('id="template-select"', html)
        self.assertIn("Harness Runtime", html)
        self.assertNotIn("onclick=", html)
        self.assertIn("Shallow-clone https://github.com/llm-d/llm-d-router", html)
        self.assertIn("Without re-cloning, read /workspace/llm-d-router/pkg/epp/datalayer/endpoint_scope_bench_test.go", html)
        self.assertIn("/static/styles.css", html)
        self.assertIn("/static/js/app.js", html)

        # Static modular assets must be served with security headers and zero innerHTML/em-dash.
        for asset_path in (
            "/static/styles.css",
            "/static/js/state.js",
            "/static/js/dashboard.js",
            "/static/js/chat.js",
            "/static/js/app.js",
        ):
            asset = await self.client.get(asset_path)
            self.assertEqual(asset.status, 200, asset_path)
            self.assertEqual(asset.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(asset.headers.get("X-Frame-Options"), "DENY")
            body_text = await asset.text()
            self.assertNotIn("innerHTML", body_text)
            self.assertNotIn("\u2014", body_text)

        app_js = await (await self.client.get("/static/js/app.js")).text()
        self.assertIn("pollInFlight", app_js)
        self.assertIn("document.hidden", app_js)
        self.assertIn('state.activeView === "dashboard"', app_js)
        chat_js = await (await self.client.get("/static/js/chat.js")).text()
        self.assertIn("MAX_TOOL_EVENTS", chat_js)
        self.assertIn("X-Gateway-Request", chat_js)

    async def test_zero_wake_history_read(self) -> None:
        # 1. Create session (actor starts SUSPENDED; egress policy applied).
        resp = await self.client.post("/api/sessions", json={"title": "Bench Session"})
        self.assertEqual(resp.status, 201)
        sess = await resp.json()
        sid = sess["id"]
        actor = sess["actor_name"]
        self.assertRegex(sid, r"^sess-[0-9a-f]{8}$")
        self.assertRegex(actor, r"^agent-[0-9a-f]{8}$")
        self.assertIn(actor, self.controller.egress_policies)

        # 2. Send Turn 1 so history has real persisted user + assistant messages.
        turn = await self.client.post(
            f"/api/sessions/{sid}/messages",
            json={"content": "Run prefix-cache benchmarks"},
        )
        self.assertEqual(turn.status, 200)
        self.assertEqual(len(self.router.requests), 1)

        # 3. Suspend actor back to SUSPENDED.
        susp = await self.client.post(f"/api/sessions/{sid}/suspend")
        self.assertEqual(susp.status, 200)
        self.assertEqual(self.controller.actors[actor].state, gw.ACTOR_STATE_SUSPENDED)

        # 4. Read session history + list sessions + telemetry -> ZERO router calls!
        hist_resp = await self.client.get(f"/api/sessions/{sid}")
        self.assertEqual(hist_resp.status, 200)
        hist = await hist_resp.json()
        self.assertEqual(hist["served_from"], "sqlite_zero_wake")
        self.assertEqual(hist["session"]["state"], gw.ACTOR_STATE_SUSPENDED)
        self.assertEqual(len(hist["messages"]), 2)
        self.assertEqual(hist["messages"][0]["role"], "user")
        self.assertEqual(hist["messages"][0]["content"], "Run prefix-cache benchmarks")
        self.assertEqual(hist["messages"][1]["role"], "assistant")
        self.assertEqual(hist["messages"][1]["woke_actor"], 1)

        list_resp = await self.client.get("/api/sessions")
        self.assertEqual(list_resp.status, 200)
        tel_resp = await self.client.get("/api/telemetry")
        self.assertEqual(tel_resp.status, 200)

        # Assert router was NEVER invoked by GET /api/sessions/{id}, /api/sessions, or /api/telemetry.
        self.assertEqual(len(self.router.requests), 1)
        self.assertEqual(self.controller.actors[actor].state, gw.ACTOR_STATE_SUSPENDED)

    async def test_lazy_wake_wire_headers_and_woke_actor_flag(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]
        actor = sess["actor_name"]

        # Turn 1 from SUSPENDED -> woke_actor = True.
        r1 = await self.client.post(
            f"/api/sessions/{sid}/messages",
            json={"content": "Turn 1 prompt"},
        )
        self.assertEqual(r1.status, 200)
        d1 = await r1.json()
        self.assertTrue(d1["woke_actor"])
        self.assertEqual(d1["assistant_message"]["woke_actor"], 1)
        self.assertEqual(d1["session"]["state"], gw.ACTOR_STATE_RUNNING)
        self.assertEqual(d1["session"]["inflight"], 0)
        self.assertGreaterEqual(d1["latency_ms"], 0.0)

        # Verify exact wire headers sent to atenet-router.
        req1 = self.router.requests[0]
        self.assertEqual(
            req1["headers"]["ate-target-actor"],
            f"agent-hermes-interactive/{actor}",
        )
        self.assertEqual(req1["headers"]["x-session-id"], sid)
        self.assertNotIn("x-hermes-session-id", req1["headers"])
        self.assertEqual(
            req1["headers"]["x-llm-d-inference-objective"], "premium-traffic"
        )
        self.assertEqual(req1["headers"]["authorization"], f"Bearer {self.api_key}")
        self.assertEqual(req1["body"]["model"], "Qwen/Qwen3-32B")
        self.assertEqual(
            req1["body"]["messages"], [{"role": "user", "content": "Turn 1 prompt"}]
        )

        # Turn 2 while already RUNNING -> woke_actor = False, custom objective forwarded.
        r2 = await self.client.post(
            f"/api/sessions/{sid}/messages",
            json={"content": "Turn 2 prompt", "inference_objective": "standard-traffic"},
        )
        self.assertEqual(r2.status, 200)
        d2 = await r2.json()
        self.assertFalse(d2["woke_actor"])
        self.assertEqual(d2["assistant_message"]["woke_actor"], 0)
        self.assertEqual(
            self.router.requests[1]["headers"]["x-llm-d-inference-objective"],
            "standard-traffic",
        )

        # Manual suspend -> Turn 3 wakes again -> woke_actor = True.
        await self.client.post(f"/api/sessions/{sid}/suspend")
        r3 = await self.client.post(
            f"/api/sessions/{sid}/messages",
            json={"content": "Turn 3 after suspend"},
        )
        self.assertEqual(r3.status, 200)
        self.assertTrue((await r3.json())["woke_actor"])

    async def test_idle_suspender_respects_timeout_and_inflight_guard(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]
        actor = sess["actor_name"]

        # Wake the actor via Turn 1.
        r1 = await self.client.post(
            f"/api/sessions/{sid}/messages", json={"content": "Wake up"}
        )
        self.assertEqual(r1.status, 200)
        self.assertEqual(self.controller.actors[actor].state, gw.ACTOR_STATE_RUNNING)

        # Advance 30s (< 60s timeout) -> must NOT suspend.
        self.clock.advance(30.0)
        suspended = await self.gateway.idle_suspender.run_once()
        self.assertEqual(suspended, [])
        self.assertEqual(self.controller.actors[actor].state, gw.ACTOR_STATE_RUNNING)

        # Start a slow in-flight turn blocked on router gate.
        self.router.gate = asyncio.Event()
        self.router.entered_gate = asyncio.Event()
        turn_task = asyncio.create_task(
            self.client.post(
                f"/api/sessions/{sid}/messages",
                json={"content": "Long go test -bench run"},
            )
        )
        await asyncio.wait_for(self.router.entered_gate.wait(), timeout=5.0)
        self.assertEqual(self.gateway.get_inflight(actor), 1)

        # Manual suspend and delete must return 409 while turn is in flight.
        conflict_susp = await self.client.post(f"/api/sessions/{sid}/suspend")
        self.assertEqual(conflict_susp.status, 409)
        conflict_del = await self.client.delete(f"/api/sessions/{sid}")
        self.assertEqual(conflict_del.status, 409)

        # Advance clock well beyond IDLE_TIMEOUT_SECONDS while turn is in flight.
        self.clock.advance(300.0)
        suspended_inflight = await self.gateway.idle_suspender.run_once()
        self.assertEqual(suspended_inflight, [])
        self.assertEqual(self.controller.actors[actor].state, gw.ACTOR_STATE_RUNNING)

        # Complete the turn; last_active_at updates to current clock before inflight -> 0.
        self.router.gate.set()
        turn_resp = await turn_task
        self.assertEqual(turn_resp.status, 200)
        self.assertEqual(self.gateway.get_inflight(actor), 0)

        # Immediately 5s after completion -> must NOT suspend.
        self.clock.advance(5.0)
        self.assertEqual(await self.gateway.idle_suspender.run_once(), [])

        # Advance past 60s idle with inflight == 0 -> MUST suspend!
        self.clock.advance(60.0)
        suspended_now = await self.gateway.idle_suspender.run_once()
        self.assertEqual(suspended_now, [actor])
        self.assertEqual(self.controller.actors[actor].state, gw.ACTOR_STATE_SUSPENDED)
        stored = self.gateway.store.get_session(sid)
        assert stored is not None
        self.assertEqual(stored["last_state"], gw.ACTOR_STATE_SUSPENDED)

    async def test_telemetry_endpoint_and_manual_suspend_and_delete(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]
        actor = sess["actor_name"]

        await self.client.post(f"/api/sessions/{sid}/messages", json={"content": "Hi"})
        self.clock.advance(15.0)

        tel_resp = await self.client.get("/api/telemetry")
        self.assertEqual(tel_resp.status, 200)
        tel = await tel_resp.json()
        self.assertEqual(tel["atespace"], "agent-hermes-interactive")
        self.assertEqual(tel["actor_counts"]["ACTOR_STATE_RUNNING"], 1)
        self.assertEqual(tel["vllm"]["pods_scraped"], 1)
        self.assertAlmostEqual(tel["vllm"]["prefix_cache_hit_pct"], 75.0)
        self.assertAlmostEqual(tel["vllm"]["kv_offload_cpu_to_gpu_bytes"], 268435456.0)
        self.assertAlmostEqual(tel["vllm"]["kv_offload_gpu_to_cpu_bytes"], 536870912.0)
        self.assertEqual(len(tel["sessions"]), 1)
        self.assertAlmostEqual(tel["sessions"][0]["idle_seconds_remaining"], 45.0)

        # Manual suspend.
        susp_resp = await self.client.post(f"/api/sessions/{sid}/suspend")
        self.assertEqual(susp_resp.status, 200)
        self.assertEqual((await susp_resp.json())["state"], gw.ACTOR_STATE_SUSPENDED)
        self.assertEqual(self.controller.actors[actor].state, gw.ACTOR_STATE_SUSPENDED)

        # Delete session -> deletes egress policy + actor + SQLite row.
        del_resp = await self.client.delete(f"/api/sessions/{sid}")
        self.assertEqual(del_resp.status, 200)
        self.assertTrue((await del_resp.json())["deleted"])
        self.assertNotIn(actor, self.controller.actors)
        self.assertNotIn(actor, self.controller.egress_policies)

        missing = await self.client.get(f"/api/sessions/{sid}")
        self.assertEqual(missing.status, 404)

    async def test_create_session_rolls_back_actor_on_egress_policy_failure(self) -> None:
        self.controller.fail_egress_policy = True
        resp = await self.client.post("/api/sessions", json={})
        self.assertEqual(resp.status, 502)
        self.assertEqual(self.controller.actors, {})
        self.assertEqual(self.gateway.store.list_sessions(), [])
        call_names = [c[0] for c in self.controller.calls]
        self.assertEqual(
            call_names, ["create_actor", "apply_egress_policy", "delete_actor"]
        )

    async def test_boundary_validation_rejects_bad_inputs(self) -> None:
        bad_id = await self.client.get("/api/sessions/not-a-valid-id")
        self.assertEqual(bad_id.status, 400)

        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]

        empty_msg = await self.client.post(
            f"/api/sessions/{sid}/messages", json={"content": "   "}
        )
        self.assertEqual(empty_msg.status, 400)

        bad_obj = await self.client.post(
            f"/api/sessions/{sid}/messages",
            json={"content": "hello", "inference_objective": "bad header\r\ninject"},
        )
        self.assertEqual(bad_obj.status, 400)

    async def test_create_session_fails_hard_on_missing_egress_policy_path(self) -> None:
        self.egress_policy_path.unlink()
        resp = await self.client.post("/api/sessions", json={})
        self.assertEqual(resp.status, 500)
        body = await resp.json()
        self.assertIn("EGRESS_POLICY_PATH", body["error"])
        # Must fail before creating any actor or SQLite session row.
        self.assertEqual(self.controller.calls, [])
        self.assertEqual(self.controller.actors, {})
        self.assertEqual(self.gateway.store.list_sessions(), [])

    async def test_concurrent_post_message_vs_suspend_and_delete_races(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]
        actor = sess["actor_name"]

        # Wake actor first so it is RUNNING.
        wake = await self.client.post(
            f"/api/sessions/{sid}/messages", json={"content": "Wake actor"}
        )
        self.assertEqual(wake.status, 200)
        self.assertEqual(len(self.router.requests), 1)

        # Hold suspend_actor in flight and verify post_message, delete, duplicate suspend,
        # and IdleSuspender all see explicit busy state and cannot race.
        self.controller.suspend_gate = asyncio.Event()
        self.controller.suspend_entered = asyncio.Event()
        suspend_task = asyncio.create_task(
            self.client.post(f"/api/sessions/{sid}/suspend")
        )
        await asyncio.wait_for(self.controller.suspend_entered.wait(), timeout=5.0)
        self.assertEqual(self.gateway.get_lifecycle_op(actor), "suspending")

        r_msg = await self.client.post(
            f"/api/sessions/{sid}/messages", json={"content": "Racing turn"}
        )
        self.assertEqual(r_msg.status, 409)
        self.assertEqual(len(self.router.requests), 1)

        r_del = await self.client.delete(f"/api/sessions/{sid}")
        self.assertEqual(r_del.status, 409)

        r_dup_susp = await self.client.post(f"/api/sessions/{sid}/suspend")
        self.assertEqual(r_dup_susp.status, 409)

        self.clock.advance(120.0)
        self.assertEqual(await self.gateway.idle_suspender.run_once(), [])

        self.controller.suspend_gate.set()
        susp_resp = await suspend_task
        self.assertEqual(susp_resp.status, 200)
        self.assertIsNone(self.gateway.get_lifecycle_op(actor))

        # Hold delete_actor in flight and verify post_message and suspend return 409,
        # and that per-actor lock & lifecycle state are cleaned up after delete.
        self.controller.suspend_gate = None
        self.controller.suspend_entered = None
        self.controller.delete_gate = asyncio.Event()
        self.controller.delete_entered = asyncio.Event()
        delete_task = asyncio.create_task(self.client.delete(f"/api/sessions/{sid}"))
        await asyncio.wait_for(self.controller.delete_entered.wait(), timeout=5.0)
        self.assertEqual(self.gateway.get_lifecycle_op(actor), "deleting")

        r_msg_del = await self.client.post(
            f"/api/sessions/{sid}/messages", json={"content": "Turn during delete"}
        )
        self.assertEqual(r_msg_del.status, 409)

        r_susp_del = await self.client.post(f"/api/sessions/{sid}/suspend")
        self.assertEqual(r_susp_del.status, 409)

        self.controller.delete_gate.set()
        del_resp = await delete_task
        self.assertEqual(del_resp.status, 200)
        self.assertIsNone(self.gateway.get_lifecycle_op(actor))
        self.assertNotIn(actor, self.gateway._actor_locks)

    async def test_concurrent_turn_failure_timeout_and_refresh_preservation(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]
        actor = sess["actor_name"]

        # Simulate concurrent poll not yet seeing newly created actor -> must retain in cache.
        saved_actor = self.controller.actors.pop(actor)
        refreshed = await self.gateway.refresh_actor_states(allow_stale=False)
        self.assertIn(actor, refreshed)
        self.assertEqual(refreshed[actor].state, gw.ACTOR_STATE_SUSPENDED)
        self.controller.actors[actor] = saved_actor

        # Start Turn 1 (held on gate, keeps actor SUSPENDED in controller to simulate stale poll).
        self.router.auto_mark_running = False
        self.router.gate = asyncio.Event()
        self.router.entered_gate = asyncio.Event()
        self.router.gate_match_substring = "SLOW_TURN"
        self.router.fail_match_substring = "FAIL_TURN"

        t1 = asyncio.create_task(
            self.client.post(
                f"/api/sessions/{sid}/messages", json={"content": "SLOW_TURN"}
            )
        )
        try:
            await asyncio.wait_for(self.router.entered_gate.wait(), timeout=5.0)
            self.assertEqual(self.gateway.get_inflight(actor), 1)

            # Concurrent Turn 2 fails -> remaining == 1 so it must NOT revert state to SUSPENDED
            # or prematurely promote RESUMING to RUNNING.
            r2 = await self.client.post(
                f"/api/sessions/{sid}/messages", json={"content": "FAIL_TURN"}
            )
            self.assertEqual(r2.status, 502)
            self.assertEqual(self.gateway.get_inflight(actor), 1)
            cached_during = self.gateway.get_cached_actor_info(actor)
            assert cached_during is not None
            self.assertEqual(cached_during.state, gw.ACTOR_STATE_RESUMING)

            # Stale poll returning SUSPENDED while inflight > 0 must preserve RESUMING in cache.
            polled = await self.gateway.refresh_actor_states(allow_stale=False)
            self.assertEqual(polled[actor].state, gw.ACTOR_STATE_RESUMING)
        finally:
            self.router.gate.set()

        # Complete Turn 1 -> inflight drops to 0 and state becomes RUNNING.
        r1 = await t1
        self.assertEqual(r1.status, 200)
        self.assertEqual(self.gateway.get_inflight(actor), 0)
        cached_after = self.gateway.get_cached_actor_info(actor)
        assert cached_after is not None
        self.assertEqual(cached_after.state, gw.ACTOR_STATE_RUNNING)

        # Timeout on sole turn -> sets ACTOR_STATE_UNKNOWN so live polling reconciles.
        await self.client.post(f"/api/sessions/{sid}/suspend")
        self.router.gate = asyncio.Event()
        self.router.entered_gate = None
        self.router.gate_match_substring = "TIMEOUT_TURN"
        self.gateway.config = gw.GatewayConfig(
            port=self.config.port,
            host=self.config.host,
            db_path=self.config.db_path,
            atenet_addr=self.config.atenet_addr,
            atespace=self.config.atespace,
            actor_template=self.config.actor_template,
            egress_policy_path=self.config.egress_policy_path,
            hermes_api_key=self.config.hermes_api_key,
            model_name=self.config.model_name,
            inference_objective=self.config.inference_objective,
            idle_timeout_seconds=self.config.idle_timeout_seconds,
            idle_poll_interval_seconds=self.config.idle_poll_interval_seconds,
            router_timeout_seconds=0.1,
            vllm_metrics_urls=self.config.vllm_metrics_urls,
        )
        r_timeout = await self.client.post(
            f"/api/sessions/{sid}/messages", json={"content": "TIMEOUT_TURN"}
        )
        self.assertEqual(r_timeout.status, 504)
        self.router.gate.set()
        self.assertEqual(self.gateway.get_inflight(actor), 0)
        cached_to = self.gateway.get_cached_actor_info(actor)
        assert cached_to is not None
        self.assertEqual(cached_to.state, gw.ACTOR_STATE_UNKNOWN)
        stored_to = self.gateway.store.get_session(sid)
        assert stored_to is not None
        self.assertEqual(stored_to["last_state"], gw.ACTOR_STATE_UNKNOWN)

    async def test_cold_wake_empty_504_retries_and_non_empty_504_fails_fast(self) -> None:
        self.gateway.config = gw.GatewayConfig(
            port=self.config.port,
            host=self.config.host,
            db_path=self.config.db_path,
            atenet_addr=self.config.atenet_addr,
            atespace=self.config.atespace,
            actor_template=self.config.actor_template,
            egress_policy_path=self.config.egress_policy_path,
            hermes_api_key=self.config.hermes_api_key,
            model_name=self.config.model_name,
            inference_objective=self.config.inference_objective,
            idle_timeout_seconds=self.config.idle_timeout_seconds,
            idle_poll_interval_seconds=self.config.idle_poll_interval_seconds,
            router_timeout_seconds=10.0,
            wake_retry_attempts=3,
            wake_retry_delay_seconds=0.01,
            vllm_metrics_urls=self.config.vllm_metrics_urls,
        )

        # Case 1: Suspended actor hits two Envoy ext_proc empty-body 504s during cold
        # image pull, then succeeds on attempt 3.
        sess1 = await (await self.client.post("/api/sessions", json={})).json()
        self.router.requests.clear()
        self.router.scripted_responses = [(504, ""), (504, ""), (200, "")]
        r1 = await self.client.post(
            f"/api/sessions/{sess1['id']}/messages", json={"content": "cold wake turn"}
        )
        self.assertEqual(r1.status, 200)
        body1 = await r1.json()
        self.assertTrue(body1["woke_actor"])
        self.assertEqual(len(self.router.requests), 3)

        # Case 2: Non-empty 504 (from upstream handler) must fail fast without retrying.
        sess2 = await (await self.client.post("/api/sessions", json={})).json()
        self.router.requests.clear()
        self.router.scripted_responses = [(504, "upstream actor timeout"), (200, "")]
        r2 = await self.client.post(
            f"/api/sessions/{sess2['id']}/messages", json={"content": "upstream timeout"}
        )
        self.assertEqual(r2.status, 502)
        self.assertEqual(len(self.router.requests), 1)

    async def test_turn_trace_parsing_additive_math_sqlite_and_api_traces(self) -> None:
        sess_a = await (await self.client.post("/api/sessions", json={"title": "Trace A"})).json()
        sess_b = await (await self.client.post("/api/sessions", json={"title": "Trace B"})).json()
        sid_a = sess_a["id"]
        sid_b = sess_b["id"]

        # Delay router by 60ms while actor reports turn_server_ms=30.0 so
        # actor_resume_ms = total_ms - turn_server_ms is strictly positive and exact.
        self.router.response_delay_seconds = 0.06
        trace_header_a = {
            "turn_server_ms": 30.0,
            "inference_ms": 18.5,
            "actor_exec_ms": 11.5,
            "llm_call_count": 2,
            "calls": [
                {
                    "started_at": 1700000001.1,
                    "duration_ms": 10.0,
                    "status_code": 200,
                    "target_host": "llmd-epp.svc:80",
                    "path": "/v1/chat/completions",
                    "model": "Qwen/Qwen3-32B",
                    "request_id": "chatcmpl-call-1",
                    "routed_endpoint": "10.0.0.11:8000",
                    "envoy_upstream_ms": 9.2,
                    "finish_reason": "tool_calls",
                    "usage": {
                        "prompt_tokens": 1200,
                        "completion_tokens": 80,
                        "total_tokens": 1280,
                        "cached_tokens": 900,
                    },
                },
                {
                    "started_at": 1700000001.2,
                    "duration_ms": 8.5,
                    "status_code": 200,
                    "target_host": "llmd-epp.svc:80",
                    "path": "/v1/chat/completions",
                    "model": "Qwen/Qwen3-32B",
                    "request_id": "chatcmpl-call-2",
                    "routed_endpoint": None,
                    "envoy_upstream_ms": None,
                    "finish_reason": "stop",
                    "usage": {
                        "prompt_tokens": 1400,
                        "completion_tokens": 120,
                        "total_tokens": 1520,
                        "cached_tokens": None,
                    },
                },
            ],
        }
        self.router.next_response_headers = {
            "X-Agent-Turn-Trace": json.dumps(trace_header_a)
        }
        r_a = await self.client.post(
            f"/api/sessions/{sid_a}/messages",
            json={"content": "Run traced benchmark"},
        )
        self.assertEqual(r_a.status, 200)
        d_a = await r_a.json()
        tr_a = d_a["trace"]
        self.assertEqual(tr_a["turn_server_ms"], 30.0)
        self.assertEqual(tr_a["inference_ms"], 18.5)
        self.assertEqual(tr_a["actor_exec_ms"], 11.5)
        self.assertEqual(tr_a["llm_call_count"], 2)
        self.assertEqual(tr_a["prompt_tokens"], 2600)
        self.assertEqual(tr_a["completion_tokens"], 200)
        self.assertEqual(tr_a["cached_tokens"], 900)
        # Verify exact additive latency math: actor_resume_ms + inference_ms + actor_exec_ms == total_ms
        expected_resume = round(max(0.0, tr_a["total_ms"] - 30.0), 2)
        self.assertEqual(tr_a["actor_resume_ms"], expected_resume)
        self.assertGreater(tr_a["actor_resume_ms"], 0.0)
        self.assertAlmostEqual(
            tr_a["actor_resume_ms"] + tr_a["inference_ms"] + tr_a["actor_exec_ms"],
            tr_a["total_ms"],
            places=1,
        )
        self.assertEqual(len(tr_a["calls"]), 2)
        self.assertEqual(tr_a["calls"][0]["routed_endpoint"], "10.0.0.11:8000")
        self.assertIsNone(tr_a["calls"][1]["routed_endpoint"])
        self.assertIsNone(tr_a["calls"][1]["cached_tokens"])
        # Trace must also be attached on assistant_message and persisted for zero-wake GET /api/sessions/{id}.
        self.assertEqual(d_a["assistant_message"]["trace"]["id"], tr_a["id"])

        # Turn on Session B with NO cached_tokens anywhere (must stay None, never 0).
        self.router.response_delay_seconds = 0.02
        trace_header_b = {
            "turn_server_ms": 10.0,
            "inference_ms": 6.0,
            "actor_exec_ms": 4.0,
            "llm_call_count": 1,
            "calls": [
                {
                    "started_at": 1700000002.0,
                    "duration_ms": 6.0,
                    "status_code": 200,
                    "target_host": "llmd-epp.svc:80",
                    "path": "/v1/chat/completions",
                    "model": "Qwen/Qwen3-32B",
                    "request_id": "chatcmpl-call-b1",
                    "routed_endpoint": None,
                    "finish_reason": "stop",
                    "usage": {
                        "prompt_tokens": 500,
                        "completion_tokens": 50,
                        "total_tokens": 550,
                        "cached_tokens": None,
                    },
                }
            ],
        }
        self.router.next_response_headers = {
            "X-Agent-Turn-Trace": json.dumps(trace_header_b)
        }
        r_b = await self.client.post(
            f"/api/sessions/{sid_b}/messages",
            json={"content": "Session B turn"},
        )
        self.assertEqual(r_b.status, 200)
        d_b = await r_b.json()
        self.assertIsNone(d_b["trace"]["cached_tokens"])

        # Suspend both actors, then verify GET /api/traces and GET /api/sessions/{id} are strictly zero-wake!
        await self.client.post(f"/api/sessions/{sid_a}/suspend")
        await self.client.post(f"/api/sessions/{sid_b}/suspend")
        router_calls_before = len(self.router.requests)

        all_traces_resp = await self.client.get("/api/traces")
        self.assertEqual(all_traces_resp.status, 200)
        all_traces = await all_traces_resp.json()
        self.assertEqual(all_traces["served_from"], "sqlite_zero_wake")
        self.assertEqual(len(all_traces["turn_traces"]), 2)
        self.assertEqual(len(all_traces["llm_calls"]), 3)
        self.assertEqual(all_traces["summary"]["total_turns"], 2)
        self.assertEqual(all_traces["summary"]["total_llm_calls"], 3)
        self.assertEqual(all_traces["summary"]["total_prompt_tokens"], 3100)
        self.assertEqual(all_traces["summary"]["total_completion_tokens"], 250)
        self.assertEqual(all_traces["summary"]["total_cached_tokens"], 900)

        # Filter by session_id.
        filt_resp = await self.client.get(f"/api/traces?session_id={sid_b}")
        self.assertEqual(filt_resp.status, 200)
        filt = await filt_resp.json()
        self.assertEqual(len(filt["turn_traces"]), 1)
        self.assertEqual(filt["turn_traces"][0]["session_id"], sid_b)
        self.assertEqual(len(filt["llm_calls"]), 1)
        self.assertEqual(filt["llm_calls"][0]["request_id"], "chatcmpl-call-b1")
        self.assertEqual(filt["summary"]["total_turns"], 1)
        self.assertIsNone(filt["summary"]["total_cached_tokens"])

        # Invalid session_id rejected at boundary.
        bad_filt = await self.client.get("/api/traces?session_id=bad-id")
        self.assertEqual(bad_filt.status, 400)

        # Verify GET /api/sessions/{sid_a} attaches persisted trace on assistant message without waking actor.
        hist_a = await (await self.client.get(f"/api/sessions/{sid_a}")).json()
        self.assertEqual(hist_a["messages"][1]["trace"]["inference_ms"], 18.5)
        self.assertEqual(len(self.router.requests), router_calls_before)
        self.assertEqual(self.controller.actors[sess_a["actor_name"]].state, gw.ACTOR_STATE_SUSPENDED)

    async def test_missing_turn_trace_header_stores_nulls_zero_fallback(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]

        # Legacy actor image omits X-Agent-Turn-Trace completely.
        self.router.next_response_headers = {}
        r = await self.client.post(
            f"/api/sessions/{sid}/messages",
            json={"content": "Legacy actor turn"},
        )
        self.assertEqual(r.status, 200)
        d = await r.json()
        tr = d["trace"]
        self.assertGreaterEqual(tr["total_ms"], 0.0)
        self.assertIsNone(tr["turn_server_ms"])
        self.assertIsNone(tr["actor_resume_ms"])
        self.assertIsNone(tr["inference_ms"])
        self.assertIsNone(tr["actor_exec_ms"])
        self.assertIsNone(tr["llm_call_count"])
        self.assertIsNone(tr["prompt_tokens"])
        self.assertIsNone(tr["completion_tokens"])
        self.assertIsNone(tr["cached_tokens"])
        self.assertEqual(tr["calls"], [])

        traces_resp = await (await self.client.get(f"/api/traces?session_id={sid}")).json()
        self.assertEqual(len(traces_resp["turn_traces"]), 1)
        self.assertIsNone(traces_resp["turn_traces"][0]["actor_resume_ms"])
        self.assertIsNone(traces_resp["summary"]["avg_actor_resume_ms"])
        self.assertIsNone(traces_resp["summary"]["avg_inference_ms"])
        self.assertIsNone(traces_resp["summary"]["avg_actor_exec_ms"])
        self.assertIsNone(traces_resp["summary"]["total_prompt_tokens"])
        self.assertEqual(traces_resp["llm_calls"], [])

    @staticmethod
    def _parse_sse_events(raw_text: str) -> list[tuple[str | None, dict[str, Any]]]:
        events: list[tuple[str | None, dict[str, Any]]] = []
        for block in raw_text.replace("\r\n", "\n").split("\n\n"):
            if not block.strip():
                continue
            event_name: str | None = None
            data_lines: list[str] = []
            for line in block.splitlines():
                if not line or line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip() or None
                elif line.startswith("data:"):
                    val = line[5:]
                    if val.startswith(" "):
                        val = val[1:]
                    data_lines.append(val)
            if data_lines:
                events.append((event_name, json.loads("\n".join(data_lines))))
        return events

    async def test_index_no_store_and_session_provisioning_and_config_visibility(self) -> None:
        idx = await self.client.get("/")
        self.assertEqual(idx.status, 200)
        self.assertEqual(idx.headers.get("Cache-Control"), "no-store")
        html = await idx.text()
        self.assertIn("Message your sandboxed agent...", html)
        self.assertNotIn("innerHTML", html)
        self.assertNotIn("\u2014", html)

        create_resp = await self.client.post("/api/sessions", json={"title": "Provisioned"})
        self.assertEqual(create_resp.status, 201)
        sess = await create_resp.json()
        prov = sess.get("provisioning")
        self.assertIsInstance(prov, dict)
        self.assertGreaterEqual(prov["create_actor_ms"], 0.0)
        self.assertGreaterEqual(prov["apply_egress_policy_ms"], 0.0)
        self.assertEqual(prov["actor_template"], "hermes-interactive")
        self.assertEqual(prov["model_name"], "Qwen/Qwen3-32B")

        list_data = await (await self.client.get("/api/sessions")).json()
        self.assertEqual(list_data["actor_template"], "hermes-interactive")
        self.assertEqual(list_data["model_name"], "Qwen/Qwen3-32B")

        tel_data = await (await self.client.get("/api/telemetry")).json()
        self.assertEqual(tel_data["actor_template"], "hermes-interactive")
        self.assertEqual(tel_data["model_name"], "Qwen/Qwen3-32B")

    async def test_sse_streaming_tokens_tool_activity_and_sqlite_persistence(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={"title": "Stream Session"})).json()
        sid = sess["id"]
        actor = sess["actor_name"]

        trace_payload = {
            "turn_server_ms": 42.0,
            "inference_ms": 25.0,
            "actor_exec_ms": 17.0,
            "llm_call_count": 2,
            "calls": [
                {
                    "started_at": 1700000100.0,
                    "duration_ms": 12.0,
                    "status_code": 200,
                    "target_host": "llmd-epp.svc:80",
                    "path": "/v1/chat/completions",
                    "model": "Qwen/Qwen3-32B",
                    "request_id": "chatcmpl-stream-1",
                    "routed_endpoint": "10.0.0.21:8000",
                    "finish_reason": "tool_calls",
                    "usage": {
                        "prompt_tokens": 500,
                        "completion_tokens": 20,
                        "total_tokens": 520,
                        "cached_tokens": 400,
                    },
                },
                {
                    "started_at": 1700000101.0,
                    "duration_ms": 13.0,
                    "status_code": 200,
                    "target_host": "llmd-epp.svc:80",
                    "path": "/v1/chat/completions",
                    "model": "Qwen/Qwen3-32B",
                    "request_id": "chatcmpl-stream-2",
                    "routed_endpoint": "10.0.0.21:8000",
                    "finish_reason": "stop",
                    "usage": {
                        "prompt_tokens": 600,
                        "completion_tokens": 30,
                        "total_tokens": 630,
                        "cached_tokens": 500,
                    },
                },
            ],
        }
        self.router.sse_chunk_delay_seconds = 0.015
        self.router.sse_chunks = [
            b': keepalive\n\n',
            b'event: agent.tool.progress\ndata: {"tool":"terminal","label":"go test -bench=.","toolCallId":"call_1","status":"running"}\n\n',
            b'event: agent.tool.progress\ndata: {"tool":"terminal","toolCallId":"call_1","status":"completed"}\n\n',
            b'data: {"id":"cmpl-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"Hello "}}]}\n\n',
            b'data: {"id":"cmpl-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"world!"}}]}\n\n',
            f"event: agent.turn.trace\ndata: {json.dumps(trace_payload)}\n\n".encode("utf-8"),
            b"data: [DONE]\n\n",
        ]

        resp = await self.client.post(
            f"/api/sessions/{sid}/messages",
            headers={"Accept": "text/event-stream"},
            json={"content": "Run streamed benchmark"},
        )
        self.assertEqual(resp.status, 200)
        self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")

        raw_sse = await resp.text()
        events = self._parse_sse_events(raw_sse)
        names = [name for name, _ in events]
        self.assertEqual(names[0], "turn.started")
        self.assertIn("turn.status", names)
        self.assertIn("tool.progress", names)
        self.assertIn("assistant.delta", names)
        self.assertEqual(names[-1], "turn.done")

        # Verify upstream received stream=True.
        self.assertTrue(self.router.requests[-1]["body"].get("stream"))

        # Verify streamed deltas and tool progress (including measured duration_ms and preserved label).
        deltas = [ev["delta"] for name, ev in events if name == "assistant.delta"]
        self.assertEqual("".join(deltas), "Hello world!")

        tool_evs = [ev for name, ev in events if name == "tool.progress"]
        self.assertEqual(len(tool_evs), 2)
        self.assertEqual(tool_evs[0]["status"], "running")
        self.assertEqual(tool_evs[0]["label"], "go test -bench=.")
        self.assertEqual(tool_evs[1]["status"], "completed")
        self.assertEqual(tool_evs[1]["label"], "go test -bench=.")
        self.assertIsNotNone(tool_evs[1]["duration_ms"])
        self.assertGreater(tool_evs[1]["duration_ms"], 0.0)

        done_ev = events[-1][1]
        self.assertEqual(done_ev["assistant_message"]["content"], "Hello world!")
        self.assertEqual(done_ev["trace"]["llm_call_count"], 2)
        self.assertEqual(done_ev["trace"]["inference_ms"], 25.0)
        self.assertEqual(len(done_ev["trace"]["tool_events"]), 1)
        self.assertEqual(done_ev["trace"]["tool_events"][0]["tool"], "terminal")
        self.assertEqual(done_ev["trace"]["tool_events"][0]["label"], "go test -bench=.")
        self.assertEqual(done_ev["trace"]["tool_events"][0]["status"], "completed")
        self.assertEqual(self.gateway.get_inflight(actor), 0)

        # Suspend and verify zero-wake GET /api/sessions/{id} and GET /api/traces return persisted tool_events.
        await self.client.post(f"/api/sessions/{sid}/suspend")
        router_count_before = len(self.router.requests)

        hist = await (await self.client.get(f"/api/sessions/{sid}")).json()
        self.assertEqual(hist["served_from"], "sqlite_zero_wake")
        self.assertEqual(len(hist["messages"]), 2)
        self.assertEqual(hist["messages"][1]["content"], "Hello world!")
        self.assertEqual(len(hist["messages"][1]["trace"]["tool_events"]), 1)
        self.assertEqual(hist["messages"][1]["trace"]["tool_events"][0]["label"], "go test -bench=.")

        traces = await (await self.client.get(f"/api/traces?session_id={sid}")).json()
        self.assertEqual(len(traces["turn_traces"]), 1)
        self.assertEqual(len(traces["turn_traces"][0]["tool_events"]), 1)
        self.assertEqual(len(traces["llm_calls"]), 2)
        self.assertEqual(len(self.router.requests), router_count_before)

    async def test_sse_streaming_504_wake_retry_and_status_events(self) -> None:
        self.gateway.config = gw.GatewayConfig(
            port=self.config.port,
            host=self.config.host,
            db_path=self.config.db_path,
            atenet_addr=self.config.atenet_addr,
            atespace=self.config.atespace,
            actor_template=self.config.actor_template,
            egress_policy_path=self.config.egress_policy_path,
            hermes_api_key=self.config.hermes_api_key,
            model_name=self.config.model_name,
            inference_objective=self.config.inference_objective,
            idle_timeout_seconds=self.config.idle_timeout_seconds,
            idle_poll_interval_seconds=self.config.idle_poll_interval_seconds,
            router_timeout_seconds=10.0,
            wake_retry_attempts=3,
            wake_retry_delay_seconds=0.01,
            vllm_metrics_urls=self.config.vllm_metrics_urls,
        )
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]
        self.router.scripted_responses = [(504, ""), (200, "")]
        self.router.sse_chunks = [
            b'data: {"choices":[{"delta":{"content":"Woke after retry"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]

        resp = await self.client.post(
            f"/api/sessions/{sid}/messages?stream=1",
            json={"content": "Cold wake stream"},
        )
        self.assertEqual(resp.status, 200)
        events = self._parse_sse_events(await resp.text())
        phases = [ev.get("phase") for name, ev in events if name == "turn.status"]
        self.assertIn("waking", phases)
        self.assertIn("wake_retry", phases)
        self.assertIn("streaming", phases)
        self.assertEqual(events[-1][0], "turn.done")
        self.assertEqual(events[-1][1]["assistant_message"]["content"], "Woke after retry")
        self.assertEqual(len(self.router.requests), 2)

    async def test_sse_streaming_plain_json_upstream_fallback(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]
        self.router.sse_chunks = None
        self.router.reply_text = "Buffered JSON reply"
        self.router.next_response_headers = {
            "X-Agent-Turn-Trace": json.dumps(
                {
                    "turn_server_ms": 15.0,
                    "inference_ms": 10.0,
                    "actor_exec_ms": 5.0,
                    "llm_call_count": 1,
                    "calls": [],
                }
            )
        }

        resp = await self.client.post(
            f"/api/sessions/{sid}/messages",
            headers={"Accept": "text/event-stream"},
            json={"content": "Fallback check"},
        )
        self.assertEqual(resp.status, 200)
        events = self._parse_sse_events(await resp.text())
        deltas = [ev["delta"] for name, ev in events if name == "assistant.delta"]
        self.assertEqual(deltas, ["Buffered JSON reply"])
        self.assertEqual(events[-1][0], "turn.done")
        self.assertEqual(events[-1][1]["assistant_message"]["content"], "Buffered JSON reply")
        self.assertEqual(events[-1][1]["trace"]["inference_ms"], 10.0)

    async def test_sse_streaming_accepts_hermes_native_tool_progress_frames(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]
        self.router.sse_chunks = [
            b'event: hermes.tool.progress\ndata: {"tool":"terminal","label":"git status","toolCallId":"hc_1","status":"running"}\n\n',
            b'event: hermes.tool.progress\ndata: {"tool":"terminal","toolCallId":"hc_1","status":"completed"}\n\n',
            b'data: {"choices":[{"delta":{"content":"Clean tree"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        resp = await self.client.post(
            f"/api/sessions/{sid}/messages",
            headers={"Accept": "text/event-stream"},
            json={"content": "Check git status"},
        )
        self.assertEqual(resp.status, 200)
        events = self._parse_sse_events(await resp.text())
        tool_evs = [ev for name, ev in events if name == "tool.progress"]
        self.assertEqual(len(tool_evs), 2)
        self.assertEqual(tool_evs[0]["status"], "running")
        self.assertEqual(tool_evs[0]["label"], "git status")
        self.assertEqual(tool_evs[1]["status"], "completed")
        self.assertEqual(tool_evs[1]["label"], "git status")

    async def test_custom_session_id_header_and_boundary_validation(self) -> None:
        # Default from_env uses X-Session-Id.
        default_cfg = gw.GatewayConfig.from_env({})
        self.assertEqual(default_cfg.session_id_header, "X-Session-Id")

        # Custom SESSION_ID_HEADER=X-Hermes-Session-Id is accepted and forwarded.
        custom_cfg = gw.GatewayConfig.from_env({"SESSION_ID_HEADER": "X-Hermes-Session-Id"})
        self.assertEqual(custom_cfg.session_id_header, "X-Hermes-Session-Id")

        # Invalid SESSION_ID_HEADER values fail boundary validation.
        for bad in ("", "   ", "X-Bad Header", "X-Bad\r\nHeader", "X-Bad:Colon"):
            with self.assertRaises(gw.GatewayValidationError):
                gw.GatewayConfig(session_id_header=bad)

        # Configure gateway with X-Hermes-Session-Id and verify both JSON and SSE turns.
        self.gateway.config = gw.GatewayConfig(
            port=self.config.port,
            host=self.config.host,
            db_path=self.config.db_path,
            atenet_addr=self.config.atenet_addr,
            atespace=self.config.atespace,
            actor_template=self.config.actor_template,
            egress_policy_path=self.config.egress_policy_path,
            hermes_api_key=self.config.hermes_api_key,
            model_name=self.config.model_name,
            inference_objective=self.config.inference_objective,
            session_id_header="X-Hermes-Session-Id",
            idle_timeout_seconds=self.config.idle_timeout_seconds,
            idle_poll_interval_seconds=self.config.idle_poll_interval_seconds,
            router_timeout_seconds=self.config.router_timeout_seconds,
            wake_retry_attempts=self.config.wake_retry_attempts,
            wake_retry_delay_seconds=self.config.wake_retry_delay_seconds,
            vllm_metrics_urls=self.config.vllm_metrics_urls,
        )
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]

        r_json = await self.client.post(
            f"/api/sessions/{sid}/messages",
            json={"content": "JSON turn with custom session header"},
        )
        self.assertEqual(r_json.status, 200)
        json_req = self.router.requests[-1]
        self.assertEqual(json_req["headers"]["x-hermes-session-id"], sid)
        self.assertNotIn("x-session-id", json_req["headers"])

        self.router.sse_chunks = [
            b'data: {"choices":[{"delta":{"content":"Streamed"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        r_sse = await self.client.post(
            f"/api/sessions/{sid}/messages",
            headers={"Accept": "text/event-stream"},
            json={"content": "SSE turn with custom session header"},
        )
        self.assertEqual(r_sse.status, 200)
        await r_sse.text()
        sse_req = self.router.requests[-1]
        self.assertEqual(sse_req["headers"]["x-hermes-session-id"], sid)
        self.assertNotIn("x-session-id", sse_req["headers"])

    async def test_sse_streaming_error_and_disconnect_release_inflight(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]
        actor = sess["actor_name"]

        # Case 1: Upstream HTTP 500 -> emits turn.error and releases inflight.
        self.router.next_status = 500
        err_resp = await self.client.post(
            f"/api/sessions/{sid}/messages",
            headers={"Accept": "text/event-stream"},
            json={"content": "Trigger upstream error"},
        )
        self.assertEqual(err_resp.status, 200)
        events = self._parse_sse_events(await err_resp.text())
        self.assertEqual(events[-1][0], "turn.error")
        self.assertIn("500", events[-1][1]["error"])
        self.assertEqual(self.gateway.get_inflight(actor), 0)

        # Case 2: Mid-stream client disconnect releases inflight cleanly.
        self.router.next_status = 200
        self.gateway.sse_keepalive_seconds = 0.05
        self.router.sse_mid_gate = asyncio.Event()
        self.router.sse_mid_entered = asyncio.Event()
        self.router.sse_chunks = [
            b'data: {"choices":[{"delta":{"content":"partial "}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"tail"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]

        async with self.client.post(
            f"/api/sessions/{sid}/messages",
            headers={"Accept": "text/event-stream"},
            json={"content": "Disconnect mid-stream"},
        ) as live_resp:
            self.assertEqual(live_resp.status, 200)
            await asyncio.wait_for(self.router.sse_mid_entered.wait(), timeout=5.0)
            self.assertEqual(self.gateway.get_inflight(actor), 1)
            # Abort connection mid-stream without waiting for completion.
            live_resp.close()

        # Wait briefly for keepalive / disconnect cleanup to release inflight.
        for _ in range(40):
            if self.gateway.get_inflight(actor) == 0:
                break
            await asyncio.sleep(0.05)
        self.router.sse_mid_gate.set()
        self.assertEqual(self.gateway.get_inflight(actor), 0)

    async def test_sse_upstream_error_frame_aborts_without_persisting_assistant(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]
        actor = sess["actor_name"]

        # Case 1: Explicit `event: error` SSE frame from upstream actor/adapter.
        self.router.next_status = 200
        self.router.sse_chunks = [
            b'event: error\ndata: {"error":{"message":"Provider rate limit exceeded"}}\n\n',
            b"data: [DONE]\n\n",
        ]
        resp = await self.client.post(
            f"/api/sessions/{sid}/messages",
            headers={"Accept": "text/event-stream"},
            json={"content": "Trigger event error"},
        )
        self.assertEqual(resp.status, 200)
        events = self._parse_sse_events(await resp.text())
        names = [name for name, _ in events]
        self.assertNotIn("turn.done", names)
        self.assertEqual(names[-1], "turn.error")
        self.assertIn("Provider rate limit exceeded", events[-1][1]["error"])
        self.assertEqual(self.gateway.get_inflight(actor), 0)

        hist = await (await self.client.get(f"/api/sessions/{sid}")).json()
        roles = [m["role"] for m in hist["messages"]]
        self.assertEqual(roles, ["user"])

        # Case 2: Unnamed SSE data frame containing `{"error": {...}}`.
        self.router.sse_chunks = [
            b'data: {"error":{"message":"Context window exceeded","detail":"max_len=32768"}}\n\n',
        ]
        resp2 = await self.client.post(
            f"/api/sessions/{sid}/messages",
            headers={"Accept": "text/event-stream"},
            json={"content": "Trigger inline error"},
        )
        self.assertEqual(resp2.status, 200)
        events2 = self._parse_sse_events(await resp2.text())
        names2 = [name for name, _ in events2]
        self.assertNotIn("turn.done", names2)
        self.assertEqual(names2[-1], "turn.error")
        self.assertIn("Context window exceeded", events2[-1][1]["error"])
        self.assertEqual(events2[-1][1].get("detail"), "max_len=32768")
        self.assertEqual(self.gateway.get_inflight(actor), 0)

        hist2 = await (await self.client.get(f"/api/sessions/{sid}")).json()
        self.assertEqual([m["role"] for m in hist2["messages"]], ["user", "user"])

    def test_sse_frame_parser_preserves_unicode_line_separators_and_caps_buffer(self) -> None:
        parser = gw._SSEFrameParser()
        payload = '{"choices":[{"delta":{"content":"before\u2028middle\u2029after"}}]}'
        raw = f"data: {payload}\r\n\r\n".encode("utf-8")
        # Feed split across a multi-byte UTF-8 sequence inside \u2028.
        split_at = raw.index(b"\xe2\x80\xa8") + 1
        self.assertEqual(parser.feed(raw[:split_at]), [])
        frames = parser.feed(raw[split_at:])
        self.assertEqual(len(frames), 1)
        evt_name, data_str = frames[0]
        self.assertIsNone(evt_name)
        parsed = json.loads(data_str)
        self.assertEqual(
            parsed["choices"][0]["delta"]["content"],
            "before\u2028middle\u2029after",
        )

        # Runaway frame beyond max_buf_bytes is dropped without crashing and parser recovers.
        bounded = gw._SSEFrameParser(max_buf_bytes=64)
        self.assertEqual(bounded.feed(b"data: " + (b"x" * 100)), [])
        self.assertEqual(len(bounded._buf), 0)
        recovered = bounded.feed(b"tail\n\ndata: ok\n\n")
        self.assertEqual(recovered, [(None, "ok")])

    async def test_update_session_activity_error_releases_inflight(self) -> None:
        import sqlite3

        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]
        actor = sess["actor_name"]

        # Persistent SQLite failure on update_session_activity must still release inflight to 0.
        with mock.patch.object(
            self.gateway.store,
            "update_session_activity",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            resp = await self.client.post(
                f"/api/sessions/{sid}/messages",
                json={"content": "Trigger sqlite error"},
            )
            self.assertEqual(resp.status, 500)

        self.assertEqual(self.gateway.get_inflight(actor), 0)

        # Verify subsequent turn succeeds once SQLite recovers (no stuck inflight).
        self.router.sse_chunks = None
        self.router.reply_text = "Recovered ok"
        ok_resp = await self.client.post(
            f"/api/sessions/{sid}/messages",
            json={"content": "After recovery"},
        )
        self.assertEqual(ok_resp.status, 200)
        ok_body = await ok_resp.json()
        self.assertEqual(ok_body["assistant_message"]["content"], "Recovered ok")
        self.assertEqual(self.gateway.get_inflight(actor), 0)

    def test_sqlite_idempotent_tool_events_column_migration(self) -> None:
        import sqlite3

        legacy_db = str(self.tmp_path / "legacy.db")
        conn = sqlite3.connect(legacy_db)
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                title TEXT,
                actor_name TEXT,
                created_at REAL,
                last_active_at REAL,
                last_state TEXT
            );
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                role TEXT,
                content TEXT,
                latency_ms REAL,
                woke_actor INTEGER,
                created_at REAL
            );
            CREATE TABLE turn_traces (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                actor_name TEXT,
                message_id INTEGER,
                woke_actor INTEGER,
                total_ms REAL,
                actor_resume_ms REAL,
                inference_ms REAL,
                actor_exec_ms REAL,
                turn_server_ms REAL,
                llm_call_count INTEGER,
                prompt_tokens INTEGER,
                completion_tokens INTEGER,
                cached_tokens INTEGER,
                created_at REAL
            );
            """
        )
        conn.close()

        store = gw.SessionStore(legacy_db)
        try:
            store.create_session(
                session_id="sess-aabbccdd",
                title="Legacy",
                actor_name="agent-aabbccdd",
                now=1.0,
            )
            msg = store.add_message(
                session_id="sess-aabbccdd",
                role="assistant",
                content="ok",
                latency_ms=10.0,
                woke_actor=False,
                created_at=2.0,
            )
            tr = store.record_turn_trace(
                session_id="sess-aabbccdd",
                actor_name="agent-aabbccdd",
                message_id=msg["id"],
                woke_actor=False,
                total_ms=10.0,
                actor_resume_ms=1.0,
                inference_ms=5.0,
                actor_exec_ms=4.0,
                turn_server_ms=9.0,
                llm_call_count=1,
                prompt_tokens=10,
                completion_tokens=5,
                cached_tokens=None,
                created_at=2.0,
                calls=[],
                tool_events=[
                    {
                        "tool": "terminal",
                        "label": "ls",
                        "toolCallId": "c1",
                        "status": "completed",
                        "duration_ms": 3.5,
                        "is_error": False,
                    }
                ],
            )
            self.assertEqual(len(tr["tool_events"]), 1)
            reloaded = store.get_messages("sess-aabbccdd")
            self.assertEqual(reloaded[0]["trace"]["tool_events"][0]["label"], "ls")
        finally:
            store.close()

    async def test_get_api_templates_discovery_allowlist_cache_and_fallback(self) -> None:
        self.controller.templates = [
            gw.ActorTemplateInfo(
                name="opencode-interactive",
                ready=True,
                image_name="opencode-actor",
                model_name="Qwen/Qwen3-32B",
            ),
            gw.ActorTemplateInfo(
                name="hermes-interactive",
                ready=True,
                image_name="hermes-dev",
                model_name="Qwen/Qwen3-32B",
            ),
            gw.ActorTemplateInfo(
                name="experimental-tpl",
                ready=False,
                error="golden snapshot building",
                image_name="exp-agent",
            ),
        ]

        # Auto-discovery returns all templates with default template ordered first.
        resp = await self.client.get("/api/templates")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["default_template"], "hermes-interactive")
        self.assertIsNone(data["substrate_error"])
        self.assertEqual(
            [t["name"] for t in data["templates"]],
            ["hermes-interactive", "experimental-tpl", "opencode-interactive"],
        )

        # GET /api/sessions and GET /api/telemetry include default_template and available_templates
        # and reuse the 15s TTL cache without hammering list_actor_templates.
        calls_after_templates = self.controller.list_templates_calls
        sess_data = await (await self.client.get("/api/sessions")).json()
        self.assertEqual(sess_data["default_template"], "hermes-interactive")
        self.assertEqual(len(sess_data["available_templates"]), 3)
        tel_data = await (await self.client.get("/api/telemetry")).json()
        self.assertEqual(tel_data["default_template"], "hermes-interactive")
        self.assertEqual(len(tel_data["available_templates"]), 3)
        self.assertEqual(self.controller.list_templates_calls, calls_after_templates)

        # Advance past 15s TTL -> next telemetry poll refreshes templates.
        self.clock.advance(16.0)
        await self.client.get("/api/telemetry")
        self.assertEqual(self.controller.list_templates_calls, calls_after_templates + 1)

        # ACTOR_TEMPLATES allowlist restricts exposed templates.
        self.gateway.config = gw.GatewayConfig(
            port=self.config.port,
            host=self.config.host,
            db_path=self.config.db_path,
            atenet_addr=self.config.atenet_addr,
            atespace=self.config.atespace,
            actor_template=self.config.actor_template,
            actor_templates=("opencode-interactive",),
            egress_policy_path=self.config.egress_policy_path,
            hermes_api_key=self.config.hermes_api_key,
            model_name=self.config.model_name,
            inference_objective=self.config.inference_objective,
            idle_timeout_seconds=self.config.idle_timeout_seconds,
            idle_poll_interval_seconds=self.config.idle_poll_interval_seconds,
            router_timeout_seconds=self.config.router_timeout_seconds,
            vllm_metrics_urls=self.config.vllm_metrics_urls,
        )
        allow_resp = await (await self.client.get("/api/templates")).json()
        self.assertEqual(
            [t["name"] for t in allow_resp["templates"]],
            ["hermes-interactive", "opencode-interactive"],
        )

        # Discovery failure falls back cleanly to configured default/allowlist with error surfaced.
        self.controller.fail_list_templates = True
        fail_resp = await (await self.client.get("/api/templates")).json()
        self.assertIsNotNone(fail_resp["substrate_error"])
        self.assertEqual(
            [t["name"] for t in fail_resp["templates"]],
            ["hermes-interactive", "opencode-interactive"],
        )
        self.assertTrue(all(t["ready"] for t in fail_resp["templates"]))

    async def test_create_session_with_custom_actor_template_and_validation(self) -> None:
        self.controller.templates = [
            gw.ActorTemplateInfo(
                name="hermes-interactive",
                ready=True,
                image_name="hermes-dev",
                model_name="Qwen/Qwen3-32B",
            ),
            gw.ActorTemplateInfo(
                name="opencode-interactive",
                ready=True,
                image_name="opencode-actor",
                model_name="Qwen/Qwen3-32B",
            ),
            gw.ActorTemplateInfo(
                name="building-tpl",
                ready=False,
                error="",
                image_name="building-agent",
            ),
            gw.ActorTemplateInfo(
                name="broken-tpl",
                ready=False,
                error="golden snapshot failed: pull error",
                image_name="broken-agent",
            ),
        ]

        # Valid custom actor_template is forwarded, persisted, and returned across all endpoints.
        r_oc = await self.client.post(
            "/api/sessions",
            json={"title": "OpenCode Bench", "actor_template": "opencode-interactive"},
        )
        self.assertEqual(r_oc.status, 201)
        s_oc = await r_oc.json()
        self.assertEqual(s_oc["actor_template"], "opencode-interactive")
        self.assertEqual(s_oc["provisioning"]["actor_template"], "opencode-interactive")
        self.assertEqual(
            self.controller.created_templates[s_oc["actor_name"]],
            "opencode-interactive",
        )

        # Default session uses config.actor_template.
        r_h = await self.client.post("/api/sessions", json={"title": "Hermes Bench"})
        self.assertEqual(r_h.status, 201)
        s_h = await r_h.json()
        self.assertEqual(s_h["actor_template"], "hermes-interactive")
        self.assertEqual(
            self.controller.created_templates[s_h["actor_name"]],
            "hermes-interactive",
        )

        # Verify persistence across GET /api/sessions, GET /api/sessions/{id}, GET /api/telemetry.
        hist_oc = await (await self.client.get(f"/api/sessions/{s_oc['id']}")).json()
        self.assertEqual(hist_oc["session"]["actor_template"], "opencode-interactive")

        listed = await (await self.client.get("/api/sessions")).json()
        tpl_by_id = {s["id"]: s["actor_template"] for s in listed["sessions"]}
        self.assertEqual(tpl_by_id[s_oc["id"]], "opencode-interactive")
        self.assertEqual(tpl_by_id[s_h["id"]], "hermes-interactive")

        tel = await (await self.client.get("/api/telemetry")).json()
        tel_by_id = {s["id"]: s["actor_template"] for s in tel["sessions"]}
        self.assertEqual(tel_by_id[s_oc["id"]], "opencode-interactive")
        self.assertEqual(tel_by_id[s_h["id"]], "hermes-interactive")

        actors_before_rejects = set(self.controller.actors.keys())

        # Invalid syntax -> 400.
        for bad_payload in (
            {"actor_template": "INVALID_NAME!"},
            {"actor_template": "   "},
            {"actor_template": 123},
        ):
            r_bad = await self.client.post("/api/sessions", json=bad_payload)
            self.assertEqual(r_bad.status, 400)

        # Unknown template (not in discovered list) -> 400.
        r_unk = await self.client.post(
            "/api/sessions", json={"actor_template": "nonexistent-tpl"}
        )
        self.assertEqual(r_unk.status, 400)

        # Unready templates -> 409 Conflict with clear message.
        r_bld = await self.client.post(
            "/api/sessions", json={"actor_template": "building-tpl"}
        )
        self.assertEqual(r_bld.status, 409)
        self.assertIn("not ready", (await r_bld.json())["error"])

        r_brk = await self.client.post(
            "/api/sessions", json={"actor_template": "broken-tpl"}
        )
        self.assertEqual(r_brk.status, 409)
        self.assertIn("pull error", (await r_brk.json())["error"])

        # Configured allowlist rejects non-allowlisted template -> 400.
        self.gateway.config = gw.GatewayConfig(
            port=self.config.port,
            host=self.config.host,
            db_path=self.config.db_path,
            atenet_addr=self.config.atenet_addr,
            atespace=self.config.atespace,
            actor_template="hermes-interactive",
            actor_templates=("hermes-interactive",),
            egress_policy_path=self.config.egress_policy_path,
            hermes_api_key=self.config.hermes_api_key,
            model_name=self.config.model_name,
            inference_objective=self.config.inference_objective,
            idle_timeout_seconds=self.config.idle_timeout_seconds,
            idle_poll_interval_seconds=self.config.idle_poll_interval_seconds,
            router_timeout_seconds=self.config.router_timeout_seconds,
            vllm_metrics_urls=self.config.vllm_metrics_urls,
        )
        r_disallowed = await self.client.post(
            "/api/sessions", json={"actor_template": "opencode-interactive"}
        )
        self.assertEqual(r_disallowed.status, 400)

        # Zero stray actors created by any rejected request.
        self.assertEqual(set(self.controller.actors.keys()), actors_before_rejects)

    async def test_sqlite_legacy_sessions_migration_and_actor_template_fallback(self) -> None:
        import sqlite3

        legacy_db = str(self.tmp_path / "legacy-sessions.db")
        conn = sqlite3.connect(legacy_db)
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                title TEXT,
                actor_name TEXT,
                created_at REAL,
                last_active_at REAL,
                last_state TEXT
            );
            INSERT INTO sessions (id, title, actor_name, created_at, last_active_at, last_state)
            VALUES ('sess-11223344', 'Legacy Session', 'agent-11223344', 100.0, 100.0, 'ACTOR_STATE_SUSPENDED');
            """
        )
        conn.close()

        migrated_store = gw.SessionStore(legacy_db)
        try:
            migrated_store.create_session(
                session_id="sess-55667788",
                title="OpenCode Session",
                actor_name="agent-55667788",
                now=200.0,
                actor_template="opencode-interactive",
            )
            legacy_row = migrated_store.get_session("sess-11223344")
            assert legacy_row is not None
            self.assertIsNone(legacy_row["actor_template"])

            new_row = migrated_store.get_session("sess-55667788")
            assert new_row is not None
            self.assertEqual(new_row["actor_template"], "opencode-interactive")

            # Verify gateway enrichment falls back to config.actor_template for legacy NULL rows.
            migrated_app = gw.create_app(
                self.config,
                store=migrated_store,
                controller=self.controller,
                clock=self.clock,
                start_background_tasks=False,
            )
            migrated_server = TestServer(migrated_app, host="127.0.0.1")
            migrated_client = TestClient(migrated_server)
            await migrated_client.start_server()
            try:
                hist_legacy = await (
                    await migrated_client.get("/api/sessions/sess-11223344")
                ).json()
                self.assertEqual(
                    hist_legacy["session"]["actor_template"], "hermes-interactive"
                )
                listed = await (await migrated_client.get("/api/sessions")).json()
                by_id = {s["id"]: s["actor_template"] for s in listed["sessions"]}
                self.assertEqual(by_id["sess-11223344"], "hermes-interactive")
                self.assertEqual(by_id["sess-55667788"], "opencode-interactive")
            finally:
                await migrated_client.close()
        finally:
            # migrated_app cleanup closes migrated_store; close safely if still open.
            try:
                migrated_store.close()
            except Exception:
                pass


class KubectlAteControllerTests(unittest.IsolatedAsyncioTestCase):
    """Behavioral tests for KubectlAteController argv generation and idempotency."""

    async def test_argv_generation_and_idempotent_deletes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            token_file = tmp_path / "token"
            token_file.write_text("sa-jwt-token", encoding="utf-8")
            policy_file = tmp_path / "egress-policy.yaml"
            policy_file.write_text("rules: []\n", encoding="utf-8")

            cfg = gw.GatewayConfig(
                atespace="agent-hermes-interactive",
                actor_template="hermes-interactive",
                ate_api_endpoint="api.ate-system.svc:443",
                ate_token_file=str(token_file),
                egress_policy_path=str(policy_file),
            )
            ctrl = gw.KubectlAteController(cfg)

            recorded_argvs: list[tuple[str, ...]] = []
            responses: list[tuple[int, bytes, bytes]] = []

            class _FakeProc:
                def __init__(self, rc: int, out: bytes, err: bytes) -> None:
                    self.returncode = rc
                    self._out = out
                    self._err = err

                async def communicate(self) -> tuple[bytes, bytes]:
                    return (self._out, self._err)

                def kill(self) -> None:
                    pass

                async def wait(self) -> int:
                    return self.returncode

            async def _fake_exec(*argv: str, **_kwargs: Any) -> _FakeProc:
                recorded_argvs.append(argv)
                rc, out, err = responses.pop(0)
                return _FakeProc(rc, out, err)

            base = (
                "kubectl",
                "ate",
                "--endpoint",
                "api.ate-system.svc:443",
                "--token-file",
                str(token_file),
            )

            with mock.patch.object(asyncio, "create_subprocess_exec", side_effect=_fake_exec):
                responses.extend(
                    [
                        (0, b"", b""),  # create_actor
                        (0, b"", b""),  # apply_egress_policy
                        (0, b"", b""),  # suspend_actor
                        (
                            0,
                            json.dumps(
                                {
                                    "actors": [
                                        {
                                            "metadata": {"name": "agent-12345678"},
                                            "status": {"state": "ACTOR_STATE_RUNNING"},
                                        }
                                    ]
                                }
                            ).encode("utf-8"),
                            b"",
                        ),  # list_actors
                        (1, b"", b"Error: actor agent-12345678 Not Found"),  # delete_actor idempotent
                        (1, b"", b"Error: actor has no egress policy"),  # delete_egress_policy idempotent
                        (1, b"", b"Error: egress policy not found"),  # delete_egress_policy idempotent
                        (1, b"", b"Error: permission denied"),  # delete_actor non-404 fails hard
                    ]
                )

                await ctrl.create_actor("agent-12345678")
                await ctrl.apply_egress_policy("agent-12345678", str(policy_file))
                await ctrl.suspend_actor("agent-12345678")
                actors = await ctrl.list_actors()
                self.assertEqual(actors["agent-12345678"].state, gw.ACTOR_STATE_RUNNING)

                # Idempotent deletes ignore "not found" and "has no egress policy".
                await ctrl.delete_actor("agent-12345678")
                await ctrl.delete_egress_policy("agent-12345678")
                await ctrl.delete_egress_policy("agent-12345678")

                # Non-idempotent errors must still fail hard.
                with self.assertRaises(gw.SubstrateCommandError):
                    await ctrl.delete_actor("agent-12345678")

            self.assertEqual(
                recorded_argvs[0],
                base
                + (
                    "create",
                    "actor",
                    "-a",
                    "agent-hermes-interactive",
                    "--template",
                    "hermes-interactive",
                    "agent-12345678",
                ),
            )
            self.assertEqual(
                recorded_argvs[1],
                base
                + (
                    "create",
                    "egress-policy",
                    "agent-12345678",
                    "-a",
                    "agent-hermes-interactive",
                    "-f",
                    str(policy_file.resolve()),
                ),
            )
            self.assertEqual(
                recorded_argvs[2],
                base
                + ("suspend", "actor", "-a", "agent-hermes-interactive", "agent-12345678"),
            )
            self.assertEqual(
                recorded_argvs[3],
                base + ("get", "actors", "-a", "agent-hermes-interactive", "-o", "json"),
            )
            self.assertEqual(
                recorded_argvs[4],
                base + ("delete", "actor", "-a", "agent-hermes-interactive", "agent-12345678"),
            )
            self.assertEqual(
                recorded_argvs[5],
                base
                + (
                    "delete",
                    "egress-policy",
                    "agent-12345678",
                    "-a",
                    "agent-hermes-interactive",
                ),
            )

            # Missing egress policy file fails hard before executing subprocess.
            with self.assertRaises(gw.SubstrateCommandError):
                await ctrl.apply_egress_policy(
                    "agent-12345678", str(tmp_path / "does-not-exist.yaml")
                )

            # Custom actor_template override and list_actor_templates argv generation.
            recorded_argvs.clear()
            responses.extend(
                [
                    (0, b"", b""),
                    (
                        0,
                        json.dumps(
                            {
                                "actorTemplates": [
                                    {
                                        "metadata": {"name": "opencode-interactive"},
                                        "containers": [
                                            {
                                                "image": "gcr.io/demo/opencode-actor@sha256:abc",
                                                "env": [
                                                    {"name": "MODEL_NAME", "value": "Qwen/Qwen3-32B"}
                                                ],
                                            }
                                        ],
                                        "status": {
                                            "goldenSnapshotStatus": {
                                                "goldenTag": {"name": "g1"}
                                            }
                                        },
                                    }
                                ]
                            }
                        ).encode("utf-8"),
                        b"",
                    ),
                ]
            )
            with mock.patch.object(asyncio, "create_subprocess_exec", side_effect=_fake_exec):
                await ctrl.create_actor(
                    "agent-87654321", actor_template="opencode-interactive"
                )
                templates = await ctrl.list_actor_templates()

            self.assertEqual(
                recorded_argvs[0],
                base
                + (
                    "create",
                    "actor",
                    "-a",
                    "agent-hermes-interactive",
                    "--template",
                    "opencode-interactive",
                    "agent-87654321",
                ),
            )
            self.assertEqual(
                recorded_argvs[1],
                base
                + (
                    "get",
                    "actor-templates",
                    "-a",
                    "agent-hermes-interactive",
                    "-o",
                    "json",
                ),
            )
            self.assertEqual(len(templates), 1)
            self.assertEqual(templates[0].name, "opencode-interactive")
            self.assertTrue(templates[0].ready)
            self.assertEqual(templates[0].image_name, "opencode-actor")


class RouterTLSProviderTests(unittest.TestCase):
    """Behavioral tests for RouterTLSProvider missing-cert failure and cert rotation."""

    @staticmethod
    def _generate_self_signed_bundle(target_dir: pathlib.Path, cn: str) -> tuple[bytes, bytes]:
        key_path = target_dir / f"{cn}.key"
        cert_path = target_dir / f"{cn}.crt"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-keyout",
                str(key_path),
                "-out",
                str(cert_path),
                "-days",
                "1",
                "-nodes",
                "-subj",
                f"/CN={cn}",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cert_bytes = cert_path.read_bytes()
        key_bytes = key_path.read_bytes()
        return cert_bytes, cert_bytes + key_bytes

    def test_http_skips_tls_and_missing_certs_fail_hard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            provider = gw.RouterTLSProvider(tmp)
            self.assertFalse(provider.get_ssl_param("http://127.0.0.1:8080"))
            with self.assertRaises(RuntimeError):
                provider.get_ssl_param("https://atenet-router.ate-system.svc:443")

    def test_caches_context_and_reloads_on_cert_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cert_dir = pathlib.Path(tmp)
            ca_file = cert_dir / "router-ca.pem"
            bundle_file = cert_dir / "credential-bundle.pem"

            ca_v1, bundle_v1 = self._generate_self_signed_bundle(cert_dir, "router-v1")
            ca_file.write_bytes(ca_v1)
            bundle_file.write_bytes(bundle_v1)

            provider = gw.RouterTLSProvider(str(cert_dir))
            ctx1 = provider.get_ssl_param("https://atenet-router.ate-system.svc:443")
            self.assertIsInstance(ctx1, ssl.SSLContext)
            assert isinstance(ctx1, ssl.SSLContext)
            self.assertEqual(ctx1.minimum_version, ssl.TLSVersion.TLSv1_2)

            # Identical stat key reuses cached SSLContext.
            ctx2 = provider.get_ssl_param("https://atenet-router.ate-system.svc:443")
            self.assertIs(ctx1, ctx2)

            # Rotate credential-bundle.pem via atomic rename while keeping identical mtime_ns
            # to verify inode/size cache key invalidation.
            orig_st = bundle_file.stat()
            _, bundle_v2 = self._generate_self_signed_bundle(cert_dir, "router-v2-rotated")
            staged = cert_dir / "credential-bundle.pem.new"
            staged.write_bytes(bundle_v2)
            os.utime(staged, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
            os.replace(staged, bundle_file)

            ctx3 = provider.get_ssl_param("https://atenet-router.ate-system.svc:443")
            self.assertIsInstance(ctx3, ssl.SSLContext)
            self.assertIsNot(ctx1, ctx3)

            # Rotate router-ca.pem and confirm reload again.
            ca_v2, _ = self._generate_self_signed_bundle(cert_dir, "router-ca-v2")
            staged_ca = cert_dir / "router-ca.pem.new"
            staged_ca.write_bytes(ca_v2)
            os.replace(staged_ca, ca_file)

            ctx4 = provider.get_ssl_param("https://atenet-router.ate-system.svc:443")
            self.assertIsInstance(ctx4, ssl.SSLContext)
            self.assertIsNot(ctx3, ctx4)


class ReviewFixRegressionTests(unittest.IsolatedAsyncioTestCase):
    """Targeted tests for CSRF, in-cluster vLLM scraping, caching, rollbacks, and SSE edge cases."""

    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmpdir.name)
        self.db_path = str(self.tmp_path / "sessions.db")
        self.egress_policy_path = self.tmp_path / "egress-policy.yaml"
        self.egress_policy_path.write_text("rules: []\n", encoding="utf-8")
        self.clock = FakeClock()
        self.controller = FakeSubstrateController()
        self.router = MockRouterServer(self.controller)
        self.router_url = await self.router.start()
        self.config = gw.GatewayConfig(
            port=8080,
            host="127.0.0.1",
            db_path=self.db_path,
            atenet_addr=self.router_url,
            atespace="agent-hermes-interactive",
            actor_template="hermes-interactive",
            egress_policy_path=str(self.egress_policy_path),
            hermes_api_key="test-key-0123456789",
            model_name="Qwen/Qwen3-32B",
            inference_objective="premium-traffic",
            idle_timeout_seconds=60.0,
            idle_poll_interval_seconds=5.0,
            router_timeout_seconds=10.0,
        )
        self.app = gw.create_app(
            self.config,
            controller=self.controller,
            clock=self.clock,
            start_background_tasks=False,
        )
        self.gateway: gw.SessionGateway = self.app[gw.GATEWAY_KEY]
        self.server = TestServer(self.app, host="127.0.0.1")
        self.client = TestClient(self.server, headers={"X-Gateway-Request": "1"})
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.router.close()
        self._tmpdir.cleanup()

    async def test_csrf_middleware_blocks_cross_origin_and_missing_header(self) -> None:
        raw_client = TestClient(self.server)
        await raw_client.start_server()
        try:
            # Missing X-Gateway-Request on mutating routes returns 403.
            r_no_hdr = await raw_client.post("/api/sessions", json={})
            self.assertEqual(r_no_hdr.status, 403)

            # Wrong X-Gateway-Request value returns 403.
            r_bad_hdr = await raw_client.post(
                "/api/sessions",
                json={},
                headers={"X-Gateway-Request": "0"},
            )
            self.assertEqual(r_bad_hdr.status, 403)

            # Cross-site Sec-Fetch-Site rejected even with custom header.
            r_cross_site = await raw_client.post(
                "/api/sessions",
                json={},
                headers={
                    "X-Gateway-Request": "1",
                    "Sec-Fetch-Site": "cross-site",
                },
            )
            self.assertEqual(r_cross_site.status, 403)

            # Null or mismatched Origin rejected.
            r_null_orig = await raw_client.post(
                "/api/sessions",
                json={},
                headers={"X-Gateway-Request": "1", "Origin": "null"},
            )
            self.assertEqual(r_null_orig.status, 403)

            r_evil_orig = await raw_client.post(
                "/api/sessions",
                json={},
                headers={"X-Gateway-Request": "1", "Origin": "https://evil.example"},
            )
            self.assertEqual(r_evil_orig.status, 403)

            # text/plain body rejected with 415.
            r_text = await raw_client.post(
                "/api/sessions",
                data='{"title":"csrf"}',
                headers={"X-Gateway-Request": "1", "Content-Type": "text/plain"},
            )
            self.assertEqual(r_text.status, 415)

            # Same-origin Origin + Sec-Fetch-Site: same-origin + X-Gateway-Request: 1 succeeds.
            origin = f"http://127.0.0.1:{self.server.port}"
            r_ok = await raw_client.post(
                "/api/sessions",
                json={"title": "CSRF Safe"},
                headers={
                    "X-Gateway-Request": "1",
                    "Origin": origin,
                    "Sec-Fetch-Site": "same-origin",
                },
            )
            self.assertEqual(r_ok.status, 201)
            sid = (await r_ok.json())["id"]

            # DELETE without X-Gateway-Request is also blocked.
            r_del_block = await raw_client.delete(f"/api/sessions/{sid}")
            self.assertEqual(r_del_block.status, 403)
        finally:
            await raw_client.close()

    async def test_kubectl_ate_run_kills_and_reaps_proc_on_cancel(self) -> None:
        ctrl = gw.KubectlAteController(self.config)
        killed = False
        waited = False
        entered = asyncio.Event()

        class _HangingProc:
            returncode: int | None = None

            async def communicate(self) -> tuple[bytes, bytes]:
                entered.set()
                await asyncio.sleep(60.0)
                return (b"", b"")

            def kill(self) -> None:
                nonlocal killed
                killed = True
                self.returncode = -9

            async def wait(self) -> int:
                nonlocal waited
                waited = True
                return -9

        with mock.patch.object(asyncio, "create_subprocess_exec", return_value=_HangingProc()):
            task = asyncio.create_task(ctrl.list_actors())
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertTrue(killed)
        self.assertTrue(waited)

    async def test_wake_poller_only_starts_when_was_suspended(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]
        actor = sess["actor_name"]

        self.gateway.wake_poll_interval_seconds = 0.01
        self.router.sse_chunks = [
            b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        self.router.response_delay_seconds = 0.05

        get_actor_calls: list[str] = []
        orig_get_actor = self.controller.get_actor

        async def _spy_get_actor(name: str) -> gw.ActorInfo | None:
            get_actor_calls.append(name)
            return await orig_get_actor(name)

        self.controller.get_actor = _spy_get_actor  # type: ignore[method-assign]

        # Turn 1: actor is SUSPENDED -> wake poller runs.
        async with self.client.post(
            f"/api/sessions/{sid}/messages",
            json={"content": "Wake turn", "stream": True},
        ) as resp1:
            self.assertEqual(resp1.status, 200)
            await resp1.read()
        self.assertGreaterEqual(len(get_actor_calls), 1)

        # Turn 2: actor is RUNNING -> wake poller must NOT start.
        get_actor_calls.clear()
        async with self.client.post(
            f"/api/sessions/{sid}/messages",
            json={"content": "Running turn", "stream": True},
        ) as resp2:
            self.assertEqual(resp2.status, 200)
            await resp2.read()
        self.assertEqual(get_actor_calls, [])
        self.assertEqual(self.gateway.get_cached_actor_info(actor).state, gw.ACTOR_STATE_RUNNING)

    async def test_refresh_actor_states_mutation_timestamp_and_ttl_coalescing(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]
        actor = sess["actor_name"]
        self.controller.mark_running(actor)
        self.gateway.set_cached_actor_state(actor, gw.ACTOR_STATE_RUNNING)

        # Start slow list_actors() returning stale RUNNING, then suspend during poll.
        poll_started = asyncio.Event()
        release_poll = asyncio.Event()
        list_calls = 0

        async def _slow_list_actors() -> dict[str, gw.ActorInfo]:
            nonlocal list_calls
            list_calls += 1
            poll_started.set()
            await release_poll.wait()
            return {
                actor: gw.ActorInfo(
                    name=actor, state=gw.ACTOR_STATE_RUNNING, worker_pod="w-0"
                )
            }

        self.controller.list_actors = _slow_list_actors  # type: ignore[method-assign]
        t_poll1 = asyncio.create_task(self.gateway.refresh_actor_states(allow_stale=False))
        t_poll2 = asyncio.create_task(self.gateway.refresh_actor_states(allow_stale=False))
        await poll_started.wait()

        # Suspend while the poll is in flight.
        self.gateway.set_cached_actor_state(actor, gw.ACTOR_STATE_SUSPENDED)
        release_poll.set()
        res1, res2 = await asyncio.gather(t_poll1, t_poll2)
        # Concurrent calls coalesced into one list_actors invocation.
        self.assertEqual(list_calls, 1)
        self.assertEqual(res1[actor].state, gw.ACTOR_STATE_SUSPENDED)
        self.assertEqual(res2[actor].state, gw.ACTOR_STATE_SUSPENDED)
        self.assertEqual(self.gateway.get_cached_actor_info(actor).state, gw.ACTOR_STATE_SUSPENDED)

        # Now delete during an in-flight poll -> deleted actor must NOT reappear in cache.
        poll_started.clear()
        release_poll.clear()
        t_del_poll = asyncio.create_task(self.gateway.refresh_actor_states(allow_stale=False))
        await poll_started.wait()
        await self.client.delete(f"/api/sessions/{sid}")
        release_poll.set()
        res_del = await t_del_poll
        self.assertNotIn(actor, res_del)
        self.assertIsNone(self.gateway.get_cached_actor_info(actor))

        # Telemetry queries SQLite list_sessions() only once and uses 2.5s TTL cache.
        list_sessions_calls = 0
        orig_list_sessions = self.gateway.store.list_sessions

        def _spy_list_sessions() -> list[dict[str, Any]]:
            nonlocal list_sessions_calls
            list_sessions_calls += 1
            return orig_list_sessions()

        self.gateway.store.list_sessions = _spy_list_sessions  # type: ignore[method-assign]
        list_calls = 0
        release_poll.set()
        self.clock.advance(3.0)
        await self.client.get("/api/telemetry")
        self.assertEqual(list_sessions_calls, 1)
        self.assertEqual(list_calls, 1)
        await self.client.get("/api/telemetry")
        self.assertEqual(list_calls, 1)  # served from 2.5s TTL cache
        self.clock.advance(3.0)
        await self.client.get("/api/telemetry")
        self.assertEqual(list_calls, 2)

    async def test_create_session_rollback_on_cancel_and_db_error(self) -> None:
        # Case 1: CancelledError during apply_egress_policy rolls back created actor.
        gate = asyncio.Event()
        entered = asyncio.Event()

        async def _blocking_egress(actor_name: str, policy_path: str) -> None:
            entered.set()
            await gate.wait()

        self.controller.apply_egress_policy = _blocking_egress  # type: ignore[method-assign]
        req_task = asyncio.create_task(
            self.gateway.handle_create_session(mock.MagicMock(can_read_body=False))
        )
        await entered.wait()
        req_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await req_task
        self.assertEqual(self.controller.actors, {})
        self.assertIn("delete_actor", [c[0] for c in self.controller.calls])

        # Case 2: store.create_session failure rolls back egress policy and actor.
        self.controller.calls.clear()
        async def _ok_egress(actor_name: str, policy_path: str) -> None:
            self.controller.calls.append(("apply_egress_policy", (actor_name, policy_path)))
            self.controller.egress_policies[actor_name] = policy_path

        self.controller.apply_egress_policy = _ok_egress  # type: ignore[method-assign]
        with mock.patch.object(
            self.gateway.store,
            "create_session",
            side_effect=RuntimeError("disk full"),
        ):
            r_err = await self.client.post("/api/sessions", json={})
        self.assertEqual(r_err.status, 500)
        self.assertEqual(self.controller.actors, {})
        self.assertEqual(self.controller.egress_policies, {})
        self.assertEqual(
            [c[0] for c in self.controller.calls],
            ["create_actor", "apply_egress_policy", "delete_egress_policy", "delete_actor"],
        )

    async def test_message_handlers_use_template_model_name_with_config_fallback(self) -> None:
        self.controller.templates = [
            gw.ActorTemplateInfo(
                name="hermes-interactive",
                ready=True,
                model_name="",
            ),
            gw.ActorTemplateInfo(
                name="opencode-custom",
                ready=True,
                model_name="zai-org/GLM-4.7-FP8",
            ),
        ]
        s_custom = await (
            await self.client.post("/api/sessions", json={"actor_template": "opencode-custom"})
        ).json()
        s_default = await (
            await self.client.post("/api/sessions", json={"actor_template": "hermes-interactive"})
        ).json()

        # Non-streaming + streaming on custom template send template model_name.
        r1 = await self.client.post(
            f"/api/sessions/{s_custom['id']}/messages", json={"content": "non-stream"}
        )
        self.assertEqual(r1.status, 200)
        self.assertEqual(self.router.requests[-1]["body"]["model"], "zai-org/GLM-4.7-FP8")

        self.router.sse_chunks = [
            b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        async with self.client.post(
            f"/api/sessions/{s_custom['id']}/messages",
            json={"content": "stream", "stream": True},
        ) as r2:
            self.assertEqual(r2.status, 200)
            await r2.read()
        self.assertEqual(self.router.requests[-1]["body"]["model"], "zai-org/GLM-4.7-FP8")

        # Template omitting model_name falls back to config.model_name.
        self.router.sse_chunks = None
        r3 = await self.client.post(
            f"/api/sessions/{s_default['id']}/messages", json={"content": "fallback"}
        )
        self.assertEqual(r3.status, 200)
        self.assertEqual(self.router.requests[-1]["body"]["model"], "Qwen/Qwen3-32B")

    async def test_tool_events_without_call_id_match_active_and_respect_max_limit(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]

        # Running + completed without toolCallId must match the active call, not create tool-2.
        chunks = [
            (
                "event: hermes.tool.progress\n"
                'data: {"tool":"terminal","label":"ls -la","status":"running"}\n\n'
            ).encode("utf-8"),
            (
                "event: hermes.tool.progress\n"
                'data: {"tool":"terminal","status":"completed","duration_ms":12.5}\n\n'
            ).encode("utf-8"),
            b'data: {"choices":[{"delta":{"content":"Done"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        self.router.sse_chunks = chunks
        async with self.client.post(
            f"/api/sessions/{sid}/messages",
            json={"content": "run tool", "stream": True},
        ) as resp:
            raw_sse = (await resp.read()).decode("utf-8")
        events = SessionGatewayIntegrationTests._parse_sse_events(raw_sse)
        phases = [p.get("phase") for evt, p in events if evt == "turn.status"]
        self.assertIn("tool_running", phases)
        self.assertIn("thinking", phases)
        done_ev = next(p for evt, p in events if evt == "turn.done")
        persisted_tools = done_ev["trace"]["tool_events"]
        self.assertEqual(len(persisted_tools), 1)
        self.assertEqual(persisted_tools[0]["toolCallId"], "tool-1")
        self.assertEqual(persisted_tools[0]["status"], "completed")

        # >64 distinct tool events must stop inserting new call IDs once capped at 64.
        many_chunks: list[bytes] = []
        for idx in range(70):
            many_chunks.append(
                (
                    "event: agent.tool.progress\n"
                    f'data: {{"tool":"terminal","toolCallId":"cid-{idx}","status":"running"}}\n\n'
                ).encode("utf-8")
            )
            many_chunks.append(
                (
                    "event: agent.tool.progress\n"
                    f'data: {{"tool":"terminal","toolCallId":"cid-{idx}","status":"completed"}}\n\n'
                ).encode("utf-8")
            )
        many_chunks.append(b'data: {"choices":[{"delta":{"content":"capped"}}]}\n\n')
        many_chunks.append(b"data: [DONE]\n\n")
        self.router.sse_chunks = many_chunks
        async with self.client.post(
            f"/api/sessions/{sid}/messages",
            json={"content": "many tools", "stream": True},
        ) as resp2:
            raw_sse2 = (await resp2.read()).decode("utf-8")
        events2 = SessionGatewayIntegrationTests._parse_sse_events(raw_sse2)
        tool_prog_ids = {
            p["toolCallId"] for evt, p in events2 if evt == "tool.progress"
        }
        self.assertEqual(len(tool_prog_ids), gw._MAX_TOOL_EVENTS)
        done_ev2 = next(p for evt, p in events2 if evt == "turn.done")
        self.assertEqual(len(done_ev2["trace"]["tool_events"]), gw._MAX_TOOL_EVENTS)

    async def test_string_sse_error_and_post_wake_failure_sets_unknown_state(self) -> None:
        sess = await (await self.client.post("/api/sessions", json={})).json()
        sid = sess["id"]
        actor = sess["actor_name"]

        # Non-streaming post-wake 502 must set ACTOR_STATE_UNKNOWN, not SUSPENDED/RESUMING.
        self.router.scripted_responses = [(502, "bad gateway")]
        r_fail = await self.client.post(
            f"/api/sessions/{sid}/messages", json={"content": "wake fail"}
        )
        self.assertEqual(r_fail.status, 502)
        self.assertEqual(self.gateway.get_inflight(actor), 0)
        self.assertEqual(self.gateway.get_cached_actor_info(actor).state, gw.ACTOR_STATE_UNKNOWN)
        self.assertEqual(self.gateway.store.get_session(sid)["last_state"], gw.ACTOR_STATE_UNKNOWN)

        # Streaming post-wake 502 must also set ACTOR_STATE_UNKNOWN.
        self.router.scripted_responses = [(502, "bad gateway stream")]
        async with self.client.post(
            f"/api/sessions/{sid}/messages", json={"content": "wake fail stream", "stream": True}
        ) as r_sfail:
            raw_sfail = (await r_sfail.read()).decode("utf-8")
        self.assertIn("turn.error", raw_sfail)
        self.assertEqual(self.gateway.get_cached_actor_info(actor).state, gw.ACTOR_STATE_UNKNOWN)
        self.assertEqual(self.gateway.store.get_session(sid)["last_state"], gw.ACTOR_STATE_UNKNOWN)

        # Unnamed SSE chunk with string "error" raises turn.error without persisting empty reply.
        self.router.scripted_responses = []
        self.router.sse_chunks = [b'data: {"error":"string upstream failure"}\n\n']
        async with self.client.post(
            f"/api/sessions/{sid}/messages", json={"content": "string error", "stream": True}
        ) as r_str_err:
            raw_str_err = (await r_str_err.read()).decode("utf-8")
        evs = SessionGatewayIntegrationTests._parse_sse_events(raw_str_err)
        self.assertEqual(evs[-1][0], "turn.error")
        self.assertIn("string upstream failure", evs[-1][1]["error"])
        hist = await (await self.client.get(f"/api/sessions/{sid}")).json()
        self.assertTrue(all(m["role"] == "user" for m in hist["messages"]))

    async def test_scrape_in_cluster_discovery_tls_and_stat_key_caching(self) -> None:
        cert_dir = self.tmp_path / "k8s-certs"
        cert_dir.mkdir()
        key_path = cert_dir / "k8s.key"
        cert_path = cert_dir / "k8s.crt"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-keyout",
                str(key_path),
                "-out",
                str(cert_path),
                "-days",
                "1",
                "-nodes",
                "-subj",
                "/CN=127.0.0.1",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ca_bytes = cert_path.read_bytes()
        bundle_bytes = ca_bytes + key_path.read_bytes()
        ca_file = cert_dir / "ca.crt"
        ca_file.write_bytes(ca_bytes)
        bundle_file = cert_dir / "server.pem"
        bundle_file.write_bytes(bundle_bytes)
        token_file = cert_dir / "token"
        token_file.write_text("k8s-token-v1", encoding="utf-8")

        seen_tokens: list[str] = []

        async def _k8s_pods(req: web.Request) -> web.Response:
            seen_tokens.append(req.headers.get("Authorization", ""))
            return web.json_response(
                {
                    "items": [
                        {"metadata": {"name": "vllm-decode-0"}, "status": {"phase": "Running"}},
                        {"metadata": {"name": "vllm-pending"}, "status": {"phase": "Pending"}},
                    ]
                }
            )

        async def _k8s_pod_metrics(req: web.Request) -> web.Response:
            seen_tokens.append(req.headers.get("Authorization", ""))
            return web.Response(
                text=(
                    "vllm:prefix_cache_hits_total 90\n"
                    "vllm:prefix_cache_queries_total 100\n"
                    "vllm:kv_offload_write_bytes_total 4096\n"
                )
            )

        k8s_app = web.Application()
        k8s_app.router.add_get("/api/v1/namespaces/llm-d-agent-substrate/pods", _k8s_pods)
        k8s_app.router.add_get(
            "/api/v1/namespaces/llm-d-agent-substrate/pods/vllm-decode-0:8000/proxy/metrics",
            _k8s_pod_metrics,
        )
        srv_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        srv_ssl.load_cert_chain(certfile=str(bundle_file))
        k8s_srv = TestServer(k8s_app, host="127.0.0.1")
        await k8s_srv.start_server(ssl=srv_ssl)

        fake_clock = FakeClock(100.0)
        scraper = gw.VLLMTelemetryScraper(
            self.config, cache_ttl_seconds=2.5, clock=fake_clock
        )
        scraper.SA_TOKEN_PATH = str(token_file)
        scraper.SA_CA_PATH = str(ca_file)
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "KUBERNETES_SERVICE_HOST": "127.0.0.1",
                    "KUBERNETES_SERVICE_PORT": str(k8s_srv.port),
                },
            ):
                # Coalesce concurrent scrape() calls behind TTL cache.
                s1, s2 = await asyncio.gather(
                    scraper.scrape(self.gateway.http_client),
                    scraper.scrape(self.gateway.http_client),
                )
                self.assertEqual(s1.pods_scraped, 1)
                self.assertEqual(s1.pod_names, ["vllm-decode-0"])
                self.assertAlmostEqual(s1.prefix_cache_hit_rate or 0.0, 0.9)
                self.assertAlmostEqual(s1.kv_offload_gpu_to_cpu_bytes, 4096.0)
                self.assertEqual(s2.pods_scraped, 1)
                self.assertEqual(seen_tokens, ["Bearer k8s-token-v1", "Bearer k8s-token-v1"])

                ctx_before = scraper._cached_ssl_ctx
                # Advance past 2.5s TTL with unchanged token/CA -> reuses SSLContext.
                fake_clock.advance(3.0)
                await scraper.scrape(self.gateway.http_client)
                self.assertIs(scraper._cached_ssl_ctx, ctx_before)
                self.assertEqual(len(seen_tokens), 4)

                # Rotate token -> stat-key invalidates and sends new token.
                staged_tok = cert_dir / "token.new"
                staged_tok.write_text("k8s-token-v2", encoding="utf-8")
                os.replace(staged_tok, token_file)
                fake_clock.advance(3.0)
                await scraper.scrape(self.gateway.http_client)
                self.assertEqual(seen_tokens[-1], "Bearer k8s-token-v2")
        finally:
            await k8s_srv.close()


if __name__ == "__main__":
    unittest.main()
