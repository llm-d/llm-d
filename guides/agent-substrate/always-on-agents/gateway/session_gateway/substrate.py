"""Substrate control-plane adapters, mTLS provider, vLLM scraper, and IdleSuspender."""

from __future__ import annotations

import abc
import asyncio
import logging
import os
import pathlib
import ssl
import time
from typing import TYPE_CHECKING
import urllib.parse

import aiohttp

from .config import (
    ACTOR_STATE_RUNNING,
    ACTOR_STATE_SUSPENDED,
    ActorInfo,
    ActorTemplateInfo,
    GatewayConfig,
    GatewayValidationError,
    SubstrateCommandError,
    VLLMMetricsSnapshot,
    _K8S_NAME_RE,
    _validate_actor_name,
)
from .parsers import (
    aggregate_vllm_metrics,
    parse_actor_templates_json,
    parse_kubectl_ate_actors_json,
)

if TYPE_CHECKING:
    from .gateway import SessionGateway

LOGGER = logging.getLogger("session-gateway")


def _file_stat_key(path: pathlib.Path) -> tuple[int, int, int]:
    st = path.stat()
    return (st.st_mtime_ns, st.st_ino, st.st_size)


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
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            raise SubstrateCommandError(
                f"kubectl ate timed out after {self._command_timeout:.0f}s"
            ) from exc
        except BaseException:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
            raise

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
        return _file_stat_key(path)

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
        cache_ttl_seconds: float = 2.5,
        clock=time.monotonic,
    ) -> None:
        self._config = config
        self._scrape_timeout = scrape_timeout
        self._cache_ttl_seconds = cache_ttl_seconds
        self._clock = clock
        self._cached_token: str | None = None
        self._cached_token_key: tuple[int, int, int] | None = None
        self._cached_ssl_ctx: ssl.SSLContext | None = None
        self._cached_ca_key: tuple[int, int, int] | None = None
        self._cached_ca_present: bool | None = None
        self._cached_snapshot: VLLMMetricsSnapshot | None = None
        self._cached_snapshot_ts: float | None = None
        self._inflight_task: asyncio.Task[VLLMMetricsSnapshot] | None = None
        self._inflight_waiters: int = 0

    def _get_k8s_token(self, token_path: pathlib.Path) -> str:
        key = _file_stat_key(token_path)
        if self._cached_token is not None and self._cached_token_key == key:
            return self._cached_token
        token = token_path.read_text(encoding="utf-8").strip()
        self._cached_token = token
        self._cached_token_key = key
        return token

    def _get_k8s_ssl_context(self, ca_path: pathlib.Path) -> ssl.SSLContext:
        if ca_path.is_file():
            ca_key = _file_stat_key(ca_path)
            if (
                self._cached_ssl_ctx is not None
                and self._cached_ca_present is True
                and self._cached_ca_key == ca_key
            ):
                return self._cached_ssl_ctx
            ctx = ssl.create_default_context(cafile=str(ca_path))
            self._cached_ssl_ctx = ctx
            self._cached_ca_key = ca_key
            self._cached_ca_present = True
            return ctx
        if self._cached_ssl_ctx is not None and self._cached_ca_present is False:
            return self._cached_ssl_ctx
        ctx = ssl.create_default_context()
        self._cached_ssl_ctx = ctx
        self._cached_ca_key = None
        self._cached_ca_present = False
        return ctx

    async def scrape(
        self, http_client: aiohttp.ClientSession, *, force: bool = False
    ) -> VLLMMetricsSnapshot:
        now = self._clock()
        if (
            not force
            and self._cache_ttl_seconds > 0
            and self._cached_snapshot is not None
            and self._cached_snapshot_ts is not None
            and (now - self._cached_snapshot_ts) < self._cache_ttl_seconds
        ):
            return self._cached_snapshot

        if self._inflight_task is None or self._inflight_task.done():
            self._inflight_task = asyncio.create_task(
                self._scrape_uncached(http_client), name="vllm-scrape"
            )
            self._inflight_waiters = 0

        task = self._inflight_task
        self._inflight_waiters += 1
        try:
            return await asyncio.shield(task)
        finally:
            self._inflight_waiters = max(0, self._inflight_waiters - 1)
            if self._inflight_waiters == 0 and not task.done():
                task.cancel()
            if task.done() and self._inflight_task is task:
                self._inflight_task = None

    async def _scrape_uncached(
        self, http_client: aiohttp.ClientSession
    ) -> VLLMMetricsSnapshot:
        if self._config.vllm_metrics_urls:
            snap = await self._scrape_direct_urls(
                http_client, self._config.vllm_metrics_urls
            )
        else:
            snap = await self._scrape_in_cluster(http_client)
        self._cached_snapshot = snap
        self._cached_snapshot_ts = self._clock()
        return snap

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

        token = self._get_k8s_token(token_path)
        ssl_ctx = self._get_k8s_ssl_context(ca_path)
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

    def __init__(self, gateway: SessionGateway) -> None:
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
        sessions = self._gateway.store.list_sessions()
        live_actors = await self._gateway.refresh_actor_states(
            allow_stale=True, use_ttl=True, sessions=sessions
        )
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
