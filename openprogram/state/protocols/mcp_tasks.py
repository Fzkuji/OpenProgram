"""Durable MCP 2025-11-25 Task state store (working/input_required/completed/failed/cancelled)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import threading
import time
from typing import Any

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

MCP_TASK_STATES = frozenset({"working", "input_required", "completed", "failed", "cancelled"})
MCP_TASK_TERMINAL = frozenset({"completed", "failed", "cancelled"})
DEFAULT_TASK_TTL_MS = 300_000
MAX_TASK_TTL_MS = 86_400_000
DEFAULT_POLL_INTERVAL_MS = 500

_SQL_V1 = """
CREATE TABLE IF NOT EXISTS mcp_tasks (
    task_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    workspace_id TEXT,
    org_id TEXT,
    tool_name TEXT NOT NULL,
    status TEXT NOT NULL,
    status_message TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    last_updated_at REAL NOT NULL,
    ttl_ms INTEGER NOT NULL DEFAULT 300000,
    poll_interval_ms INTEGER NOT NULL DEFAULT 500,
    result_json TEXT,
    error_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_mcp_tasks_client_created
    ON mcp_tasks(client_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_mcp_tasks_session
    ON mcp_tasks(session_id);
"""

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create mcp_tasks table",
        sql_sqlite=_SQL_V1,
        sql_postgres=_SQL_V1,
    ),
)


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class MCPTaskRecord:
    task_id: str
    session_id: str
    client_id: str
    workspace_id: str | None
    org_id: str | None
    tool_name: str
    status: str
    status_message: str
    created_at: float
    last_updated_at: float
    ttl_ms: int
    poll_interval_ms: int
    result: dict[str, Any] | None
    error: dict[str, Any] | None

    def to_mcp_task_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "taskId": self.task_id,
            "status": self.status,
            "createdAt": _iso_utc(self.created_at),
            "lastUpdatedAt": _iso_utc(self.last_updated_at),
            "ttl": self.ttl_ms,
            "pollInterval": self.poll_interval_ms,
        }
        if self.status_message:
            doc["statusMessage"] = self.status_message
        return doc


class MCPTaskStore:
    """Thread-safe RelationalStore for long-running MCP tool call tasks."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        resolved = db_path or (get_state_dir() / "run-state" / "mcp_tasks.db")
        self.db_path = resolved
        if store is not None:
            self._store = store
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            self._store = open_relational_store("mcp_tasks", resolved)
        self._store.apply_migrations("mcp_tasks", _MIGRATIONS)

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _row_to_record(row: Any) -> MCPTaskRecord:
        res_raw = row["result_json"]
        err_raw = row["error_json"]
        res = json.loads(str(res_raw)) if res_raw else None
        err = json.loads(str(err_raw)) if err_raw else None
        return MCPTaskRecord(
            task_id=str(row["task_id"]),
            session_id=str(row["session_id"]),
            client_id=str(row["client_id"]),
            workspace_id=str(row["workspace_id"]) if row["workspace_id"] is not None else None,
            org_id=str(row["org_id"]) if row["org_id"] is not None else None,
            tool_name=str(row["tool_name"]),
            status=str(row["status"]),
            status_message=str(row["status_message"] or ""),
            created_at=float(row["created_at"]),
            last_updated_at=float(row["last_updated_at"]),
            ttl_ms=int(row["ttl_ms"]),
            poll_interval_ms=int(row["poll_interval_ms"]),
            result=res if isinstance(res, dict) else None,
            error=err if isinstance(err, dict) else None,
        )

    def create_task(
        self,
        *,
        session_id: str,
        client_id: str,
        tool_name: str,
        workspace_id: str | None = None,
        org_id: str | None = None,
        ttl_ms: int | None = None,
        poll_interval_ms: int | None = None,
        status_message: str = "",
    ) -> MCPTaskRecord:
        tid = f"mcpt_{secrets.token_urlsafe(16)}"
        eff_ttl = DEFAULT_TASK_TTL_MS if ttl_ms is None else max(1000, min(MAX_TASK_TTL_MS, int(ttl_ms)))
        eff_poll = DEFAULT_POLL_INTERVAL_MS if poll_interval_ms is None else max(50, min(60_000, int(poll_interval_ms)))
        now = time.time()
        msg = str(status_message or "")[:512]
        with self._lock, self._store.transaction():
            self._store.execute(
                "DELETE FROM mcp_tasks WHERE ttl_ms > 0 AND (created_at + (ttl_ms / 1000.0)) <= ?",
                (now - 60.0,),
            )
            self._store.execute(
                """
                INSERT INTO mcp_tasks (
                    task_id, session_id, client_id, workspace_id, org_id,
                    tool_name, status, status_message, created_at, last_updated_at,
                    ttl_ms, poll_interval_ms, result_json, error_json
                ) VALUES (?, ?, ?, ?, ?, ?, 'working', ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (tid, session_id, client_id, workspace_id, org_id, tool_name, msg, now, now, eff_ttl, eff_poll),
            )
            row = self._store.fetchone("SELECT * FROM mcp_tasks WHERE task_id = ?", (tid,))
        assert row is not None
        return self._row_to_record(row)

    def get_task(self, task_id: str, *, client_id: str | None = None) -> tuple[MCPTaskRecord | None, int]:
        tid = str(task_id or "").strip()
        if not tid:
            return None, 404
        with self._lock:
            row = self._store.fetchone("SELECT * FROM mcp_tasks WHERE task_id = ?", (tid,))
        if row is None:
            return None, 404
        rec = self._row_to_record(row)
        if rec.ttl_ms > 0 and (rec.created_at + (rec.ttl_ms / 1000.0)) <= time.time():
            return None, 404
        if client_id is not None and rec.client_id != client_id:
            return None, 403
        return rec, 0

    def prune_expired(self) -> int:
        now = time.time()
        with self._lock, self._store.transaction():
            cur = self._store.execute(
                "DELETE FROM mcp_tasks WHERE ttl_ms > 0 AND (created_at + (ttl_ms / 1000.0)) <= ?",
                (now,),
            )
            return int(cur.rowcount or 0)

    def list_tasks(
        self,
        *,
        client_id: str,
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[list[MCPTaskRecord], str | None]:
        eff_limit = max(1, min(100, int(limit)))
        offset = 0
        if cursor is not None and str(cursor).isdigit():
            offset = max(0, int(cursor))
        now = time.time()
        with self._lock:
            rows = self._store.fetchall(
                """
                SELECT * FROM mcp_tasks
                WHERE client_id = ?
                  AND (ttl_ms <= 0 OR (created_at + (ttl_ms / 1000.0)) > ?)
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
                """,
                (client_id, now, eff_limit + 1, offset),
            )
        recs = [self._row_to_record(r) for r in rows[:eff_limit]]
        next_cursor = str(offset + eff_limit) if len(rows) > eff_limit else None
        return recs, next_cursor

    def update_task(
        self,
        task_id: str,
        *,
        status: str,
        status_message: str | None = None,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
    ) -> MCPTaskRecord | None:
        if status not in MCP_TASK_STATES:
            raise ValueError(f"invalid MCP task status: {status!r}")
        now = time.time()
        res_json = json.dumps(result, ensure_ascii=False, default=str) if result is not None else None
        err_json = json.dumps(error, ensure_ascii=False, default=str) if error is not None else None
        with self._lock, self._store.transaction():
            cur = self._store.execute(
                """
                UPDATE mcp_tasks
                SET status = ?,
                    status_message = COALESCE(?, status_message),
                    last_updated_at = ?,
                    result_json = COALESCE(?, result_json),
                    error_json = COALESCE(?, error_json)
                WHERE task_id = ?
                  AND status NOT IN ('completed', 'failed', 'cancelled')
                """,
                (status, status_message[:512] if status_message is not None else None, now, res_json, err_json, task_id),
            )
            row = self._store.fetchone("SELECT * FROM mcp_tasks WHERE task_id = ?", (task_id,))
        if row is None or cur.rowcount == 0:
            return None
        return self._row_to_record(row)

    def cancel_task(self, task_id: str, *, client_id: str) -> tuple[MCPTaskRecord | None, int]:
        tid = str(task_id or "").strip()
        if not tid:
            return None, 404
        now = time.time()
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM mcp_tasks WHERE task_id = ?", (tid,))
            if row is None:
                return None, 404
            rec = self._row_to_record(row)
            if rec.ttl_ms > 0 and (rec.created_at + (rec.ttl_ms / 1000.0)) <= now:
                return None, 404
            if rec.client_id != client_id:
                return None, 403
            if rec.status in MCP_TASK_TERMINAL:
                return None, 409
            cur = self._store.execute(
                """
                UPDATE mcp_tasks
                SET status = 'cancelled', status_message = 'Cancelled by client', last_updated_at = ?
                WHERE task_id = ?
                  AND status NOT IN ('completed', 'failed', 'cancelled')
                  AND (ttl_ms <= 0 OR (created_at + (ttl_ms / 1000.0)) > ?)
                """,
                (now, tid, now),
            )
            if cur.rowcount != 1:
                return None, 409
            updated = self._store.fetchone("SELECT * FROM mcp_tasks WHERE task_id = ?", (tid,))
        return (self._row_to_record(updated) if updated is not None else None), 0


_DEFAULT_STORE: MCPTaskStore | None = None
_STORE_LOCK = threading.Lock()


def get_mcp_task_store() -> MCPTaskStore:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = MCPTaskStore()
        return _DEFAULT_STORE


def reset_mcp_task_store() -> None:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is not None:
            try:
                _DEFAULT_STORE.close()
            finally:
                _DEFAULT_STORE = None


__all__ = [
    "DEFAULT_POLL_INTERVAL_MS",
    "DEFAULT_TASK_TTL_MS",
    "MCPTaskRecord",
    "MCPTaskStore",
    "MCP_TASK_STATES",
    "MCP_TASK_TERMINAL",
    "get_mcp_task_store",
    "reset_mcp_task_store",
]
