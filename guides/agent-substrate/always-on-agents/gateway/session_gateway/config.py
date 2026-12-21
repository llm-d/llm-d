"""Configuration, domain models, constants, and boundary validators."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
import pathlib
import re
from typing import Any
import urllib.parse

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

# Static assets sit beside the `session_gateway` package in `gateway/static`.
_STATIC_DIR = pathlib.Path(__file__).resolve().parent.parent / "static"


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
