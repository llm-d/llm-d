"""SQLite WAL persistence layer for zero-wake session history and turn traces."""

from __future__ import annotations

import pathlib
import sqlite3
from typing import Any

from .config import ACTOR_STATE_SUSPENDED
from .parsers import deserialize_tool_events, serialize_tool_events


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
