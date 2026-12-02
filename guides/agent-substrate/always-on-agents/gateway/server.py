#!/usr/bin/env python3
"""Session Gateway + Zero-Wake Web UI server for Agent Substrate interactive agents.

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
    `x-llm-d-inference-objective`. Agent Substrate
    lazily resumes the actor from its MEMORY snapshot on the first turn after
    suspension, and `IdleSuspender` re-suspends idle actors once `inflight == 0`
    for `IDLE_TIMEOUT_SECONDS`.

TODO(security): In this reference guide deployment, operator access is scoped
via `kubectl port-forward` or an authenticated cluster ingress. Production
multi-tenant deployments should front this gateway with OIDC/OAuth2
authentication, per-user session ownership checks, and API rate limiting.
"""

from __future__ import annotations

import abc
import asyncio
from dataclasses import dataclass, field
import json
import logging
import math
import os
import pathlib
import re
import secrets
import sqlite3
import ssl
import time
from typing import Any
import urllib.parse

import aiohttp
from aiohttp import web

LOGGER = logging.getLogger("session-gateway")

# Strict boundary allowlists (`principle-boundary-discipline`).
_SESSION_ID_RE = re.compile(r"^sess-[0-9a-f]{8}$")
_ACTOR_NAME_RE = re.compile(r"^agent-[0-9a-f]{8}$")
_K8S_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_HEADER_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_MAX_MESSAGE_CHARS = 131072
_MAX_TITLE_CHARS = 200
_MAX_TURN_TRACE_BYTES = 65536
_MAX_TOOL_EVENTS = 64
_MAX_TOOL_EVENTS_JSON_BYTES = 16384

ACTOR_STATE_SUSPENDED = "ACTOR_STATE_SUSPENDED"
ACTOR_STATE_RESUMING = "ACTOR_STATE_RESUMING"
ACTOR_STATE_RUNNING = "ACTOR_STATE_RUNNING"
ACTOR_STATE_SUSPENDING = "ACTOR_STATE_SUSPENDING"
ACTOR_STATE_CRASHED = "ACTOR_STATE_CRASHED"
ACTOR_STATE_DELETING = "ACTOR_STATE_DELETING"
ACTOR_STATE_REVERTING = "ACTOR_STATE_REVERTING"
ACTOR_STATE_UNKNOWN = "ACTOR_STATE_UNKNOWN"

_SUSPENDED_LIKE_STATES = frozenset(
    {ACTOR_STATE_SUSPENDED, ACTOR_STATE_SUSPENDING, ACTOR_STATE_UNKNOWN, ""}
)

# Prometheus exposition line parser:
#   metric_name{label="val",...} 123.45 [optional_timestamp]
#   metric_name 123.45 [optional_timestamp]
_PROM_LINE_RE = re.compile(
    r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)"
    r"(?:\{(?P<labels>[^}]*)\})?"
    r"\s+(?P<value>[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|[+-]?Inf|NaN)"
    r"(?:\s+\d+)?\s*$"
)
_PROM_LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"')

_STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"


class GatewayValidationError(ValueError):
    """Raised when untrusted input fails boundary validation."""


class SubstrateCommandError(RuntimeError):
    """Raised when a `kubectl ate` lifecycle operation fails."""


class _UpstreamStreamError(RuntimeError):
    """Raised when an upstream SSE stream emits an error frame."""

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail


@dataclass(frozen=True)
class GatewayConfig:
    port: int = 8080
    host: str = "0.0.0.0"
    db_path: str = "/var/lib/session-gateway/sessions.db"
    atenet_addr: str = "atenet-router.ate-system.svc:443"
    router_cert_dir: str = "/run/router-client"
    atespace: str = "agent-hermes-interactive"
    actor_template: str = "hermes-interactive"
    actor_templates: tuple[str, ...] = ()
    egress_policy_path: str = "/etc/session-gateway/egress-policy.yaml"
    hermes_key_file: str = "/var/run/secrets/hermes/HERMES_API_KEY"
    hermes_api_key: str = ""
    model_name: str = "Qwen/Qwen3-32B"
    inference_objective: str = "premium-traffic"
    session_id_header: str = "X-Session-Id"
    idle_timeout_seconds: float = 60.0
    idle_poll_interval_seconds: float = 5.0
    router_timeout_seconds: float = 600.0
    wake_retry_attempts: int = 3
    wake_retry_delay_seconds: float = 2.0
    llmd_namespace: str = "llm-d-agent-substrate"
    llmd_guide_label: str = "agent-substrate"
    vllm_metrics_urls: tuple[str, ...] = ()
    ate_api_endpoint: str = ""
    ate_token_file: str = "/var/run/ate/token"

    def __post_init__(self) -> None:
        if not (1 <= self.port <= 65535):
            raise GatewayValidationError(f"PORT must be in 1..65535, got {self.port}")
        if not _K8S_NAME_RE.fullmatch(self.atespace):
            raise GatewayValidationError(f"Invalid ATESPACE: {self.atespace!r}")
        if not _K8S_NAME_RE.fullmatch(self.actor_template):
            raise GatewayValidationError(
                f"Invalid ACTOR_TEMPLATE: {self.actor_template!r}"
            )
        if self.actor_templates:
            deduped: list[str] = []
            seen: set[str] = set()
            for raw_tpl in self.actor_templates:
                tpl = str(raw_tpl).strip()
                if not tpl or not _K8S_NAME_RE.fullmatch(tpl):
                    raise GatewayValidationError(
                        f"Invalid ACTOR_TEMPLATES entry: {raw_tpl!r}"
                    )
                if tpl not in seen:
                    seen.add(tpl)
                    deduped.append(tpl)
            if self.actor_template not in seen:
                deduped.insert(0, self.actor_template)
            object.__setattr__(self, "actor_templates", tuple(deduped))
        if not _HEADER_TOKEN_RE.fullmatch(self.inference_objective):
            raise GatewayValidationError(
                f"Invalid INFERENCE_OBJECTIVE: {self.inference_objective!r}"
            )
        if not _HEADER_TOKEN_RE.fullmatch(self.session_id_header) or ":" in self.session_id_header:
            raise GatewayValidationError(
                f"Invalid SESSION_ID_HEADER: {self.session_id_header!r}"
            )
        if self.idle_timeout_seconds <= 0:
            raise GatewayValidationError("IDLE_TIMEOUT_SECONDS must be > 0")
        if self.idle_poll_interval_seconds <= 0:
            raise GatewayValidationError("IDLE_POLL_INTERVAL_SECONDS must be > 0")
        if self.router_timeout_seconds <= 0:
            raise GatewayValidationError("ROUTER_TIMEOUT_SECONDS must be > 0")
        if self.wake_retry_attempts < 1:
            raise GatewayValidationError("WAKE_RETRY_ATTEMPTS must be >= 1")
        if self.wake_retry_delay_seconds < 0:
            raise GatewayValidationError("WAKE_RETRY_DELAY_SECONDS must be >= 0")
        if not self.atenet_addr.strip():
            raise GatewayValidationError("ATENET_ADDR must not be empty")

    @property
    def router_base_url(self) -> str:
        raw = self.atenet_addr.strip().rstrip("/")
        if raw.startswith("http://") or raw.startswith("https://"):
            return raw
        return f"https://{raw}"

    def resolve_hermes_api_key(self) -> str:
        """Resolve HERMES_API_KEY from env or mounted secret file; never fallback."""
        env_key = self.hermes_api_key.strip()
        if env_key:
            return env_key
        key_path = pathlib.Path(self.hermes_key_file)
        if key_path.is_file():
            file_key = key_path.read_text(encoding="utf-8").strip()
            if file_key:
                return file_key
        raise RuntimeError(
            "HERMES_API_KEY is not configured (set HERMES_API_KEY or mount HERMES_KEY_FILE)"
        )

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "GatewayConfig":
        src = os.environ if env is None else env

        def _parse_int(key: str, default: int) -> int:
            raw = src.get(key, "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise GatewayValidationError(f"{key} must be an integer, got {raw!r}") from exc

        def _parse_float(key: str, default: float) -> float:
            raw = src.get(key, "").strip()
            if not raw:
                return default
            try:
                val = float(raw)
            except ValueError as exc:
                raise GatewayValidationError(f"{key} must be a number, got {raw!r}") from exc
            if not math.isfinite(val):
                raise GatewayValidationError(f"{key} must be finite, got {raw!r}")
            return val

        raw_urls = src.get("VLLM_METRICS_URLS", "").strip()
        metrics_urls = tuple(
            u.strip() for u in raw_urls.split(",") if u.strip()
        )
        for url in metrics_urls:
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise GatewayValidationError(f"Invalid VLLM_METRICS_URLS entry: {url!r}")

        raw_templates = src.get("ACTOR_TEMPLATES", "").strip()
        actor_templates = tuple(
            t.strip() for t in raw_templates.split(",") if t.strip()
        )
        for tpl in actor_templates:
            if not _K8S_NAME_RE.fullmatch(tpl):
                raise GatewayValidationError(f"Invalid ACTOR_TEMPLATES entry: {tpl!r}")

        return cls(
            port=_parse_int("PORT", 8080),
            host=src.get("HOST", "0.0.0.0").strip() or "0.0.0.0",
            db_path=src.get("DB_PATH", "/var/lib/session-gateway/sessions.db").strip()
            or "/var/lib/session-gateway/sessions.db",
            atenet_addr=src.get("ATENET_ADDR", "atenet-router.ate-system.svc:443").strip()
            or "atenet-router.ate-system.svc:443",
            router_cert_dir=src.get("ROUTER_CERT_DIR", "/run/router-client").strip()
            or "/run/router-client",
            atespace=src.get("ATESPACE", "agent-hermes-interactive").strip()
            or "agent-hermes-interactive",
            actor_template=src.get("ACTOR_TEMPLATE", "hermes-interactive").strip()
            or "hermes-interactive",
            actor_templates=actor_templates,
            egress_policy_path=(
                src["EGRESS_POLICY_PATH"].strip()
                if "EGRESS_POLICY_PATH" in src
                else "/etc/session-gateway/egress-policy.yaml"
            ),
            hermes_key_file=src.get(
                "HERMES_KEY_FILE", "/var/run/secrets/hermes/HERMES_API_KEY"
            ).strip()
            or "/var/run/secrets/hermes/HERMES_API_KEY",
            hermes_api_key=src.get("HERMES_API_KEY", "").strip(),
            model_name=src.get("MODEL_NAME", "Qwen/Qwen3-32B").strip()
            or "Qwen/Qwen3-32B",
            inference_objective=src.get("INFERENCE_OBJECTIVE", "premium-traffic").strip()
            or "premium-traffic",
            session_id_header=src.get("SESSION_ID_HEADER", "X-Session-Id").strip()
            or "X-Session-Id",
            idle_timeout_seconds=_parse_float("IDLE_TIMEOUT_SECONDS", 60.0),
            idle_poll_interval_seconds=_parse_float("IDLE_POLL_INTERVAL_SECONDS", 5.0),
            router_timeout_seconds=_parse_float("ROUTER_TIMEOUT_SECONDS", 600.0),
            wake_retry_attempts=_parse_int("WAKE_RETRY_ATTEMPTS", 3),
            wake_retry_delay_seconds=_parse_float("WAKE_RETRY_DELAY_SECONDS", 2.0),
            llmd_namespace=src.get("LLMD_NAMESPACE", "llm-d-agent-substrate").strip()
            or "llm-d-agent-substrate",
            llmd_guide_label=src.get("LLMD_GUIDE_LABEL", "agent-substrate").strip()
            or "agent-substrate",
            vllm_metrics_urls=metrics_urls,
            ate_api_endpoint=src.get("ATE_API_ENDPOINT", "").strip(),
            ate_token_file=src.get("ATE_TOKEN_FILE", "/var/run/ate/token").strip(),
        )


@dataclass(frozen=True)
class ActorInfo:
    name: str
    state: str
    worker_pod: str = ""
    worker: str = ""
    node: str = ""
    version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "state": self.state,
            "worker_pod": self.worker_pod,
            "worker": self.worker or self.worker_pod,
            "node": self.node,
            "version": self.version,
        }


@dataclass(frozen=True)
class ActorTemplateInfo:
    name: str
    ready: bool
    error: str = ""
    image_name: str = ""
    model_name: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ready": self.ready,
            "error": self.error,
            "image_name": self.image_name,
            "model_name": self.model_name,
        }


@dataclass(frozen=True)
class VLLMMetricsSnapshot:
    prefix_cache_hits_total: float = 0.0
    prefix_cache_queries_total: float = 0.0
    prefix_cache_hit_rate: float | None = None
    kv_offload_cpu_to_gpu_bytes: float = 0.0
    kv_offload_gpu_to_cpu_bytes: float = 0.0
    kv_offload_total_bytes: float = 0.0
    kv_offload_series: dict[str, float] = field(default_factory=dict)
    num_requests_running: float | None = None
    num_requests_waiting: float | None = None
    avg_e2e_ms: float | None = None
    avg_ttft_ms: float | None = None
    pods_scraped: int = 0
    pod_names: list[str] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        hit_pct = (
            round(self.prefix_cache_hit_rate * 100.0, 2)
            if self.prefix_cache_hit_rate is not None
            else None
        )
        return {
            "prefix_cache_hits_total": self.prefix_cache_hits_total,
            "prefix_cache_queries_total": self.prefix_cache_queries_total,
            "prefix_cache_hit_rate": self.prefix_cache_hit_rate,
            "prefix_cache_hit_pct": hit_pct,
            "kv_offload_cpu_to_gpu_bytes": self.kv_offload_cpu_to_gpu_bytes,
            "kv_offload_gpu_to_cpu_bytes": self.kv_offload_gpu_to_cpu_bytes,
            "kv_offload_total_bytes": self.kv_offload_total_bytes,
            "kv_offload_series": dict(self.kv_offload_series),
            "num_requests_running": self.num_requests_running,
            "num_requests_waiting": self.num_requests_waiting,
            "avg_e2e_ms": self.avg_e2e_ms,
            "avg_ttft_ms": self.avg_ttft_ms,
            "pods_scraped": self.pods_scraped,
            "pod_names": list(self.pod_names),
            "error": self.error,
        }


def parse_vllm_prometheus_metrics(text: str) -> VLLMMetricsSnapshot:
    """Parse Prometheus exposition text from one vLLM pod into typed counters."""
    return aggregate_vllm_metrics([("pod", text)])


def aggregate_vllm_metrics(
    pod_payloads: list[tuple[str, str]],
    *,
    error: str | None = None,
) -> VLLMMetricsSnapshot:
    """Aggregate vLLM prefix-cache, KV-offload, queue, and latency counters."""
    hits = 0.0
    queries = 0.0
    cpu_to_gpu = 0.0
    gpu_to_cpu = 0.0
    offload_total = 0.0
    offload_series: dict[str, float] = {}
    reqs_running = 0.0
    has_reqs_running = False
    reqs_waiting = 0.0
    has_reqs_waiting = False
    e2e_sum = 0.0
    e2e_count = 0.0
    ttft_sum = 0.0
    ttft_count = 0.0
    pod_names: list[str] = []

    for pod_name, text in pod_payloads:
        pod_names.append(pod_name)
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            match = _PROM_LINE_RE.match(line)
            if not match:
                continue
            name = match.group("name")
            labels_raw = match.group("labels") or ""
            try:
                value = float(match.group("value"))
            except ValueError:
                continue
            if not math.isfinite(value):
                continue

            if name == "vllm:prefix_cache_hits_total":
                hits += value
            elif name == "vllm:prefix_cache_queries_total":
                queries += value
            elif name == "vllm:num_requests_running":
                reqs_running += value
                has_reqs_running = True
            elif name == "vllm:num_requests_waiting":
                reqs_waiting += value
                has_reqs_waiting = True
            elif name == "vllm:e2e_request_latency_seconds_sum":
                e2e_sum += value
            elif name == "vllm:e2e_request_latency_seconds_count":
                e2e_count += value
            elif name == "vllm:time_to_first_token_seconds_sum":
                ttft_sum += value
            elif name == "vllm:time_to_first_token_seconds_count":
                ttft_count += value
            elif name.startswith("vllm:kv_offload_") and name.endswith("_bytes_total"):
                labels = {k: v for k, v in _PROM_LABEL_RE.findall(labels_raw)}
                transfer = labels.get("transfer_type", "")
                series_key = f"{name}{{{transfer}}}" if transfer else name
                offload_series[series_key] = offload_series.get(series_key, 0.0) + value
                offload_total += value

                lower_name = name.lower()
                lower_transfer = transfer.lower()
                if lower_transfer == "cpu_to_gpu" or (
                    not transfer
                    and any(tok in lower_name for tok in ("cpu_to_gpu", "read", "load"))
                ):
                    cpu_to_gpu += value
                elif lower_transfer == "gpu_to_cpu" or (
                    not transfer
                    and any(tok in lower_name for tok in ("gpu_to_cpu", "write", "store"))
                ):
                    gpu_to_cpu += value

    hit_rate = (hits / queries) if queries > 0.0 else None
    avg_e2e_ms = round((e2e_sum / e2e_count) * 1000.0, 2) if e2e_count > 0.0 else None
    avg_ttft_ms = round((ttft_sum / ttft_count) * 1000.0, 2) if ttft_count > 0.0 else None
    return VLLMMetricsSnapshot(
        prefix_cache_hits_total=hits,
        prefix_cache_queries_total=queries,
        prefix_cache_hit_rate=hit_rate,
        kv_offload_cpu_to_gpu_bytes=cpu_to_gpu,
        kv_offload_gpu_to_cpu_bytes=gpu_to_cpu,
        kv_offload_total_bytes=offload_total,
        kv_offload_series=offload_series,
        num_requests_running=reqs_running if has_reqs_running else None,
        num_requests_waiting=reqs_waiting if has_reqs_waiting else None,
        avg_e2e_ms=avg_e2e_ms,
        avg_ttft_ms=avg_ttft_ms,
        pods_scraped=len(pod_names),
        pod_names=pod_names,
        error=error,
    )


def parse_kubectl_ate_actors_json(raw_json: str) -> dict[str, ActorInfo]:
    """Parse `kubectl ate get actors -a <atespace> -o json` output (protojson)."""
    stripped = raw_json.strip()
    if not stripped:
        return {}
    data = json.loads(stripped)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        if "actors" in data or "items" in data:
            items = data.get("actors") or data.get("items") or []
        elif "metadata" in data or "status" in data:
            items = [data]
        else:
            items = []
    else:
        return {}

    actors: dict[str, ActorInfo] = {}
    for entry in items:
        if not isinstance(entry, dict):
            continue
        meta = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        status = entry.get("status") if isinstance(entry.get("status"), dict) else {}
        name = str(meta.get("name") or entry.get("name") or "").strip()
        if not name:
            continue
        state = str(
            status.get("state") or entry.get("state") or ACTOR_STATE_UNKNOWN
        ).strip()
        assignment = (
            status.get("workerAssignment")
            or status.get("worker_assignment")
            or {}
        )
        worker_pod = ""
        worker = ""
        node = ""
        if isinstance(assignment, dict):
            w_ns = str(
                assignment.get("workerNamespace")
                or assignment.get("worker_namespace")
                or ""
            ).strip()
            w_pod = str(
                assignment.get("workerPod") or assignment.get("worker_pod") or ""
            ).strip()
            if w_ns and w_pod:
                worker_pod = f"{w_ns}/{w_pod}"
            elif w_pod:
                worker_pod = w_pod
            node = str(
                assignment.get("nodeName")
                or assignment.get("node_name")
                or assignment.get("node")
                or ""
            ).strip()

        if not worker_pod:
            direct_pod = str(
                status.get("workerPod") or status.get("worker_pod") or ""
            ).strip()
            if direct_pod:
                worker_pod = direct_pod

        raw_worker = status.get("worker")
        if isinstance(raw_worker, str):
            worker = raw_worker.strip()
        elif isinstance(raw_worker, dict):
            worker = str(
                raw_worker.get("pod")
                or raw_worker.get("workerPod")
                or raw_worker.get("name")
                or ""
            ).strip()
            if not node:
                node = str(
                    raw_worker.get("node")
                    or raw_worker.get("nodeName")
                    or raw_worker.get("assignedNode")
                    or ""
                ).strip()

        if not worker and worker_pod:
            worker = worker_pod
        elif not worker_pod and worker:
            worker_pod = worker

        if not node:
            node = str(
                status.get("assignedNode")
                or status.get("assigned_node")
                or status.get("nodeName")
                or status.get("node_name")
                or status.get("node")
                or ""
            ).strip()

        raw_ver = meta.get("version", entry.get("version", 0))
        try:
            version = int(raw_ver)
        except (TypeError, ValueError):
            version = 0

        actors[name] = ActorInfo(
            name=name,
            state=state or ACTOR_STATE_UNKNOWN,
            worker_pod=worker_pod,
            worker=worker,
            node=node,
            version=version,
        )
    return actors


def _extract_short_image_name(raw_image: str) -> str:
    """Extract strictly the short image basename (strip registry prefix, tag, and digest)."""
    cleaned = raw_image.strip()
    if not cleaned:
        return ""
    without_digest = cleaned.split("@", 1)[0]
    basename = without_digest.rsplit("/", 1)[-1]
    return basename.split(":", 1)[0].strip()[:128]


def parse_actor_templates_json(raw: str) -> list[ActorTemplateInfo]:
    """Parse `kubectl ate get actor-templates -a <atespace> -o json` output safely.

    Never exposes `API_SERVER_KEY` or arbitrary container environment variables;
    extracts only template readiness, short image basename, and `MODEL_NAME`.
    """
    stripped = raw.strip()
    if not stripped:
        return []
    data = json.loads(stripped)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        if "actorTemplates" in data or "actor_templates" in data or "items" in data:
            items = (
                data.get("actorTemplates")
                or data.get("actor_templates")
                or data.get("items")
                or []
            )
        elif "metadata" in data or "status" in data:
            items = [data]
        else:
            items = []
    else:
        return []

    templates: list[ActorTemplateInfo] = []
    seen_names: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        name = str(meta.get("name") or "").strip()
        if not name or not _K8S_NAME_RE.fullmatch(name) or name in seen_names:
            continue
        seen_names.add(name)

        status = item.get("status") if isinstance(item.get("status"), dict) else {}
        golden = (
            status.get("goldenSnapshotStatus")
            if isinstance(status.get("goldenSnapshotStatus"), dict)
            else {}
        )
        raw_tag = golden.get("goldenTag")
        if isinstance(raw_tag, dict):
            tag_name = str(raw_tag.get("name") or "").strip()
        elif isinstance(raw_tag, str):
            tag_name = raw_tag.strip()
        else:
            tag_name = ""

        raw_err = golden.get("error")
        if raw_err is None or raw_err == "":
            raw_err = golden.get("errorMessage")
        if isinstance(raw_err, dict):
            err_msg = str(raw_err.get("message") or json.dumps(raw_err, separators=(",", ":")))
        else:
            err_msg = str(raw_err or "")
        error = err_msg.strip()[:200]
        ready = bool(tag_name) and not bool(error)

        containers = item.get("containers")
        if not isinstance(containers, list):
            spec = item.get("spec")
            containers = spec.get("containers") if isinstance(spec, dict) else None

        image_name = ""
        model_name = ""
        if isinstance(containers, list) and containers and isinstance(containers[0], dict):
            c0 = containers[0]
            raw_img = c0.get("image")
            if isinstance(raw_img, str):
                image_name = _extract_short_image_name(raw_img)
            env_list = c0.get("env")
            if isinstance(env_list, list):
                for env_item in env_list:
                    if not isinstance(env_item, dict):
                        continue
                    if env_item.get("name") == "MODEL_NAME":
                        val = env_item.get("value")
                        if isinstance(val, str):
                            model_name = val.strip()[:256]
                        break

        templates.append(
            ActorTemplateInfo(
                name=name,
                ready=ready,
                error=error,
                image_name=image_name,
                model_name=model_name,
            )
        )
    return templates


def _coerce_non_neg_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)) and math.isfinite(val) and val >= 0.0:
        return round(float(val), 2)
    return None


def _coerce_optional_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and math.isfinite(val):
        return int(val)
    return None


def _coerce_optional_str(val: Any, *, max_len: int = 256) -> str | None:
    if val is None:
        return None
    cleaned = str(val).strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


def parse_turn_trace_header(
    raw_header: str | None, *, max_bytes: int = _MAX_TURN_TRACE_BYTES
) -> dict[str, Any] | None:
    """Parse and validate `X-Agent-Turn-Trace` JSON header or SSE payload; returns None if absent/invalid."""
    if raw_header is None:
        return None
    stripped = raw_header.strip()
    if not stripped:
        return None
    if len(stripped.encode("utf-8")) > max_bytes:
        LOGGER.warning("Ignoring oversized turn trace payload (> %d bytes)", max_bytes)
        return None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        LOGGER.warning("Ignoring malformed X-Agent-Turn-Trace header")
        return None
    if not isinstance(parsed, dict):
        return None

    turn_server_ms = _coerce_non_neg_float(parsed.get("turn_server_ms"))
    if turn_server_ms is None:
        return None

    raw_calls = parsed.get("calls")
    normalized_calls: list[dict[str, Any]] = []
    if isinstance(raw_calls, list):
        for idx, item in enumerate(raw_calls[:32]):
            if not isinstance(item, dict):
                continue
            usage = item.get("usage") if isinstance(item.get("usage"), dict) else {}
            started_at = item.get("started_at")
            created_at = (
                float(started_at)
                if isinstance(started_at, (int, float))
                and not isinstance(started_at, bool)
                and math.isfinite(started_at)
                else None
            )
            normalized_calls.append(
                {
                    "call_index": idx,
                    "model": _coerce_optional_str(item.get("model")),
                    "target_host": _coerce_optional_str(item.get("target_host")),
                    "routed_endpoint": _coerce_optional_str(item.get("routed_endpoint")),
                    "request_id": _coerce_optional_str(item.get("request_id")),
                    "status_code": _coerce_optional_int(item.get("status_code")),
                    "finish_reason": _coerce_optional_str(item.get("finish_reason"), max_len=64),
                    "duration_ms": _coerce_non_neg_float(item.get("duration_ms")),
                    "prompt_tokens": _coerce_optional_int(usage.get("prompt_tokens")),
                    "completion_tokens": _coerce_optional_int(usage.get("completion_tokens")),
                    "cached_tokens": _coerce_optional_int(usage.get("cached_tokens")),
                    "created_at": created_at,
                }
            )

    inference_ms = _coerce_non_neg_float(parsed.get("inference_ms"))
    if inference_ms is None and normalized_calls:
        inference_ms = round(
            sum(c["duration_ms"] for c in normalized_calls if c["duration_ms"] is not None),
            2,
        )
    actor_exec_ms = _coerce_non_neg_float(parsed.get("actor_exec_ms"))
    if actor_exec_ms is None and inference_ms is not None:
        actor_exec_ms = round(max(0.0, turn_server_ms - inference_ms), 2)

    raw_call_count = _coerce_optional_int(parsed.get("llm_call_count"))
    llm_call_count = (
        raw_call_count
        if raw_call_count is not None and raw_call_count >= 0
        else len(normalized_calls)
    )
    return {
        "turn_server_ms": turn_server_ms,
        "inference_ms": inference_ms,
        "actor_exec_ms": actor_exec_ms,
        "llm_call_count": llm_call_count,
        "calls": normalized_calls,
    }


def _sum_optional_ints(values: list[int | None]) -> int | None:
    present = [v for v in values if v is not None]
    if not present:
        return None
    return sum(present)


def sanitize_tool_event(raw: Any) -> dict[str, Any] | None:
    """Validate and normalize an upstream tool-progress payload at the boundary."""
    if not isinstance(raw, dict):
        return None
    tool = _coerce_optional_str(raw.get("tool"), max_len=64)
    if not tool:
        return None
    label = _coerce_optional_str(raw.get("label"), max_len=256)
    tool_call_id = _coerce_optional_str(
        raw.get("toolCallId") if raw.get("toolCallId") is not None else raw.get("tool_call_id"),
        max_len=128,
    )
    raw_status = str(raw.get("status") or "").strip().lower()
    if raw_status in ("completed", "done", "success"):
        status = "completed"
    elif raw_status in ("error", "failed"):
        status = "error"
    else:
        status = "running"
    duration_ms = _coerce_non_neg_float(raw.get("duration_ms"))
    is_error = bool(raw.get("is_error")) or status == "error"
    if is_error and status == "completed":
        status = "error"
    return {
        "tool": tool,
        "label": label,
        "toolCallId": tool_call_id,
        "status": status,
        "duration_ms": duration_ms,
        "is_error": is_error,
    }


def serialize_tool_events(events: list[dict[str, Any]] | None) -> str | None:
    """Serialize sanitized tool events bounded to 64 entries and 16 KiB."""
    if not events:
        return None
    cleaned: list[dict[str, Any]] = []
    for item in events[:_MAX_TOOL_EVENTS]:
        ev = sanitize_tool_event(item)
        if ev is not None:
            cleaned.append(ev)
    if not cleaned:
        return None
    while cleaned:
        encoded = json.dumps(cleaned, separators=(",", ":"))
        if len(encoded.encode("utf-8")) <= _MAX_TOOL_EVENTS_JSON_BYTES:
            return encoded
        cleaned.pop()
    return None


def deserialize_tool_events(raw_json: str | None) -> list[dict[str, Any]]:
    """Deserialize persisted tool events JSON safely; returns [] if absent/corrupt."""
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[dict[str, Any]] = []
    for item in parsed[:_MAX_TOOL_EVENTS]:
        ev = sanitize_tool_event(item)
        if ev is not None:
            out.append(ev)
    return out


class _SSEFrameParser:
    """Incremental SSE parser yielding `(event_name, data_str)` for each complete frame."""

    _MAX_BUF_BYTES = 1024 * 1024

    def __init__(self, *, max_buf_bytes: int = _MAX_BUF_BYTES) -> None:
        self._buf = bytearray()
        self._max_buf_bytes = max_buf_bytes
        self._event_name: str | None = None
        self._data_lines: list[str] = []
        self._frame_bytes = 0
        self._dropping_frame = False

    def _reset_frame(self) -> None:
        self._event_name = None
        self._data_lines.clear()
        self._frame_bytes = 0
        self._dropping_frame = False

    def _flush_frame(self) -> tuple[str | None, str] | None:
        if self._dropping_frame or not self._data_lines:
            self._reset_frame()
            return None
        frame = (self._event_name, "\n".join(self._data_lines))
        self._reset_frame()
        return frame

    def _process_raw_line(self, raw_line: bytes) -> tuple[str | None, str] | None:
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        if not raw_line:
            return self._flush_frame()
        if self._dropping_frame or raw_line.startswith(b":"):
            return None
        if self._frame_bytes + len(raw_line) > self._max_buf_bytes:
            self._event_name = None
            self._data_lines.clear()
            self._frame_bytes = 0
            self._dropping_frame = True
            return None
        self._frame_bytes += len(raw_line)
        line = raw_line.decode("utf-8", errors="replace")
        if line.startswith("event:"):
            self._event_name = line[6:].strip() or None
        elif line.startswith("data:"):
            val = line[5:]
            if val.startswith(" "):
                val = val[1:]
            self._data_lines.append(val)
        return None

    def feed(self, chunk: bytes) -> list[tuple[str | None, str]]:
        if not chunk:
            return []
        self._buf.extend(chunk)
        frames: list[tuple[str | None, str]] = []
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                if len(self._buf) > self._max_buf_bytes:
                    self._buf.clear()
                    self._event_name = None
                    self._data_lines.clear()
                    self._frame_bytes = 0
                    self._dropping_frame = True
                break
            raw_line = bytes(self._buf[:nl])
            del self._buf[: nl + 1]
            parsed = self._process_raw_line(raw_line)
            if parsed is not None:
                frames.append(parsed)
        return frames

    def flush(self) -> list[tuple[str | None, str]]:
        frames: list[tuple[str | None, str]] = []
        if self._buf:
            raw_line = bytes(self._buf)
            self._buf.clear()
            parsed = self._process_raw_line(raw_line)
            if parsed is not None:
                frames.append(parsed)
        tail = self._flush_frame()
        if tail is not None:
            frames.append(tail)
        return frames


def _extract_upstream_sse_error(data_str: str) -> tuple[str, str]:
    """Extract `(error_message, detail)` from an upstream SSE error payload."""
    raw = data_str.strip()
    try:
        obj = json.loads(raw)
    except ValueError:
        return (raw[:500] or "Upstream stream error", "")
    if not isinstance(obj, dict):
        return (raw[:500] or "Upstream stream error", "")
    err_val = obj.get("error")
    detail_val = obj.get("detail")
    detail = (
        detail_val.strip()[:500]
        if isinstance(detail_val, str) and detail_val.strip()
        else ""
    )
    if isinstance(err_val, dict):
        msg = err_val.get("message") or err_val.get("detail") or err_val.get("error")
        if isinstance(msg, str) and msg.strip():
            err_detail = err_val.get("detail")
            if (
                not detail
                and isinstance(err_detail, str)
                and err_detail.strip()
                and err_detail.strip() != msg.strip()
            ):
                detail = err_detail.strip()[:500]
            return (msg.strip()[:500], detail)
        return (json.dumps(err_val, separators=(",", ":"))[:500], detail)
    if isinstance(err_val, str) and err_val.strip():
        return (err_val.strip()[:500], detail)
    msg = obj.get("message")
    if isinstance(msg, str) and msg.strip():
        return (msg.strip()[:500], detail)
    return (raw[:500] or "Upstream stream error", detail)


def extract_assistant_reply(raw_body: str) -> str:
    """Extract assistant reply text from an OpenAI-compatible chat completion JSON."""
    try:
        parsed = json.loads(raw_body)
    except ValueError as exc:
        raise RuntimeError("Router returned non-JSON chat completion body") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("Router returned unexpected JSON root type")
    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("Router returned chat completion without choices")
    first = choices[0]
    if not isinstance(first, dict):
        raise RuntimeError("Router returned malformed choice entry")
    message = first.get("message")
    if not isinstance(message, dict):
        raise RuntimeError("Router returned choice without message object")
    content = message.get("content")
    if content is None:
        return ""
    if not isinstance(content, str):
        return json.dumps(content)
    return content


def _validate_session_id(session_id: str) -> str:
    if not _SESSION_ID_RE.fullmatch(session_id):
        raise GatewayValidationError("Invalid session id")
    return session_id


def _validate_actor_name(actor_name: str) -> str:
    if not _ACTOR_NAME_RE.fullmatch(actor_name):
        raise GatewayValidationError("Invalid actor name")
    return actor_name


def _validate_objective(objective: str) -> str:
    cleaned = objective.strip()
    if not cleaned or not _HEADER_TOKEN_RE.fullmatch(cleaned):
        raise GatewayValidationError("Invalid inference objective header")
    return cleaned


class SessionStore:
    """SQLite persistence layer for sessions and messages (zero-wake history)."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        if db_path != ":memory:":
            parent = pathlib.Path(db_path).parent
            parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    title TEXT,
                    actor_name TEXT,
                    actor_template TEXT,
                    created_at REAL,
                    last_active_at REAL,
                    last_state TEXT
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT,
                    role TEXT,
                    content TEXT,
                    latency_ms REAL,
                    woke_actor INTEGER,
                    created_at REAL,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_messages_session_id
                    ON messages(session_id, id);

                CREATE TABLE IF NOT EXISTS turn_traces (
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
                    tool_events_json TEXT,
                    created_at REAL,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_turn_traces_session_id
                    ON turn_traces(session_id, id);

                CREATE INDEX IF NOT EXISTS idx_turn_traces_message_id
                    ON turn_traces(message_id);

                CREATE TABLE IF NOT EXISTS llm_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trace_id INTEGER,
                    session_id TEXT,
                    actor_name TEXT,
                    call_index INTEGER,
                    model TEXT,
                    target_host TEXT,
                    routed_endpoint TEXT,
                    request_id TEXT,
                    status_code INTEGER,
                    finish_reason TEXT,
                    duration_ms REAL,
                    prompt_tokens INTEGER,
                    completion_tokens INTEGER,
                    cached_tokens INTEGER,
                    created_at REAL,
                    FOREIGN KEY (trace_id) REFERENCES turn_traces(id) ON DELETE CASCADE,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_llm_calls_session_id
                    ON llm_calls(session_id, id);

                CREATE INDEX IF NOT EXISTS idx_llm_calls_trace_id
                    ON llm_calls(trace_id, call_index);
                """
            )
            session_cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            if "actor_template" not in session_cols:
                self._conn.execute(
                    "ALTER TABLE sessions ADD COLUMN actor_template TEXT"
                )
            existing_cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(turn_traces)").fetchall()
            }
            if "tool_events_json" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE turn_traces ADD COLUMN tool_events_json TEXT"
                )

    def close(self) -> None:
        self._conn.close()

    def ping(self) -> bool:
        row = self._conn.execute("SELECT 1").fetchone()
        return row is not None and row[0] == 1

    def create_session(
        self,
        *,
        session_id: str,
        title: str,
        actor_name: str,
        now: float,
        last_state: str = ACTOR_STATE_SUSPENDED,
        actor_template: str | None = None,
    ) -> dict[str, Any]:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO sessions (id, title, actor_name, actor_template, created_at, last_active_at, last_state)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (session_id, title, actor_name, actor_template, now, now, last_state),
            )
        return {
            "id": session_id,
            "title": title,
            "actor_name": actor_name,
            "actor_template": actor_template,
            "created_at": now,
            "last_active_at": now,
            "last_state": last_state,
        }

    def list_sessions(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT s.id, s.title, s.actor_name, s.actor_template, s.created_at, s.last_active_at, s.last_state,
                   COUNT(m.id) AS message_count
            FROM sessions s
            LEFT JOIN messages m ON m.session_id = s.id
            GROUP BY s.id
            ORDER BY s.last_active_at DESC, s.created_at DESC
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT id, title, actor_name, actor_template, created_at, last_active_at, last_state
            FROM sessions
            WHERE id = ?
            """,
            (session_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT m.id, m.session_id, m.role, m.content, m.latency_ms, m.woke_actor, m.created_at,
                   t.id AS trace_id, t.total_ms AS trace_total_ms,
                   t.actor_resume_ms AS trace_actor_resume_ms,
                   t.inference_ms AS trace_inference_ms,
                   t.actor_exec_ms AS trace_actor_exec_ms,
                   t.turn_server_ms AS trace_turn_server_ms,
                   t.llm_call_count AS trace_llm_call_count,
                   t.prompt_tokens AS trace_prompt_tokens,
                   t.completion_tokens AS trace_completion_tokens,
                   t.cached_tokens AS trace_cached_tokens,
                   t.tool_events_json AS trace_tool_events_json
            FROM messages m
            LEFT JOIN turn_traces t ON t.message_id = m.id
            WHERE m.session_id = ?
            ORDER BY m.id ASC
            """,
            (session_id,),
        ).fetchall()
        messages: list[dict[str, Any]] = []
        for row in rows:
            msg: dict[str, Any] = {
                "id": row["id"],
                "session_id": row["session_id"],
                "role": row["role"],
                "content": row["content"],
                "latency_ms": row["latency_ms"],
                "woke_actor": row["woke_actor"],
                "created_at": row["created_at"],
            }
            if row["trace_id"] is not None:
                msg["trace"] = {
                    "id": row["trace_id"],
                    "session_id": row["session_id"],
                    "message_id": row["id"],
                    "woke_actor": row["woke_actor"],
                    "total_ms": row["trace_total_ms"],
                    "actor_resume_ms": row["trace_actor_resume_ms"],
                    "inference_ms": row["trace_inference_ms"],
                    "actor_exec_ms": row["trace_actor_exec_ms"],
                    "turn_server_ms": row["trace_turn_server_ms"],
                    "llm_call_count": row["trace_llm_call_count"],
                    "prompt_tokens": row["trace_prompt_tokens"],
                    "completion_tokens": row["trace_completion_tokens"],
                    "cached_tokens": row["trace_cached_tokens"],
                    "tool_events": deserialize_tool_events(row["trace_tool_events_json"]),
                }
            messages.append(msg)
        return messages

    def record_turn_trace(
        self,
        *,
        session_id: str,
        actor_name: str,
        message_id: int,
        woke_actor: bool,
        total_ms: float,
        actor_resume_ms: float | None,
        inference_ms: float | None,
        actor_exec_ms: float | None,
        turn_server_ms: float | None,
        llm_call_count: int | None,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        cached_tokens: int | None,
        created_at: float,
        calls: list[dict[str, Any]],
        tool_events: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        woke_int = 1 if woke_actor else 0
        tool_events_json = serialize_tool_events(tool_events)
        persisted_tool_events = deserialize_tool_events(tool_events_json)
        persisted_calls: list[dict[str, Any]] = []
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO turn_traces (
                    session_id, actor_name, message_id, woke_actor,
                    total_ms, actor_resume_ms, inference_ms, actor_exec_ms,
                    turn_server_ms, llm_call_count,
                    prompt_tokens, completion_tokens, cached_tokens,
                    tool_events_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    actor_name,
                    message_id,
                    woke_int,
                    total_ms,
                    actor_resume_ms,
                    inference_ms,
                    actor_exec_ms,
                    turn_server_ms,
                    llm_call_count,
                    prompt_tokens,
                    completion_tokens,
                    cached_tokens,
                    tool_events_json,
                    created_at,
                ),
            )
            trace_id = int(cur.lastrowid)
            for idx, call in enumerate(calls):
                call_created = (
                    call["created_at"]
                    if call.get("created_at") is not None
                    else created_at
                )
                call_index = (
                    call["call_index"]
                    if call.get("call_index") is not None
                    else idx
                )
                call_cur = self._conn.execute(
                    """
                    INSERT INTO llm_calls (
                        trace_id, session_id, actor_name, call_index,
                        model, target_host, routed_endpoint, request_id,
                        status_code, finish_reason, duration_ms,
                        prompt_tokens, completion_tokens, cached_tokens, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trace_id,
                        session_id,
                        actor_name,
                        call_index,
                        call.get("model"),
                        call.get("target_host"),
                        call.get("routed_endpoint"),
                        call.get("request_id"),
                        call.get("status_code"),
                        call.get("finish_reason"),
                        call.get("duration_ms"),
                        call.get("prompt_tokens"),
                        call.get("completion_tokens"),
                        call.get("cached_tokens"),
                        call_created,
                    ),
                )
                persisted_calls.append(
                    {
                        "id": int(call_cur.lastrowid),
                        "trace_id": trace_id,
                        "session_id": session_id,
                        "actor_name": actor_name,
                        "call_index": call_index,
                        "model": call.get("model"),
                        "target_host": call.get("target_host"),
                        "routed_endpoint": call.get("routed_endpoint"),
                        "request_id": call.get("request_id"),
                        "status_code": call.get("status_code"),
                        "finish_reason": call.get("finish_reason"),
                        "duration_ms": call.get("duration_ms"),
                        "prompt_tokens": call.get("prompt_tokens"),
                        "completion_tokens": call.get("completion_tokens"),
                        "cached_tokens": call.get("cached_tokens"),
                        "created_at": call_created,
                    }
                )
        return {
            "id": trace_id,
            "session_id": session_id,
            "actor_name": actor_name,
            "message_id": message_id,
            "woke_actor": woke_int,
            "total_ms": total_ms,
            "actor_resume_ms": actor_resume_ms,
            "inference_ms": inference_ms,
            "actor_exec_ms": actor_exec_ms,
            "turn_server_ms": turn_server_ms,
            "llm_call_count": llm_call_count,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cached_tokens": cached_tokens,
            "tool_events": persisted_tool_events,
            "created_at": created_at,
            "calls": persisted_calls,
        }

    def list_turn_traces(
        self,
        *,
        session_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if session_id is not None:
            rows = self._conn.execute(
                """
                SELECT id, session_id, actor_name, message_id, woke_actor,
                       total_ms, actor_resume_ms, inference_ms, actor_exec_ms,
                       turn_server_ms, llm_call_count,
                       prompt_tokens, completion_tokens, cached_tokens,
                       tool_events_json, created_at
                FROM turn_traces
                WHERE session_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT id, session_id, actor_name, message_id, woke_actor,
                       total_ms, actor_resume_ms, inference_ms, actor_exec_ms,
                       turn_server_ms, llm_call_count,
                       prompt_tokens, completion_tokens, cached_tokens,
                       tool_events_json, created_at
                FROM turn_traces
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            raw_tools = item.pop("tool_events_json", None)
            item["tool_events"] = deserialize_tool_events(raw_tools)
            results.append(item)
        return results

    def list_llm_calls(
        self,
        *,
        session_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if session_id is not None:
            rows = self._conn.execute(
                """
                SELECT id, trace_id, session_id, actor_name, call_index,
                       model, target_host, routed_endpoint, request_id,
                       status_code, finish_reason, duration_ms,
                       prompt_tokens, completion_tokens, cached_tokens, created_at
                FROM llm_calls
                WHERE session_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT id, trace_id, session_id, actor_name, call_index,
                       model, target_host, routed_endpoint, request_id,
                       status_code, finish_reason, duration_ms,
                       prompt_tokens, completion_tokens, cached_tokens, created_at
                FROM llm_calls
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_trace_summary(
        self, *, session_id: str | None = None
    ) -> dict[str, Any]:
        where = "WHERE session_id = ?" if session_id is not None else ""
        params: tuple[Any, ...] = (session_id,) if session_id is not None else ()
        row = self._conn.execute(
            f"""
            SELECT COUNT(*) AS total_turns,
                   COALESCE(SUM(llm_call_count), 0) AS total_llm_calls,
                   AVG(total_ms) AS avg_total_ms,
                   AVG(actor_resume_ms) AS avg_actor_resume_ms,
                   AVG(inference_ms) AS avg_inference_ms,
                   AVG(actor_exec_ms) AS avg_actor_exec_ms,
                   SUM(prompt_tokens) AS total_prompt_tokens,
                   SUM(completion_tokens) AS total_completion_tokens,
                   SUM(cached_tokens) AS total_cached_tokens
            FROM turn_traces
            {where}
            """,
            params,
        ).fetchone()
        if row is None:
            return {
                "total_turns": 0,
                "total_llm_calls": 0,
                "avg_total_ms": None,
                "avg_actor_resume_ms": None,
                "avg_inference_ms": None,
                "avg_actor_exec_ms": None,
                "total_prompt_tokens": None,
                "total_completion_tokens": None,
                "total_cached_tokens": None,
            }

        def _opt_round(v: Any) -> float | None:
            return round(float(v), 2) if v is not None else None

        def _opt_int(v: Any) -> int | None:
            return int(v) if v is not None else None

        return {
            "total_turns": int(row["total_turns"] or 0),
            "total_llm_calls": int(row["total_llm_calls"] or 0),
            "avg_total_ms": _opt_round(row["avg_total_ms"]),
            "avg_actor_resume_ms": _opt_round(row["avg_actor_resume_ms"]),
            "avg_inference_ms": _opt_round(row["avg_inference_ms"]),
            "avg_actor_exec_ms": _opt_round(row["avg_actor_exec_ms"]),
            "total_prompt_tokens": _opt_int(row["total_prompt_tokens"]),
            "total_completion_tokens": _opt_int(row["total_completion_tokens"]),
            "total_cached_tokens": _opt_int(row["total_cached_tokens"]),
        }

    def add_message(
        self,
        *,
        session_id: str,
        role: str,
        content: str,
        latency_ms: float,
        woke_actor: bool,
        created_at: float,
    ) -> dict[str, Any]:
        woke_int = 1 if woke_actor else 0
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO messages (session_id, role, content, latency_ms, woke_actor, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_id, role, content, latency_ms, woke_int, created_at),
            )
            msg_id = int(cur.lastrowid)
        return {
            "id": msg_id,
            "session_id": session_id,
            "role": role,
            "content": content,
            "latency_ms": latency_ms,
            "woke_actor": woke_int,
            "created_at": created_at,
        }

    def update_session_activity(
        self,
        session_id: str,
        *,
        last_active_at: float | None = None,
        last_state: str | None = None,
        title: str | None = None,
    ) -> None:
        updates: list[str] = []
        params: list[Any] = []
        if last_active_at is not None:
            updates.append("last_active_at = ?")
            params.append(last_active_at)
        if last_state is not None:
            updates.append("last_state = ?")
            params.append(last_state)
        if title is not None:
            updates.append("title = ?")
            params.append(title)
        if not updates:
            return
        params.append(session_id)
        with self._conn:
            self._conn.execute(
                f"UPDATE sessions SET {', '.join(updates)} WHERE id = ?",
                tuple(params),
            )

    def update_state_by_actor(self, actor_name: str, state: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE sessions SET last_state = ? WHERE actor_name = ?",
                (state, actor_name),
            )

    def delete_session(self, session_id: str) -> bool:
        with self._conn:
            self._conn.execute("DELETE FROM llm_calls WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM turn_traces WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            cur = self._conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            return cur.rowcount > 0


class SubstrateController(abc.ABC):
    """Pluggable control-plane adapter for Agent Substrate actor lifecycle."""

    @abc.abstractmethod
    async def create_actor(
        self, actor_name: str, *, actor_template: str | None = None
    ) -> None:
        """Create a new actor from `actor_template` (or default ACTOR_TEMPLATE) in ATESPACE."""

    @abc.abstractmethod
    async def apply_egress_policy(self, actor_name: str, policy_path: str) -> None:
        """Attach an EgressPolicy YAML file to the actor."""

    @abc.abstractmethod
    async def suspend_actor(self, actor_name: str) -> None:
        """Suspend a running actor to its MEMORY snapshot."""

    @abc.abstractmethod
    async def delete_actor(self, actor_name: str) -> None:
        """Delete an actor from ATESPACE."""

    @abc.abstractmethod
    async def delete_egress_policy(self, actor_name: str) -> None:
        """Delete an actor's EgressPolicy if present."""

    @abc.abstractmethod
    async def list_actors(self) -> dict[str, ActorInfo]:
        """Read-only list of actors and their states (never wakes actors)."""

    async def get_actor(self, actor_name: str) -> ActorInfo | None:
        """Read-only status lookup for a single actor (never wakes actors)."""
        actors = await self.list_actors()
        return actors.get(actor_name)

    async def list_actor_templates(self) -> list[ActorTemplateInfo]:
        """Read-only list of ActorTemplates in ATESPACE (never wakes actors)."""
        return []


class KubectlAteController(SubstrateController):
    """Shell-free `kubectl ate` controller using explicit argv subprocess calls."""

    def __init__(self, config: GatewayConfig, *, command_timeout: float = 30.0) -> None:
        self._config = config
        self._command_timeout = command_timeout

    def _base_argv(self) -> list[str]:
        argv = ["kubectl", "ate"]
        if self._config.ate_api_endpoint:
            argv.extend(["--endpoint", self._config.ate_api_endpoint])
        if self._config.ate_token_file and os.path.isfile(self._config.ate_token_file):
            argv.extend(["--token-file", self._config.ate_token_file])
        return argv

    async def _run(self, subargs: list[str]) -> str:
        argv = self._base_argv() + subargs
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=self._command_timeout
            )
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise SubstrateCommandError(
                f"kubectl ate timed out after {self._command_timeout:.0f}s"
            ) from exc

        out_text = stdout.decode("utf-8", errors="replace")
        err_text = stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            raise SubstrateCommandError(
                f"kubectl ate exited {proc.returncode}: {err_text or out_text.strip()}"
            )
        return out_text

    async def create_actor(
        self, actor_name: str, *, actor_template: str | None = None
    ) -> None:
        _validate_actor_name(actor_name)
        template_name = (actor_template or self._config.actor_template).strip()
        if not _K8S_NAME_RE.fullmatch(template_name):
            raise GatewayValidationError(f"Invalid actor_template: {template_name!r}")
        await self._run(
            [
                "create",
                "actor",
                "-a",
                self._config.atespace,
                "--template",
                template_name,
                actor_name,
            ]
        )

    async def apply_egress_policy(self, actor_name: str, policy_path: str) -> None:
        _validate_actor_name(actor_name)
        resolved = str(pathlib.Path(policy_path).resolve())
        if not os.path.isfile(resolved):
            raise SubstrateCommandError(f"EgressPolicy file not found: {resolved}")
        await self._run(
            [
                "create",
                "egress-policy",
                actor_name,
                "-a",
                self._config.atespace,
                "-f",
                resolved,
            ]
        )

    async def suspend_actor(self, actor_name: str) -> None:
        _validate_actor_name(actor_name)
        await self._run(
            ["suspend", "actor", "-a", self._config.atespace, actor_name]
        )

    async def delete_actor(self, actor_name: str) -> None:
        _validate_actor_name(actor_name)
        try:
            await self._run(
                ["delete", "actor", "-a", self._config.atespace, actor_name]
            )
        except SubstrateCommandError as exc:
            if "not found" in str(exc).lower():
                return
            raise

    async def delete_egress_policy(self, actor_name: str) -> None:
        _validate_actor_name(actor_name)
        try:
            await self._run(
                ["delete", "egress-policy", actor_name, "-a", self._config.atespace]
            )
        except SubstrateCommandError as exc:
            msg = str(exc).lower()
            if "not found" in msg or "has no egress policy" in msg:
                return
            raise

    async def list_actors(self) -> dict[str, ActorInfo]:
        out = await self._run(
            ["get", "actors", "-a", self._config.atespace, "-o", "json"]
        )
        return parse_kubectl_ate_actors_json(out)

    async def get_actor(self, actor_name: str) -> ActorInfo | None:
        _validate_actor_name(actor_name)
        out = await self._run(
            ["get", "actor", actor_name, "-a", self._config.atespace, "-o", "json"]
        )
        parsed = parse_kubectl_ate_actors_json(out)
        return parsed.get(actor_name)

    async def list_actor_templates(self) -> list[ActorTemplateInfo]:
        out = await self._run(
            ["get", "actor-templates", "-a", self._config.atespace, "-o", "json"]
        )
        return parse_actor_templates_json(out)


class RouterTLSProvider:
    """Loads SPIFFE mTLS SSLContext for `atenet-router`, reloading on cert rotation."""

    def __init__(self, cert_dir: str) -> None:
        self._cert_dir = pathlib.Path(cert_dir)
        self._cached_ctx: ssl.SSLContext | None = None
        self._cached_key: tuple[tuple[int, int, int], tuple[int, int, int]] | None = None

    @staticmethod
    def _stat_key(path: pathlib.Path) -> tuple[int, int, int]:
        st = path.stat()
        return (st.st_mtime_ns, st.st_ino, st.st_size)

    def get_ssl_param(self, base_url: str) -> ssl.SSLContext | bool:
        if base_url.startswith("http://"):
            return False

        ca_file = self._cert_dir / "router-ca.pem"
        bundle_file = self._cert_dir / "credential-bundle.pem"
        if not ca_file.is_file() or not bundle_file.is_file():
            raise RuntimeError(
                f"HTTPS atenet-router requires {ca_file} and {bundle_file} "
                f"(or use an http:// ATENET_ADDR for local testing)"
            )

        cache_key = (self._stat_key(ca_file), self._stat_key(bundle_file))
        if self._cached_ctx is not None and self._cached_key == cache_key:
            return self._cached_ctx

        ctx = ssl.create_default_context(cafile=str(ca_file))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile=str(bundle_file))
        self._cached_ctx = ctx
        self._cached_key = cache_key
        return ctx


class VLLMTelemetryScraper:
    """Scrapes vLLM Prometheus metrics directly or via K8s in-cluster pod proxy."""

    SA_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
    SA_CA_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"

    def __init__(
        self,
        config: GatewayConfig,
        *,
        scrape_timeout: float = 5.0,
    ) -> None:
        self._config = config
        self._scrape_timeout = scrape_timeout

    async def scrape(self, http_client: aiohttp.ClientSession) -> VLLMMetricsSnapshot:
        if self._config.vllm_metrics_urls:
            return await self._scrape_direct_urls(http_client, self._config.vllm_metrics_urls)
        return await self._scrape_in_cluster(http_client)

    async def _scrape_direct_urls(
        self,
        http_client: aiohttp.ClientSession,
        urls: tuple[str, ...],
    ) -> VLLMMetricsSnapshot:
        timeout = aiohttp.ClientTimeout(total=self._scrape_timeout)

        async def _fetch_one(url: str) -> tuple[str, str] | Exception:
            try:
                async with http_client.get(url, timeout=timeout) as resp:
                    if resp.status != 200:
                        return RuntimeError(f"vLLM metrics {url} returned HTTP {resp.status}")
                    return (url, await resp.text())
            except Exception as exc:
                return exc

        results = await asyncio.gather(*(_fetch_one(u) for u in urls))
        payloads: list[tuple[str, str]] = []
        errors: list[str] = []
        for item in results:
            if isinstance(item, Exception):
                errors.append(str(item))
            else:
                payloads.append(item)

        err_msg = "; ".join(errors) if errors else None
        return aggregate_vllm_metrics(payloads, error=err_msg)

    async def _scrape_in_cluster(
        self, http_client: aiohttp.ClientSession
    ) -> VLLMMetricsSnapshot:
        k8s_host = os.environ.get("KUBERNETES_SERVICE_HOST", "").strip()
        k8s_port = os.environ.get("KUBERNETES_SERVICE_PORT", "443").strip() or "443"
        token_path = pathlib.Path(self.SA_TOKEN_PATH)
        ca_path = pathlib.Path(self.SA_CA_PATH)

        if not k8s_host or not token_path.is_file():
            return VLLMMetricsSnapshot(
                error="vLLM metrics unavailable (set VLLM_METRICS_URLS or run in-cluster)"
            )

        token = token_path.read_text(encoding="utf-8").strip()
        ssl_ctx = (
            ssl.create_default_context(cafile=str(ca_path))
            if ca_path.is_file()
            else ssl.create_default_context()
        )
        headers = {"Authorization": f"Bearer {token}"}
        timeout = aiohttp.ClientTimeout(total=self._scrape_timeout)
        host_fmt = f"[{k8s_host}]" if ":" in k8s_host else k8s_host
        api_base = f"https://{host_fmt}:{k8s_port}"
        ns = urllib.parse.quote(self._config.llmd_namespace, safe="")
        selector = urllib.parse.quote(
            f"llm-d.ai/guide={self._config.llmd_guide_label},llm-d.ai/role=decode",
            safe="",
        )
        list_url = f"{api_base}/api/v1/namespaces/{ns}/pods?labelSelector={selector}"

        try:
            async with http_client.get(
                list_url, headers=headers, ssl=ssl_ctx, timeout=timeout
            ) as resp:
                if resp.status != 200:
                    return VLLMMetricsSnapshot(
                        error=f"K8s pod discovery returned HTTP {resp.status}"
                    )
                pod_list = await resp.json()
        except Exception as exc:
            return VLLMMetricsSnapshot(error=f"K8s pod discovery failed: {exc}")

        pod_names: list[str] = []
        for item in pod_list.get("items") or []:
            meta = item.get("metadata") or {}
            status = item.get("status") or {}
            name = str(meta.get("name") or "").strip()
            if name and status.get("phase") == "Running":
                pod_names.append(name)

        if not pod_names:
            return VLLMMetricsSnapshot(
                error=(
                    f"No running vLLM decode pods found in {self._config.llmd_namespace} "
                    f"(guide={self._config.llmd_guide_label})"
                )
            )

        async def _scrape_pod(pod: str) -> tuple[str, str] | Exception:
            safe_pod = urllib.parse.quote(pod, safe="")
            proxy_url = f"{api_base}/api/v1/namespaces/{ns}/pods/{safe_pod}:8000/proxy/metrics"
            try:
                async with http_client.get(
                    proxy_url, headers=headers, ssl=ssl_ctx, timeout=timeout
                ) as resp:
                    if resp.status != 200:
                        return RuntimeError(f"pod {pod} metrics HTTP {resp.status}")
                    return (pod, await resp.text())
            except Exception as exc:
                return exc

        results = await asyncio.gather(*(_scrape_pod(p) for p in pod_names))
        payloads: list[tuple[str, str]] = []
        errors: list[str] = []
        for item in results:
            if isinstance(item, Exception):
                errors.append(str(item))
            else:
                payloads.append(item)

        return aggregate_vllm_metrics(
            payloads, error="; ".join(errors) if errors else None
        )


class IdleSuspender:
    """Suspends idle RUNNING actors once `inflight == 0` past `IDLE_TIMEOUT_SECONDS`."""

    def __init__(self, gateway: "SessionGateway") -> None:
        self._gateway = gateway
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="idle-suspender")

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _loop(self) -> None:
        interval = self._gateway.config.idle_poll_interval_seconds
        while True:
            await asyncio.sleep(interval)
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("IdleSuspender sweep failed")

    async def run_once(self, *, now: float | None = None) -> list[str]:
        """Execute one suspension check sweep and return names of suspended actors."""
        current_time = self._gateway.clock() if now is None else now
        live_actors = await self._gateway.refresh_actor_states(allow_stale=True)
        sessions = self._gateway.store.list_sessions()
        timeout_s = self._gateway.config.idle_timeout_seconds
        suspended: list[str] = []

        for sess in sessions:
            session_id = sess["id"]
            actor_name = sess["actor_name"]
            if (
                self._gateway.get_inflight(actor_name) > 0
                or self._gateway.get_lifecycle_op(actor_name) is not None
            ):
                continue

            live = live_actors.get(actor_name)
            state = live.state if live is not None else sess["last_state"]
            if state != ACTOR_STATE_RUNNING:
                continue

            idle_elapsed = current_time - float(sess["last_active_at"])
            if idle_elapsed < timeout_s:
                continue

            lock = self._gateway.get_actor_lock(actor_name)
            if lock.locked():
                continue

            async with lock:
                fresh = self._gateway.store.get_session(session_id)
                if fresh is None:
                    continue
                if (
                    self._gateway.get_inflight(actor_name) > 0
                    or self._gateway.get_lifecycle_op(actor_name) is not None
                ):
                    continue
                cached = self._gateway.get_cached_actor_info(actor_name)
                fresh_state = cached.state if cached is not None else fresh["last_state"]
                if fresh_state != ACTOR_STATE_RUNNING:
                    continue
                fresh_time = self._gateway.clock() if now is None else now
                if fresh_time - float(fresh["last_active_at"]) < timeout_s:
                    continue

                self._gateway.set_lifecycle_op(actor_name, "suspending")
                try:
                    await self._gateway.controller.suspend_actor(actor_name)
                except Exception:
                    LOGGER.exception("Failed to suspend idle actor %s", actor_name)
                    continue
                finally:
                    self._gateway.clear_lifecycle_op(actor_name)

                if self._gateway.get_inflight(actor_name) == 0:
                    self._gateway.store.update_state_by_actor(
                        actor_name, ACTOR_STATE_SUSPENDED
                    )
                    self._gateway.set_cached_actor_state(
                        actor_name, ACTOR_STATE_SUSPENDED
                    )
                suspended.append(actor_name)

        return suspended


class SessionGateway:
    """Core application service coordinating SQLite, Substrate, router, and telemetry."""

    def __init__(
        self,
        config: GatewayConfig,
        *,
        store: SessionStore | None = None,
        controller: SubstrateController | None = None,
        vllm_scraper: VLLMTelemetryScraper | None = None,
        clock=time.time,
    ) -> None:
        self.config = config
        self.store = store if store is not None else SessionStore(config.db_path)
        self.controller = (
            controller if controller is not None else KubectlAteController(config)
        )
        self.vllm_scraper = (
            vllm_scraper if vllm_scraper is not None else VLLMTelemetryScraper(config)
        )
        self.clock = clock
        self._tls_provider = RouterTLSProvider(config.router_cert_dir)
        self._inflight: dict[str, int] = {}
        self._actor_locks: dict[str, asyncio.Lock] = {}
        self._lifecycle_op: dict[str, str] = {}
        self._actor_cache: dict[str, ActorInfo] = {}
        self._template_cache: list[ActorTemplateInfo] = []
        self._template_cache_ts: float | None = None
        self._template_cache_discovered: bool = False
        self._template_cache_error: str | None = None
        self.template_cache_ttl_seconds: float = 15.0
        self._http_client: aiohttp.ClientSession | None = None
        self.wake_poll_interval_seconds: float = 1.5
        self.sse_keepalive_seconds: float = 15.0
        self.idle_suspender = IdleSuspender(self)
        self._index_html_template = (_STATIC_DIR / "index.html").read_text(
            encoding="utf-8"
        )

    @property
    def http_client(self) -> aiohttp.ClientSession:
        if self._http_client is None or self._http_client.closed:
            self._http_client = aiohttp.ClientSession()
        return self._http_client

    def get_inflight(self, actor_name: str) -> int:
        return self._inflight.get(actor_name, 0)

    def get_actor_lock(self, actor_name: str) -> asyncio.Lock:
        lock = self._actor_locks.get(actor_name)
        if lock is None:
            lock = asyncio.Lock()
            self._actor_locks[actor_name] = lock
        return lock

    def get_lifecycle_op(self, actor_name: str) -> str | None:
        return self._lifecycle_op.get(actor_name)

    def set_lifecycle_op(self, actor_name: str, op: str) -> None:
        self._lifecycle_op[actor_name] = op

    def clear_lifecycle_op(self, actor_name: str) -> None:
        self._lifecycle_op.pop(actor_name, None)

    def get_cached_actor_info(self, actor_name: str) -> ActorInfo | None:
        return self._actor_cache.get(actor_name)

    def set_cached_actor_state(self, actor_name: str, state: str) -> None:
        existing = self._actor_cache.get(actor_name)
        is_suspended = state == ACTOR_STATE_SUSPENDED
        self._actor_cache[actor_name] = ActorInfo(
            name=actor_name,
            state=state,
            worker_pod="" if is_suspended else (existing.worker_pod if existing else ""),
            worker="" if is_suspended else (existing.worker if existing else ""),
            node="" if is_suspended else (existing.node if existing else ""),
            version=existing.version if existing else 0,
        )

    async def refresh_actor_states(
        self, *, allow_stale: bool = True
    ) -> dict[str, ActorInfo]:
        pre_poll_actors = set(self._actor_cache.keys())
        poll_started_at = self.clock()
        try:
            actors = await self.controller.list_actors()
        except Exception:
            if not allow_stale:
                raise
            return dict(self._actor_cache)

        merged = dict(actors)
        sessions_by_actor = {s["actor_name"]: s for s in self.store.list_sessions()}
        for actor_name, cached_info in self._actor_cache.items():
            polled = merged.get(actor_name)
            if self.get_inflight(actor_name) > 0:
                if polled is None or (
                    polled.state in _SUSPENDED_LIKE_STATES
                    and cached_info.state not in _SUSPENDED_LIKE_STATES
                ):
                    merged[actor_name] = cached_info
            elif (
                polled is None
                and actor_name in sessions_by_actor
                and self.get_lifecycle_op(actor_name) != "deleting"
            ):
                created_at = float(sessions_by_actor[actor_name]["created_at"])
                if actor_name not in pre_poll_actors or (poll_started_at - created_at) < 15.0:
                    merged[actor_name] = cached_info

        self._actor_cache = merged
        return dict(merged)

    def _fallback_actor_templates(self) -> list[ActorTemplateInfo]:
        names = self.config.actor_templates or (self.config.actor_template,)
        return [ActorTemplateInfo(name=name, ready=True) for name in names]

    async def refresh_actor_templates(
        self, *, allow_stale: bool = True
    ) -> tuple[list[ActorTemplateInfo], str | None, bool]:
        """Discover ActorTemplates in ATESPACE with TTL caching and safe fallback.

        Returns `(templates, substrate_error, discovered_live)`.
        """
        now = self.clock()
        if (
            allow_stale
            and self._template_cache_ts is not None
            and (now - self._template_cache_ts) < self.template_cache_ttl_seconds
        ):
            return (
                list(self._template_cache),
                self._template_cache_error,
                self._template_cache_discovered,
            )

        try:
            raw_templates = await self.controller.list_actor_templates()
        except Exception as exc:
            err_msg = str(exc)
            if allow_stale and self._template_cache:
                return (
                    list(self._template_cache),
                    err_msg,
                    self._template_cache_discovered,
                )
            return (self._fallback_actor_templates(), err_msg, False)

        if not raw_templates:
            fallback = self._fallback_actor_templates()
            self._template_cache = fallback
            self._template_cache_ts = now
            self._template_cache_discovered = False
            self._template_cache_error = None
            return (list(fallback), None, False)

        by_name = {t.name: t for t in raw_templates}
        if self.config.actor_templates:
            ordered = [
                by_name[name]
                for name in self.config.actor_templates
                if name in by_name
            ]
            if not ordered:
                fallback = [
                    ActorTemplateInfo(name=self.config.actor_template, ready=True)
                ]
                self._template_cache = fallback
                self._template_cache_ts = now
                self._template_cache_discovered = False
                self._template_cache_error = None
                return (list(fallback), None, False)
        else:
            ordered = []
            if self.config.actor_template in by_name:
                ordered.append(by_name[self.config.actor_template])
            for name in sorted(by_name):
                if name != self.config.actor_template:
                    ordered.append(by_name[name])

        self._template_cache = ordered
        self._template_cache_ts = now
        self._template_cache_discovered = True
        self._template_cache_error = None
        return (list(ordered), None, True)

    def _enrich_session(
        self,
        sess: dict[str, Any],
        live_actors: dict[str, ActorInfo],
        now: float,
    ) -> dict[str, Any]:
        actor_name = sess["actor_name"]
        inflight = self.get_inflight(actor_name)
        live = live_actors.get(actor_name)
        state = live.state if live is not None else (sess.get("last_state") or ACTOR_STATE_UNKNOWN)
        lifecycle_op = self.get_lifecycle_op(actor_name)
        if lifecycle_op == "deleting":
            state = ACTOR_STATE_DELETING
        elif lifecycle_op == "suspending":
            state = ACTOR_STATE_SUSPENDING
        # Preserve transient RESUMING indicator while the first wake turn is in flight.
        elif inflight > 0 and sess.get("last_state") == ACTOR_STATE_RESUMING and state in _SUSPENDED_LIKE_STATES:
            state = ACTOR_STATE_RESUMING

        idle_remaining: float | None = None
        if state == ACTOR_STATE_RUNNING:
            if inflight > 0:
                idle_remaining = self.config.idle_timeout_seconds
            else:
                elapsed = max(0.0, now - float(sess["last_active_at"]))
                idle_remaining = max(0.0, round(self.config.idle_timeout_seconds - elapsed, 1))

        enriched = dict(sess)
        enriched["actor_template"] = (
            str(sess.get("actor_template") or "").strip() or self.config.actor_template
        )
        enriched["state"] = state
        enriched["worker_pod"] = live.worker_pod if live is not None else ""
        enriched["worker"] = (live.worker or live.worker_pod) if live is not None else ""
        enriched["node"] = live.node if live is not None else ""
        enriched["inflight"] = inflight
        enriched["idle_seconds_remaining"] = idle_remaining
        return enriched

    async def handle_index(self, request: web.Request) -> web.Response:
        nonce = secrets.token_urlsafe(16)
        html = self._index_html_template.replace("__CSP_NONCE__", nonce)
        resp = web.Response(text=html, content_type="text/html", charset="utf-8")
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Content-Security-Policy"] = (
            f"default-src 'self'; "
            f"script-src 'self' 'nonce-{nonce}'; "
            f"style-src 'self' 'nonce-{nonce}'; "
            f"img-src 'self' data:; "
            f"connect-src 'self'; "
            f"object-src 'none'; "
            f"base-uri 'none'; "
            f"frame-ancestors 'none'"
        )
        return resp

    async def handle_healthz(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def handle_readyz(self, request: web.Request) -> web.Response:
        try:
            db_ok = self.store.ping()
        except Exception:
            return web.json_response({"status": "not_ready", "db": "error"}, status=503)
        if not db_ok:
            return web.json_response({"status": "not_ready", "db": "error"}, status=503)
        return web.json_response({"status": "ready", "db": "ok"})

    async def handle_list_templates(self, request: web.Request) -> web.Response:
        templates, substrate_error, _ = await self.refresh_actor_templates(
            allow_stale=False
        )
        return web.json_response(
            {
                "default_template": self.config.actor_template,
                "templates": [t.to_dict() for t in templates],
                "substrate_error": substrate_error,
            }
        )

    async def handle_list_sessions(self, request: web.Request) -> web.Response:
        now = self.clock()
        substrate_error: str | None = None
        try:
            live_actors = await self.refresh_actor_states(allow_stale=False)
        except Exception as exc:
            substrate_error = str(exc)
            live_actors = dict(self._actor_cache)

        templates, tpl_err, _ = await self.refresh_actor_templates(allow_stale=True)
        if tpl_err and not substrate_error:
            substrate_error = tpl_err

        raw_sessions = self.store.list_sessions()
        sessions = [self._enrich_session(s, live_actors, now) for s in raw_sessions]
        return web.json_response(
            {
                "sessions": sessions,
                "atespace": self.config.atespace,
                "actor_template": self.config.actor_template,
                "default_template": self.config.actor_template,
                "available_templates": [t.to_dict() for t in templates],
                "model_name": self.config.model_name,
                "inference_objective": self.config.inference_objective,
                "idle_timeout_seconds": self.config.idle_timeout_seconds,
                "substrate_error": substrate_error,
            }
        )

    async def handle_create_session(self, request: web.Request) -> web.Response:
        title = "New Session"
        requested_template: str | None = None
        if request.can_read_body:
            raw = await request.read()
            if raw.strip():
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    return web.json_response({"error": "Invalid JSON body"}, status=400)
                if not isinstance(payload, dict):
                    return web.json_response({"error": "JSON body must be an object"}, status=400)
                if "title" in payload and payload["title"] is not None:
                    if not isinstance(payload["title"], str):
                        return web.json_response({"error": "title must be a string"}, status=400)
                    cleaned = payload["title"].strip()
                    if len(cleaned) > _MAX_TITLE_CHARS:
                        return web.json_response(
                            {"error": f"title exceeds {_MAX_TITLE_CHARS} characters"},
                            status=400,
                        )
                    if cleaned:
                        title = cleaned
                if "actor_template" in payload and payload["actor_template"] is not None:
                    if not isinstance(payload["actor_template"], str):
                        return web.json_response(
                            {"error": "actor_template must be a string"}, status=400
                        )
                    cleaned_tpl = payload["actor_template"].strip()
                    if not cleaned_tpl or not _K8S_NAME_RE.fullmatch(cleaned_tpl):
                        return web.json_response(
                            {
                                "error": (
                                    f"Invalid actor_template: "
                                    f"{payload['actor_template']!r}"
                                )
                            },
                            status=400,
                        )
                    requested_template = cleaned_tpl

        chosen_template = requested_template or self.config.actor_template
        matched_template: ActorTemplateInfo | None = None
        if requested_template is not None:
            if (
                self.config.actor_templates
                and chosen_template not in self.config.actor_templates
            ):
                return web.json_response(
                    {
                        "error": (
                            f"ActorTemplate {chosen_template!r} is not in allowed "
                            f"ACTOR_TEMPLATES"
                        )
                    },
                    status=400,
                )
            templates, disc_err, disc_live = await self.refresh_actor_templates(
                allow_stale=False
            )
            if disc_err is None and disc_live:
                matched_template = next(
                    (t for t in templates if t.name == chosen_template), None
                )
                if matched_template is None:
                    return web.json_response(
                        {"error": f"Unknown ActorTemplate: {chosen_template}"},
                        status=400,
                    )
                if not matched_template.ready:
                    reason = (
                        f": {matched_template.error}"
                        if matched_template.error
                        else " (golden snapshot not ready)"
                    )
                    return web.json_response(
                        {
                            "error": (
                                f"ActorTemplate {chosen_template} is not ready{reason}"
                            )
                        },
                        status=409,
                    )

        session_id = f"sess-{secrets.token_hex(4)}"
        actor_name = f"agent-{secrets.token_hex(4)}"

        if self.config.egress_policy_path and not os.path.isfile(
            self.config.egress_policy_path
        ):
            LOGGER.error(
                "Configured EGRESS_POLICY_PATH does not exist: %s",
                self.config.egress_policy_path,
            )
            return web.json_response(
                {
                    "error": (
                        f"Configured EGRESS_POLICY_PATH not found: "
                        f"{self.config.egress_policy_path}"
                    )
                },
                status=500,
            )

        t_actor = time.monotonic()
        try:
            await self.controller.create_actor(
                actor_name, actor_template=chosen_template
            )
        except Exception as exc:
            LOGGER.error("Failed to create actor %s: %s", actor_name, exc)
            return web.json_response(
                {"error": f"Failed to create actor: {exc}"}, status=502
            )
        create_actor_ms = round((time.monotonic() - t_actor) * 1000.0, 2)

        apply_egress_policy_ms: float | None = None
        if self.config.egress_policy_path:
            t_egress = time.monotonic()
            try:
                await self.controller.apply_egress_policy(
                    actor_name, self.config.egress_policy_path
                )
            except Exception as exc:
                LOGGER.error(
                    "Failed to apply egress policy for %s; rolling back actor: %s",
                    actor_name,
                    exc,
                )
                try:
                    await self.controller.delete_actor(actor_name)
                except Exception:
                    LOGGER.exception("Rollback delete_actor failed for %s", actor_name)
                return web.json_response(
                    {"error": f"Failed to apply egress policy: {exc}"}, status=502
                )
            apply_egress_policy_ms = round((time.monotonic() - t_egress) * 1000.0, 2)

        now = self.clock()
        session = self.store.create_session(
            session_id=session_id,
            title=title,
            actor_name=actor_name,
            now=now,
            last_state=ACTOR_STATE_SUSPENDED,
            actor_template=chosen_template,
        )
        self.set_cached_actor_state(actor_name, ACTOR_STATE_SUSPENDED)
        enriched = self._enrich_session(session, self._actor_cache, now)
        enriched["message_count"] = 0
        enriched["provisioning"] = {
            "create_actor_ms": create_actor_ms,
            "apply_egress_policy_ms": apply_egress_policy_ms,
            "actor_template": chosen_template,
            "model_name": (
                matched_template.model_name
                if matched_template is not None and matched_template.model_name
                else self.config.model_name
            ),
        }
        return web.json_response(enriched, status=201)

    async def handle_get_session(self, request: web.Request) -> web.Response:
        """Zero-wake session + transcript read directly from SQLite.

        Never calls `atenet-router`, `ResumeActor`, or any actor-waking RPC.
        """
        t0 = time.monotonic()
        try:
            session_id = _validate_session_id(request.match_info["id"])
        except GatewayValidationError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        session = self.store.get_session(session_id)
        if session is None:
            return web.json_response({"error": "Session not found"}, status=404)

        messages = self.store.get_messages(session_id)
        read_ms = round((time.monotonic() - t0) * 1000.0, 2)
        enriched = self._enrich_session(session, self._actor_cache, self.clock())
        return web.json_response(
            {
                "session": enriched,
                "messages": messages,
                "served_from": "sqlite_zero_wake",
                "read_ms": read_ms,
            }
        )

    async def handle_delete_session(self, request: web.Request) -> web.Response:
        try:
            session_id = _validate_session_id(request.match_info["id"])
        except GatewayValidationError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        session = self.store.get_session(session_id)
        if session is None:
            return web.json_response({"error": "Session not found"}, status=404)

        actor_name = session["actor_name"]
        if self.get_inflight(actor_name) > 0:
            return web.json_response(
                {"error": "Cannot delete session while a turn is in flight"},
                status=409,
            )
        busy_op = self.get_lifecycle_op(actor_name)
        if busy_op is not None:
            return web.json_response(
                {"error": f"Cannot delete session while {busy_op} is in progress"},
                status=409,
            )

        lock = self.get_actor_lock(actor_name)
        if lock.locked():
            return web.json_response(
                {"error": "Cannot delete session while another lifecycle operation is in progress"},
                status=409,
            )

        deleted_ok = False
        async with lock:
            session = self.store.get_session(session_id)
            if session is None:
                return web.json_response({"error": "Session not found"}, status=404)
            if self.get_inflight(actor_name) > 0:
                return web.json_response(
                    {"error": "Cannot delete session while a turn is in flight"},
                    status=409,
                )
            busy_op = self.get_lifecycle_op(actor_name)
            if busy_op is not None:
                return web.json_response(
                    {"error": f"Cannot delete session while {busy_op} is in progress"},
                    status=409,
                )

            self.set_lifecycle_op(actor_name, "deleting")
            try:
                try:
                    await self.controller.delete_egress_policy(actor_name)
                except Exception as exc:
                    LOGGER.warning(
                        "delete_egress_policy for %s returned error: %s",
                        actor_name,
                        exc,
                    )
                    return web.json_response(
                        {"error": f"Failed to delete egress policy: {exc}"}, status=502
                    )

                try:
                    await self.controller.delete_actor(actor_name)
                except Exception as exc:
                    LOGGER.error("delete_actor for %s failed: %s", actor_name, exc)
                    return web.json_response(
                        {"error": f"Failed to delete actor: {exc}"}, status=502
                    )

                self.store.delete_session(session_id)
                self._actor_cache.pop(actor_name, None)
                self._inflight.pop(actor_name, None)
                deleted_ok = True
            finally:
                self.clear_lifecycle_op(actor_name)

        if deleted_ok and self._actor_locks.get(actor_name) is lock and not lock.locked():
            self._actor_locks.pop(actor_name, None)

        return web.json_response(
            {"deleted": True, "id": session_id, "actor_name": actor_name}
        )

    async def handle_suspend_session(self, request: web.Request) -> web.Response:
        try:
            session_id = _validate_session_id(request.match_info["id"])
        except GatewayValidationError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        session = self.store.get_session(session_id)
        if session is None:
            return web.json_response({"error": "Session not found"}, status=404)

        actor_name = session["actor_name"]
        if self.get_inflight(actor_name) > 0:
            return web.json_response(
                {"error": "Cannot suspend actor while a turn is in flight"},
                status=409,
            )
        busy_op = self.get_lifecycle_op(actor_name)
        if busy_op is not None:
            return web.json_response(
                {"error": f"Cannot suspend actor while {busy_op} is in progress"},
                status=409,
            )

        lock = self.get_actor_lock(actor_name)
        if lock.locked():
            return web.json_response(
                {"error": "Cannot suspend actor while another lifecycle operation is in progress"},
                status=409,
            )

        async with lock:
            session = self.store.get_session(session_id)
            if session is None:
                return web.json_response({"error": "Session not found"}, status=404)
            if self.get_inflight(actor_name) > 0:
                return web.json_response(
                    {"error": "Cannot suspend actor while a turn is in flight"},
                    status=409,
                )
            busy_op = self.get_lifecycle_op(actor_name)
            if busy_op is not None:
                return web.json_response(
                    {"error": f"Cannot suspend actor while {busy_op} is in progress"},
                    status=409,
                )

            self.set_lifecycle_op(actor_name, "suspending")
            try:
                try:
                    await self.controller.suspend_actor(actor_name)
                except Exception as exc:
                    LOGGER.error("suspend_actor failed for %s: %s", actor_name, exc)
                    return web.json_response(
                        {"error": f"Failed to suspend actor: {exc}"}, status=502
                    )

                self.store.update_session_activity(
                    session_id, last_state=ACTOR_STATE_SUSPENDED
                )
                self.set_cached_actor_state(actor_name, ACTOR_STATE_SUSPENDED)
            finally:
                self.clear_lifecycle_op(actor_name)

            updated = self.store.get_session(session_id)
            if updated is None:
                return web.json_response({"error": "Session not found"}, status=404)
            return web.json_response(
                {
                    "id": session_id,
                    "actor_name": actor_name,
                    "state": ACTOR_STATE_SUSPENDED,
                    "session": self._enrich_session(
                        updated, self._actor_cache, self.clock()
                    ),
                }
            )

    @staticmethod
    def _wants_sse_stream(request: web.Request, payload: dict[str, Any]) -> bool:
        accept = (request.headers.get("Accept") or "").lower()
        if "text/event-stream" in accept:
            return True
        stream_q = (request.query.get("stream") or "").strip().lower()
        if stream_q in ("1", "true", "yes"):
            return True
        return payload.get("stream") is True

    def _persist_completed_turn(
        self,
        *,
        session_id: str,
        actor_name: str,
        reply_text: str,
        latency_ms: float,
        was_suspended: bool,
        parsed_trace: dict[str, Any] | None,
        tool_events: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], float] | None:
        if self.store.get_session(session_id) is None:
            return None
        done_at = self.clock()
        assistant_msg = self.store.add_message(
            session_id=session_id,
            role="assistant",
            content=reply_text,
            latency_ms=latency_ms,
            woke_actor=was_suspended,
            created_at=done_at,
        )

        if parsed_trace is not None:
            turn_server_ms = parsed_trace["turn_server_ms"]
            actor_resume_ms = round(max(0.0, latency_ms - turn_server_ms), 2)
            inference_ms = parsed_trace["inference_ms"]
            actor_exec_ms = parsed_trace["actor_exec_ms"]
            llm_call_count = parsed_trace["llm_call_count"]
            trace_calls = parsed_trace["calls"]
            prompt_tokens = _sum_optional_ints(
                [c.get("prompt_tokens") for c in trace_calls]
            )
            completion_tokens = _sum_optional_ints(
                [c.get("completion_tokens") for c in trace_calls]
            )
            cached_tokens = _sum_optional_ints(
                [c.get("cached_tokens") for c in trace_calls]
            )
        else:
            turn_server_ms = None
            actor_resume_ms = None
            inference_ms = None
            actor_exec_ms = None
            llm_call_count = None
            trace_calls = []
            prompt_tokens = None
            completion_tokens = None
            cached_tokens = None

        trace_record = self.store.record_turn_trace(
            session_id=session_id,
            actor_name=actor_name,
            message_id=assistant_msg["id"],
            woke_actor=was_suspended,
            total_ms=latency_ms,
            actor_resume_ms=actor_resume_ms,
            inference_ms=inference_ms,
            actor_exec_ms=actor_exec_ms,
            turn_server_ms=turn_server_ms,
            llm_call_count=llm_call_count,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
            created_at=done_at,
            calls=trace_calls,
            tool_events=tool_events,
        )
        assistant_msg["trace"] = trace_record
        return assistant_msg, trace_record, done_at

    async def handle_post_message(self, request: web.Request) -> web.StreamResponse:
        try:
            session_id = _validate_session_id(request.match_info["id"])
        except GatewayValidationError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        session = self.store.get_session(session_id)
        if session is None:
            return web.json_response({"error": "Session not found"}, status=404)

        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "JSON body must be an object"}, status=400)

        raw_content = payload.get("content")
        if not isinstance(raw_content, str) or not raw_content.strip():
            return web.json_response(
                {"error": "content must be a non-empty string"}, status=400
            )
        content = raw_content.strip()
        if len(content) > _MAX_MESSAGE_CHARS:
            return web.json_response(
                {"error": f"content exceeds {_MAX_MESSAGE_CHARS} characters"},
                status=400,
            )

        objective = self.config.inference_objective
        if "inference_objective" in payload and payload["inference_objective"] is not None:
            if not isinstance(payload["inference_objective"], str):
                return web.json_response(
                    {"error": "inference_objective must be a string"}, status=400
                )
            try:
                objective = _validate_objective(payload["inference_objective"])
            except GatewayValidationError as exc:
                return web.json_response({"error": str(exc)}, status=400)

        try:
            api_key = self.config.resolve_hermes_api_key()
        except RuntimeError as exc:
            return web.json_response({"error": str(exc)}, status=500)

        wants_stream = self._wants_sse_stream(request, payload)

        # Re-read session after awaiting request.json() and verify no lifecycle
        # transition (suspending/deleting) is active before admitting the turn.
        session = self.store.get_session(session_id)
        if session is None:
            return web.json_response({"error": "Session not found"}, status=404)

        actor_name = session["actor_name"]
        busy_op = self.get_lifecycle_op(actor_name)
        lock = self.get_actor_lock(actor_name)
        if busy_op is not None or lock.locked():
            return web.json_response(
                {
                    "error": (
                        f"Cannot send message while actor is "
                        f"{busy_op or 'undergoing a lifecycle operation'}"
                    )
                },
                status=409,
            )

        cached = self._actor_cache.get(actor_name)
        prior_state = cached.state if cached is not None else (session["last_state"] or ACTOR_STATE_SUSPENDED)
        was_suspended = prior_state in _SUSPENDED_LIKE_STATES

        now = self.clock()
        user_msg = self.store.add_message(
            session_id=session_id,
            role="user",
            content=content,
            latency_ms=0.0,
            woke_actor=False,
            created_at=now,
        )

        new_title: str | None = None
        if not session["title"] or session["title"] == "New Session":
            first_line = content.splitlines()[0].strip()
            new_title = first_line[:60] + ("..." if len(first_line) > 60 else "")

        self._inflight[actor_name] = self.get_inflight(actor_name) + 1
        inflight_held = True

        def _release_inflight(final_state: str | None = None) -> float:
            nonlocal inflight_held
            finish_time = self.clock()
            if inflight_held:
                remaining = max(0, self.get_inflight(actor_name) - 1)
                applied_state = final_state if remaining == 0 else None
                try:
                    # Update last_active_at BEFORE decrementing inflight so IdleSuspender
                    # can never observe inflight == 0 with a stale pre-turn timestamp.
                    self.store.update_session_activity(
                        session_id,
                        last_active_at=finish_time,
                        last_state=applied_state,
                    )
                    if applied_state is not None:
                        self.set_cached_actor_state(actor_name, applied_state)
                finally:
                    if remaining == 0:
                        self._inflight.pop(actor_name, None)
                    else:
                        self._inflight[actor_name] = remaining
                    inflight_held = False
            return finish_time

        try:
            transient_state = (
                ACTOR_STATE_RESUMING
                if (was_suspended or prior_state == ACTOR_STATE_RESUMING)
                else ACTOR_STATE_RUNNING
            )
            self.store.update_session_activity(
                session_id,
                last_active_at=now,
                last_state=transient_state,
                title=new_title,
            )
            self.set_cached_actor_state(actor_name, transient_state)

            t0 = time.monotonic()
            if wants_stream:
                return await self._handle_post_message_stream(
                    request=request,
                    session_id=session_id,
                    session=session,
                    actor_name=actor_name,
                    content=content,
                    objective=objective,
                    api_key=api_key,
                    user_msg=user_msg,
                    was_suspended=was_suspended,
                    prior_state=prior_state,
                    now=now,
                    t0=t0,
                    release_inflight=_release_inflight,
                )

            try:
                router_url = f"{self.config.router_base_url}/v1/chat/completions"
                ssl_param = self._tls_provider.get_ssl_param(self.config.router_base_url)
                headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                    "ate-target-actor": f"{self.config.atespace}/{actor_name}",
                    self.config.session_id_header: session_id,
                    "x-llm-d-inference-objective": objective,
                }
                req_body = {
                    "model": self.config.model_name,
                    "messages": [{"role": "user", "content": content}],
                }
                max_attempts = (
                    self.config.wake_retry_attempts if was_suspended else 1
                )
                deadline = t0 + self.config.router_timeout_seconds
                resp_status = 0
                raw_reply = ""
                raw_trace_header: str | None = None
                for attempt in range(1, max_attempts + 1):
                    remaining_timeout = deadline - time.monotonic()
                    if remaining_timeout <= 0:
                        raise asyncio.TimeoutError()
                    timeout = aiohttp.ClientTimeout(total=remaining_timeout)
                    async with self.http_client.post(
                        router_url,
                        json=req_body,
                        headers=headers,
                        ssl=ssl_param,
                        timeout=timeout,
                    ) as resp:
                        resp_status = resp.status
                        raw_trace_header = resp.headers.get("X-Agent-Turn-Trace")
                        raw_reply = await resp.text()
                    # Envoy ext_proc RequestHeaders returns HTTP 504 with an empty body
                    # before forwarding to the actor if a cold worker node takes >10s
                    # to pull the OCI image or restore a large snapshot. ResumeActor
                    # continues in the background, so retrying safely avoids surfacing
                    # a transient cold-wake error without risking duplicate execution.
                    if (
                        resp_status == 504
                        and not raw_reply.strip()
                        and attempt < max_attempts
                    ):
                        LOGGER.warning(
                            "atenet-router cold-wake 504 for %s/%s (attempt %d/%d); retrying",
                            self.config.atespace,
                            actor_name,
                            attempt,
                            max_attempts,
                        )
                        delay = min(
                            self.config.wake_retry_delay_seconds,
                            max(0.0, deadline - time.monotonic()),
                        )
                        if delay > 0:
                            await asyncio.sleep(delay)
                        continue
                    break

                if resp_status != 200:
                    LOGGER.error(
                        "atenet-router error for %s/%s: HTTP %d",
                        self.config.atespace,
                        actor_name,
                        resp_status,
                    )
                    _release_inflight(prior_state)
                    return web.json_response(
                        {
                            "error": f"Router returned HTTP {resp_status}",
                            "detail": raw_reply[:500],
                            "user_message": user_msg,
                        },
                        status=502,
                    )

                reply_text = extract_assistant_reply(raw_reply)
                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                parsed_trace = parse_turn_trace_header(raw_trace_header)
                persisted = self._persist_completed_turn(
                    session_id=session_id,
                    actor_name=actor_name,
                    reply_text=reply_text,
                    latency_ms=latency_ms,
                    was_suspended=was_suspended,
                    parsed_trace=parsed_trace,
                )
                if persisted is None:
                    _release_inflight()
                    return web.json_response({"error": "Session not found"}, status=404)
                assistant_msg, trace_record, _ = persisted
                done_at = _release_inflight(ACTOR_STATE_RUNNING)

                updated = self.store.get_session(session_id)
                if updated is None:
                    return web.json_response({"error": "Session not found"}, status=404)
                return web.json_response(
                    {
                        "user_message": user_msg,
                        "assistant_message": assistant_msg,
                        "trace": trace_record,
                        "latency_ms": latency_ms,
                        "woke_actor": was_suspended,
                        "session": self._enrich_session(
                            updated, self._actor_cache, done_at
                        ),
                    }
                )
            except asyncio.TimeoutError:
                LOGGER.error("Router turn timed out for %s", actor_name)
                _release_inflight(ACTOR_STATE_UNKNOWN)
                return web.json_response(
                    {
                        "error": f"Actor turn timed out after {self.config.router_timeout_seconds:.0f}s",
                        "user_message": user_msg,
                    },
                    status=504,
                )
            except Exception as exc:
                LOGGER.error("Router call failed for %s: %s", actor_name, exc)
                _release_inflight(prior_state)
                return web.json_response(
                    {"error": f"Router request failed: {exc}", "user_message": user_msg},
                    status=502,
                )
        finally:
            _release_inflight()

    async def _handle_post_message_stream(
        self,
        *,
        request: web.Request,
        session_id: str,
        session: dict[str, Any],
        actor_name: str,
        content: str,
        objective: str,
        api_key: str,
        user_msg: dict[str, Any],
        was_suspended: bool,
        prior_state: str,
        now: float,
        t0: float,
        release_inflight,
    ) -> web.StreamResponse:
        stream_resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )
        _apply_security_headers(stream_resp, no_store=True)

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

            current_sess = self.store.get_session(session_id) or session
            await _emit_sse(
                "turn.started",
                {
                    "user_message": user_msg,
                    "woke_actor": was_suspended,
                    "actor_name": actor_name,
                    "session": self._enrich_session(
                        current_sess, self._actor_cache, now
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
                    await asyncio.sleep(self.wake_poll_interval_seconds)
                    try:
                        info = await self.controller.get_actor(actor_name)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        continue
                    if info is None:
                        continue
                    if info.state == ACTOR_STATE_RUNNING:
                        self._actor_cache[actor_name] = info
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
                    await asyncio.sleep(self.sse_keepalive_seconds)
                    try:
                        await _emit_sse(None, comment="keepalive")
                    except (ConnectionResetError, aiohttp.ClientConnectionResetError):
                        _signal_disconnect()
                        return

            wake_poller_task = asyncio.create_task(
                _poll_wake_status(), name=f"wake-poll-{actor_name}"
            )
            keepalive_task = asyncio.create_task(
                _keepalive_loop(), name=f"sse-keepalive-{actor_name}"
            )

            router_url = f"{self.config.router_base_url}/v1/chat/completions"
            ssl_param = self._tls_provider.get_ssl_param(self.config.router_base_url)
            headers = {
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "Authorization": f"Bearer {api_key}",
                "ate-target-actor": f"{self.config.atespace}/{actor_name}",
                self.config.session_id_header: session_id,
                "x-llm-d-inference-objective": objective,
            }
            req_body = {
                "model": self.config.model_name,
                "messages": [{"role": "user", "content": content}],
                "stream": True,
            }
            max_attempts = (
                self.config.wake_retry_attempts if was_suspended else 1
            )
            deadline = t0 + self.config.router_timeout_seconds

            reply_parts: list[str] = []
            parsed_trace: dict[str, Any] | None = None
            tool_events_by_id: dict[str, dict[str, Any]] = {}
            tool_events_order: list[str] = []
            tool_start_mono: dict[str, float] = {}
            active_tool_ids: set[str] = set()
            current_phase = "waking" if was_suspended else "running"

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
                    call_id = ev["toolCallId"] or f"tool-{len(tool_events_order) + 1}"
                    ev["toolCallId"] = call_id
                    if ev["status"] == "running":
                        tool_start_mono.setdefault(call_id, time.monotonic())
                        active_tool_ids.add(call_id)
                        if call_id not in tool_events_by_id:
                            if len(tool_events_order) < _MAX_TOOL_EVENTS:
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
                            if len(tool_events_order) < _MAX_TOOL_EVENTS:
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
                if isinstance(chunk_obj.get("error"), dict):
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
                async with self.http_client.post(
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
                                self.config.atespace,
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
                                self.config.wake_retry_delay_seconds,
                                max(0.0, deadline - time.monotonic()),
                            )
                            if delay > 0:
                                await asyncio.sleep(delay)
                            continue
                        LOGGER.error(
                            "atenet-router error for %s/%s: HTTP 504",
                            self.config.atespace,
                            actor_name,
                        )
                        release_inflight(prior_state)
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
                            self.config.atespace,
                            actor_name,
                            resp.status,
                        )
                        release_inflight(prior_state)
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
            persisted = self._persist_completed_turn(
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
            updated = self.store.get_session(session_id)
            enriched_session = (
                self._enrich_session(updated, self._actor_cache, done_at)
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
                ACTOR_STATE_UNKNOWN if upstream_connected else prior_state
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
                    "error": f"Actor turn timed out after {self.config.router_timeout_seconds:.0f}s",
                    "user_message": user_msg,
                }
            )
            return stream_resp
        except (ConnectionResetError, aiohttp.ClientConnectionResetError):
            LOGGER.info("Client disconnected during streaming turn for %s", actor_name)
            release_inflight(
                ACTOR_STATE_UNKNOWN if upstream_connected else prior_state
            )
            return stream_resp
        except asyncio.CancelledError:
            release_inflight(
                ACTOR_STATE_UNKNOWN if upstream_connected else prior_state
            )
            if client_disconnected:
                return stream_resp
            raise
        except Exception as exc:
            LOGGER.error("Router streaming call failed for %s: %s", actor_name, exc)
            release_inflight(
                ACTOR_STATE_UNKNOWN if upstream_connected else prior_state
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

    async def handle_get_traces(self, request: web.Request) -> web.Response:
        """Zero-wake turn latency & per-LLM-call trace read strictly from SQLite."""
        raw_sid = (request.query.get("session_id") or "").strip()
        session_id: str | None = None
        if raw_sid:
            try:
                session_id = _validate_session_id(raw_sid)
            except GatewayValidationError as exc:
                return web.json_response({"error": str(exc)}, status=400)

        turn_traces = self.store.list_turn_traces(session_id=session_id, limit=50)
        llm_calls = self.store.list_llm_calls(session_id=session_id, limit=100)
        summary = self.store.get_trace_summary(session_id=session_id)
        return web.json_response(
            {
                "served_from": "sqlite_zero_wake",
                "session_id": session_id,
                "turn_traces": turn_traces,
                "llm_calls": llm_calls,
                "summary": summary,
            }
        )

    async def handle_telemetry(self, request: web.Request) -> web.Response:
        now = self.clock()
        actors_task = self.refresh_actor_states(allow_stale=False)
        vllm_task = self.vllm_scraper.scrape(self.http_client)
        templates_task = self.refresh_actor_templates(allow_stale=True)
        actors_res, vllm_res, templates_res = await asyncio.gather(
            actors_task, vllm_task, templates_task, return_exceptions=True
        )

        substrate_error: str | None = None
        if isinstance(actors_res, Exception):
            substrate_error = str(actors_res)
            live_actors = dict(self._actor_cache)
        else:
            live_actors = actors_res

        if isinstance(vllm_res, Exception):
            vllm_snapshot = VLLMMetricsSnapshot(error=str(vllm_res))
        else:
            vllm_snapshot = vllm_res

        if isinstance(templates_res, Exception):
            templates = self._fallback_actor_templates()
            if not substrate_error:
                substrate_error = str(templates_res)
        else:
            templates, tpl_err, _ = templates_res
            if tpl_err and not substrate_error:
                substrate_error = tpl_err

        raw_sessions = self.store.list_sessions()
        session_telemetry = [
            self._enrich_session(s, live_actors, now) for s in raw_sessions
        ]
        actor_counts: dict[str, int] = {}
        for info in live_actors.values():
            actor_counts[info.state] = actor_counts.get(info.state, 0) + 1

        return web.json_response(
            {
                "timestamp": now,
                "atespace": self.config.atespace,
                "actor_template": self.config.actor_template,
                "default_template": self.config.actor_template,
                "available_templates": [t.to_dict() for t in templates],
                "model_name": self.config.model_name,
                "idle_timeout_seconds": self.config.idle_timeout_seconds,
                "actors": {name: info.to_dict() for name, info in live_actors.items()},
                "actor_counts": actor_counts,
                "substrate_error": substrate_error,
                "vllm": vllm_snapshot.to_dict(),
                "sessions": session_telemetry,
            }
        )

    async def on_startup(self, app: web.Application) -> None:
        self._http_client = aiohttp.ClientSession()
        self.idle_suspender.start()

    async def on_cleanup(self, app: web.Application) -> None:
        await self.idle_suspender.stop()
        if self._http_client is not None and not self._http_client.closed:
            await self._http_client.close()
        self.store.close()


def _apply_security_headers(
    resp: web.StreamResponse, *, no_store: bool = False
) -> None:
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    if no_store:
        resp.headers["Cache-Control"] = "no-store"


@web.middleware
async def security_headers_middleware(
    request: web.Request, handler
) -> web.StreamResponse:
    resp = await handler(request)
    if not getattr(resp, "prepared", False):
        _apply_security_headers(resp, no_store=request.path.startswith("/api/"))
    return resp


GATEWAY_KEY = web.AppKey("gateway", SessionGateway)


def create_app(
    config: GatewayConfig | None = None,
    *,
    store: SessionStore | None = None,
    controller: SubstrateController | None = None,
    vllm_scraper: VLLMTelemetryScraper | None = None,
    clock=time.time,
    start_background_tasks: bool = True,
) -> web.Application:
    cfg = config if config is not None else GatewayConfig.from_env()
    gateway = SessionGateway(
        cfg,
        store=store,
        controller=controller,
        vllm_scraper=vllm_scraper,
        clock=clock,
    )
    app = web.Application(middlewares=[security_headers_middleware])
    app[GATEWAY_KEY] = gateway

    app.router.add_get("/", gateway.handle_index)
    app.router.add_get("/healthz", gateway.handle_healthz)
    app.router.add_get("/readyz", gateway.handle_readyz)
    app.router.add_get("/api/templates", gateway.handle_list_templates)
    app.router.add_get("/api/sessions", gateway.handle_list_sessions)
    app.router.add_post("/api/sessions", gateway.handle_create_session)
    app.router.add_get("/api/sessions/{id}", gateway.handle_get_session)
    app.router.add_delete("/api/sessions/{id}", gateway.handle_delete_session)
    app.router.add_post("/api/sessions/{id}/messages", gateway.handle_post_message)
    app.router.add_post("/api/sessions/{id}/suspend", gateway.handle_suspend_session)
    app.router.add_get("/api/telemetry", gateway.handle_telemetry)
    app.router.add_get("/api/traces", gateway.handle_get_traces)

    if start_background_tasks:
        app.on_startup.append(gateway.on_startup)
    else:
        async def _init_client_only(a: web.Application) -> None:
            gateway._http_client = aiohttp.ClientSession()

        app.on_startup.append(_init_client_only)
    app.on_cleanup.append(gateway.on_cleanup)
    return app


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
