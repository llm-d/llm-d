"""HTTP application, CSRF & security middleware, and SessionGateway coordinator."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from typing import Any
import urllib.parse

import aiohttp
from aiohttp import web

from .config import (
    ACTOR_STATE_DELETING,
    ACTOR_STATE_RESUMING,
    ACTOR_STATE_RUNNING,
    ACTOR_STATE_SUSPENDED,
    ACTOR_STATE_SUSPENDING,
    ACTOR_STATE_UNKNOWN,
    ActorInfo,
    ActorTemplateInfo,
    GatewayConfig,
    GatewayValidationError,
    VLLMMetricsSnapshot,
    _K8S_NAME_RE,
    _MAX_MESSAGE_CHARS,
    _MAX_TITLE_CHARS,
    _STATIC_DIR,
    _SUSPENDED_LIKE_STATES,
    _validate_objective,
    _validate_session_id,
)
from .parsers import (
    _sum_optional_ints,
    extract_assistant_reply,
    parse_turn_trace_header,
)
from .store import SessionStore
from .streaming import handle_post_message_stream
from .substrate import (
    IdleSuspender,
    KubectlAteController,
    RouterTLSProvider,
    SubstrateController,
    VLLMTelemetryScraper,
)

LOGGER = logging.getLogger("session-gateway")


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
        self._actor_cache_ts: float | None = None
        self._actor_mutated_mono: dict[str, float] = {}
        self._actor_refresh_task: asyncio.Task[dict[str, ActorInfo]] | None = None
        self._actor_refresh_waiters: int = 0
        self.actor_cache_ttl_seconds: float = 2.5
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

    def _mark_actor_mutated(self, actor_name: str) -> None:
        self._actor_mutated_mono[actor_name] = time.monotonic()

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
        self._mark_actor_mutated(actor_name)

    async def refresh_actor_states(
        self,
        *,
        allow_stale: bool = True,
        use_ttl: bool = False,
        sessions: list[dict[str, Any]] | None = None,
    ) -> dict[str, ActorInfo]:
        now = self.clock()
        if (
            use_ttl
            and self.actor_cache_ttl_seconds > 0
            and self._actor_cache_ts is not None
            and (now - self._actor_cache_ts) < self.actor_cache_ttl_seconds
        ):
            return dict(self._actor_cache)

        if self._actor_refresh_task is None or self._actor_refresh_task.done():
            self._actor_refresh_task = asyncio.create_task(
                self._refresh_actor_states_uncached(sessions=sessions),
                name="refresh-actor-states",
            )
            self._actor_refresh_waiters = 0

        task = self._actor_refresh_task
        self._actor_refresh_waiters += 1
        try:
            return await asyncio.shield(task)
        except Exception:
            if not allow_stale:
                raise
            return dict(self._actor_cache)
        finally:
            self._actor_refresh_waiters = max(0, self._actor_refresh_waiters - 1)
            if self._actor_refresh_waiters == 0 and not task.done():
                task.cancel()
            if task.done() and self._actor_refresh_task is task:
                self._actor_refresh_task = None

    async def _refresh_actor_states_uncached(
        self, *, sessions: list[dict[str, Any]] | None = None
    ) -> dict[str, ActorInfo]:
        pre_poll_actors = set(self._actor_cache.keys())
        poll_started_mono = time.monotonic()
        poll_started_at = self.clock()
        actors = await self.controller.list_actors()

        merged = dict(actors)
        session_rows = sessions if sessions is not None else self.store.list_sessions()
        sessions_by_actor = {s["actor_name"]: s for s in session_rows}

        for actor_name, cached_info in list(self._actor_cache.items()):
            mutated_mono = self._actor_mutated_mono.get(actor_name, -1.0)
            if mutated_mono > poll_started_mono:
                merged[actor_name] = cached_info
                continue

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

        # Keep locally deleted actors out of cache if their deletion finished
        # while an older list_actors() poll was in flight.
        for actor_name in list(merged.keys()):
            if (
                actor_name not in self._actor_cache
                and self._actor_mutated_mono.get(actor_name, -1.0) > poll_started_mono
            ):
                merged.pop(actor_name, None)

        self._actor_cache = merged
        self._actor_cache_ts = self.clock()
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

    async def _resolve_session_model_name(self, session: dict[str, Any]) -> str:
        tpl_name = (
            str(session.get("actor_template") or "").strip()
            or self.config.actor_template
        )
        matched = next(
            (t for t in self._template_cache if t.name == tpl_name),
            None,
        )
        if matched is None and (
            self._template_cache_ts is None
            or (self.clock() - self._template_cache_ts) >= self.template_cache_ttl_seconds
        ):
            templates, _, _ = await self.refresh_actor_templates(allow_stale=True)
            matched = next((t for t in templates if t.name == tpl_name), None)
        if matched is not None and matched.model_name:
            return matched.model_name
        return self.config.model_name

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
        raw_sessions = self.store.list_sessions()
        substrate_error: str | None = None
        try:
            live_actors = await self.refresh_actor_states(
                allow_stale=False, use_ttl=True, sessions=raw_sessions
            )
        except Exception as exc:
            substrate_error = str(exc)
            live_actors = dict(self._actor_cache)

        templates, tpl_err, _ = await self.refresh_actor_templates(allow_stale=True)
        if tpl_err and not substrate_error:
            substrate_error = tpl_err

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

    async def _rollback_actor(
        self, actor_name: str, *, delete_egress: bool
    ) -> None:
        if delete_egress:
            try:
                await asyncio.shield(self.controller.delete_egress_policy(actor_name))
            except Exception:
                LOGGER.exception(
                    "Rollback delete_egress_policy failed for %s", actor_name
                )
        try:
            await asyncio.shield(self.controller.delete_actor(actor_name))
        except Exception:
            LOGGER.exception("Rollback delete_actor failed for %s", actor_name)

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
        matched_template: ActorTemplateInfo | None = next(
            (t for t in self._template_cache if t.name == chosen_template), None
        )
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
        egress_applied = False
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
                await self._rollback_actor(actor_name, delete_egress=False)
                return web.json_response(
                    {"error": f"Failed to apply egress policy: {exc}"}, status=502
                )
            except BaseException:
                LOGGER.warning(
                    "Session creation interrupted during egress policy setup for %s; rolling back actor",
                    actor_name,
                )
                await self._rollback_actor(actor_name, delete_egress=False)
                raise
            egress_applied = True
            apply_egress_policy_ms = round((time.monotonic() - t_egress) * 1000.0, 2)

        now = self.clock()
        try:
            session = self.store.create_session(
                session_id=session_id,
                title=title,
                actor_name=actor_name,
                now=now,
                last_state=ACTOR_STATE_SUSPENDED,
                actor_template=chosen_template,
            )
        except Exception as exc:
            LOGGER.error(
                "Failed to persist session %s for actor %s; rolling back actor: %s",
                session_id,
                actor_name,
                exc,
            )
            await self._rollback_actor(actor_name, delete_egress=egress_applied)
            return web.json_response(
                {"error": f"Failed to persist session: {exc}"}, status=500
            )
        except BaseException:
            await self._rollback_actor(actor_name, delete_egress=egress_applied)
            raise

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
                self._mark_actor_mutated(actor_name)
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

        model_name = await self._resolve_session_model_name(session)
        # Re-check session & lifecycle state in case template discovery yielded.
        session = self.store.get_session(session_id)
        if session is None:
            return web.json_response({"error": "Session not found"}, status=404)
        busy_op = self.get_lifecycle_op(actor_name)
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
        # Post-wake failures must reconcile via live polling rather than snapping back
        # to SUSPENDED or leaving RESUMING stuck once inflight drops to 0.
        failure_state = (
            ACTOR_STATE_UNKNOWN
            if (
                was_suspended
                or prior_state in _SUSPENDED_LIKE_STATES
                or prior_state == ACTOR_STATE_RESUMING
            )
            else prior_state
        )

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
                if remaining == 0 and applied_state is None:
                    cached_now = self._actor_cache.get(actor_name)
                    if (
                        cached_now is not None
                        and cached_now.state == ACTOR_STATE_RESUMING
                        and self.store.get_session(session_id) is not None
                    ):
                        applied_state = ACTOR_STATE_UNKNOWN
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
                return await handle_post_message_stream(
                    self,
                    request=request,
                    session_id=session_id,
                    session=session,
                    actor_name=actor_name,
                    content=content,
                    model_name=model_name,
                    objective=objective,
                    api_key=api_key,
                    user_msg=user_msg,
                    was_suspended=was_suspended,
                    prior_state=prior_state,
                    failure_state=failure_state,
                    now=now,
                    t0=t0,
                    release_inflight=_release_inflight,
                    apply_security_headers=_apply_security_headers,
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
                    "model": model_name,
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
                    _release_inflight(failure_state)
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
                _release_inflight(failure_state)
                return web.json_response(
                    {"error": f"Router request failed: {exc}", "user_message": user_msg},
                    status=502,
                )
        finally:
            _release_inflight()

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
        raw_sessions = self.store.list_sessions()
        actors_task = self.refresh_actor_states(
            allow_stale=False, use_ttl=True, sessions=raw_sessions
        )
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
        if self._actor_refresh_task is not None and not self._actor_refresh_task.done():
            self._actor_refresh_task.cancel()
            try:
                await self._actor_refresh_task
            except (asyncio.CancelledError, Exception):
                pass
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


@web.middleware
async def csrf_middleware(
    request: web.Request, handler
) -> web.StreamResponse:
    """Reject cross-origin or unheadered state-mutating requests (CSRF protection)."""
    if request.method in ("GET", "HEAD"):
        return await handler(request)

    if (request.headers.get("X-Gateway-Request") or "").strip() != "1":
        return web.json_response(
            {"error": "Missing or invalid X-Gateway-Request header"}, status=403
        )

    sec_fetch_site = request.headers.get("Sec-Fetch-Site")
    if sec_fetch_site is not None and sec_fetch_site.strip().lower() != "same-origin":
        return web.json_response(
            {"error": "Cross-origin request rejected (Sec-Fetch-Site)"}, status=403
        )

    origin = request.headers.get("Origin")
    if origin is not None:
        raw_origin = origin.strip()
        if not raw_origin or raw_origin.lower() == "null":
            return web.json_response(
                {"error": "Cross-origin request rejected (null Origin)"}, status=403
            )
        parsed = urllib.parse.urlparse(raw_origin)
        target_host = (
            (request.headers.get("X-Forwarded-Host") or request.host or "")
            .split(",")[0]
            .strip()
            .lower()
        )
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.netloc
            or not target_host
            or parsed.netloc.lower() != target_host
        ):
            return web.json_response(
                {"error": "Cross-origin request rejected (Origin mismatch)"}, status=403
            )
        fwd_proto = (
            (request.headers.get("X-Forwarded-Proto") or request.scheme or "")
            .split(",")[0]
            .strip()
            .lower()
        )
        if fwd_proto == "https" and parsed.scheme != "https":
            return web.json_response(
                {"error": "Cross-origin request rejected (Origin scheme)"}, status=403
            )

    has_body = (
        int(request.headers.get("Content-Length") or "0") > 0
        or "transfer-encoding" in {k.lower() for k in request.headers}
    )
    if has_body and "Content-Type" in request.headers:
        ctype = request.content_type.lower()
        if ctype != "application/json" and not ctype.endswith("+json"):
            return web.json_response(
                {"error": "Content-Type must be application/json"}, status=415
            )

    return await handler(request)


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
    app = web.Application(middlewares=[security_headers_middleware, csrf_middleware])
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
    if _STATIC_DIR.is_dir():
        app.router.add_static("/static", _STATIC_DIR)

    if start_background_tasks:
        app.on_startup.append(gateway.on_startup)
    else:
        async def _init_client_only(a: web.Application) -> None:
            gateway._http_client = aiohttp.ClientSession()

        app.on_startup.append(_init_client_only)
    app.on_cleanup.append(gateway.on_cleanup)
    return app
