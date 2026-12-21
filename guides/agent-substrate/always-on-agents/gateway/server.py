#!/usr/bin/env python3
"""Session Gateway + Zero-Wake Web UI server entrypoint.

Architecture (Dual-Plane Zero-Wake Design):
  - Control/History Plane (SQLite + read-only `kubectl ate get actors`):
    Serves session lists, full chat transcripts (`GET /api/sessions/{id}`), and
    dual-plane telemetry (`GET /api/telemetry`) directly from local SQLite and
    read-only Substrate/vLLM polls without ever touching `atenet-router` or
    waking a suspended actor.
  - Data Plane (`POST /api/sessions/{id}/messages` -> `atenet-router` mTLS):
    Forwards user turns over SPIFFE mTLS (`credential-bundle.pem` +
    `router-ca.pem`) with `ate-target-actor`, `Authorization: Bearer`,
    `SESSION_ID_HEADER` (default `X-Session-Id`), and
    `x-llm-d-inference-objective`. Agent Substrate lazily resumes the actor
    from its MEMORY snapshot on the first turn after suspension, and
    `IdleSuspender` re-suspends idle actors once `inflight == 0` for
    `IDLE_TIMEOUT_SECONDS`.
"""

from __future__ import annotations

import logging
import os

from aiohttp import web

from session_gateway import (  # noqa: F401
    ACTOR_STATE_CRASHED,
    ACTOR_STATE_DELETING,
    ACTOR_STATE_RESUMING,
    ACTOR_STATE_REVERTING,
    ACTOR_STATE_RUNNING,
    ACTOR_STATE_SUSPENDED,
    ACTOR_STATE_SUSPENDING,
    ACTOR_STATE_UNKNOWN,
    ActorInfo,
    ActorTemplateInfo,
    GATEWAY_KEY,
    GatewayConfig,
    GatewayValidationError,
    IdleSuspender,
    KubectlAteController,
    RouterTLSProvider,
    SessionGateway,
    SessionStore,
    SubstrateCommandError,
    SubstrateController,
    VLLMMetricsSnapshot,
    VLLMTelemetryScraper,
    _MAX_TOOL_EVENTS,
    _SSEFrameParser,
    _SUSPENDED_LIKE_STATES,
    aggregate_vllm_metrics,
    create_app,
    csrf_middleware,
    deserialize_tool_events,
    extract_assistant_reply,
    parse_actor_templates_json,
    parse_kubectl_ate_actors_json,
    parse_turn_trace_header,
    parse_vllm_prometheus_metrics,
    sanitize_tool_event,
    security_headers_middleware,
    serialize_tool_events,
)

LOGGER = logging.getLogger("session-gateway")


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = GatewayConfig.from_env()
    app = create_app(config)
    LOGGER.info(
        "Starting Session Gateway on %s:%d (atespace=%s, template=%s, idle_timeout=%ss)",
        config.host,
        config.port,
        config.atespace,
        config.actor_template,
        config.idle_timeout_seconds,
    )
    web.run_app(app, host=config.host, port=config.port, access_log=None)


if __name__ == "__main__":
    main()
