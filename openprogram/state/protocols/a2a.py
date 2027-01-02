"""Durable tenant-scoped Agent2Agent (A2A v0.3/v1.0) tasks & push configs store."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    open_relational_store,
)

A2A_TASK_STATES = frozenset({
    "submitted",
    "working",
    "input-required",
    "completed",
    "failed",
    "canceled",
    "rejected",
    "auth-required",
})
A2A_TERMINAL_STATES = frozenset({"completed", "failed", "canceled", "rejected"})
_MAX_HISTORY = 200
_MAX_ARTIFACTS = 100
MAX_PUSH_CONFIGS_PER_TASK = 10
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_SQL_V1 = """
CREATE TABLE IF NOT EXISTS a2a_tasks (
    task_id TEXT PRIMARY KEY,
    context_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    org_id TEXT,
    owner_principal_id TEXT NOT NULL,
    agent_id TEXT,
    state TEXT NOT NULL,
    status_message_json TEXT,
    history_json TEXT NOT NULL DEFAULT '[]',
    artifacts_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_a2a_tasks_ws_updated
    ON a2a_tasks(workspace_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_a2a_tasks_context
    ON a2a_tasks(context_id, created_at ASC);

CREATE TABLE IF NOT EXISTS a2a_push_configs (
    config_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    org_id TEXT,
    url TEXT NOT NULL,
    token TEXT,
    auth_schemes_json TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_a2a_push_task
    ON a2a_push_configs(task_id);
"""

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create a2a_tasks and a2a_push_configs tables",
        sql_sqlite=_SQL_V1,
    ),
)


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class A2ATaskRecord:
    task_id: str
    context_id: str
    workspace_id: str
    org_id: str | None
    owner_principal_id: str
    agent_id: str | None
    state: str
    status_message: dict[str, Any] | None
    history: tuple[dict[str, Any], ...]
    artifacts: tuple[dict[str, Any], ...]
    metadata: dict[str, Any]
    created_at: float
    updated_at: float
    # Authority of whoever sent the message being handled. Never stored: another
    # caller may send the next one.
    caller: dict[str, Any] | None = None

    def to_a2a_task_dict(self, *, history_length: int | None = None) -> dict[str, Any]:
        status: dict[str, Any] = {
            "state": self.state,
            "timestamp": _iso_utc(self.updated_at),
        }
        if self.status_message is not None:
            status["message"] = self.status_message
        hist = list(self.history)
        if history_length is not None:
            hl = max(0, int(history_length))
            hist = hist[-hl:] if hl > 0 else []
        doc: dict[str, Any] = {
            "id": self.task_id,
            "contextId": self.context_id,
            "status": status,
            "artifacts": list(self.artifacts),
            "history": hist,
            "metadata": dict(self.metadata),
            "kind": "task",
        }
        return doc


@dataclass(frozen=True)
class A2APushConfig:
    config_id: str
    task_id: str
    workspace_id: str
    org_id: str | None
    url: str
    token: str | None
    auth_schemes: tuple[str, ...]
    created_at: float

    def to_a2a_dict(self, *, include_token: bool = False) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "id": self.config_id,
            "taskId": self.task_id,
            "url": self.url,
        }
        if self.auth_schemes:
            doc["authentication"] = {"schemes": list(self.auth_schemes)}
        if include_token and self.token:
            doc["token"] = self.token
        return doc


class A2AStore:
    """Thread-safe RelationalStore for A2A task lifecycles & push configurations."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        resolved = db_path or (get_state_dir() / "agents" / "a2a_tasks.db")
        self.db_path = resolved
        if store is not None:
            self._store = store
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            self._store = open_relational_store("a2a_tasks", resolved)
        self._store.apply_migrations("a2a_tasks", _MIGRATIONS)

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _row_to_task(row: Any) -> A2ATaskRecord:
        sm_raw = row["status_message_json"]
        sm = json.loads(str(sm_raw)) if sm_raw else None
        hist = json.loads(str(row["history_json"] or "[]"))
        arts = json.loads(str(row["artifacts_json"] or "[]"))
        meta = json.loads(str(row["metadata_json"] or "{}"))
        return A2ATaskRecord(
            task_id=str(row["task_id"]),
            context_id=str(row["context_id"]),
            workspace_id=str(row["workspace_id"]),
            org_id=str(row["org_id"]) if row["org_id"] is not None else None,
            owner_principal_id=str(row["owner_principal_id"]),
            agent_id=str(row["agent_id"]) if row["agent_id"] is not None else None,
            state=str(row["state"]),
            status_message=sm if isinstance(sm, dict) else None,
            history=tuple(hist if isinstance(hist, list) else ()),
            artifacts=tuple(arts if isinstance(arts, list) else ()),
            metadata=meta if isinstance(meta, dict) else {},
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _row_to_push(row: Any) -> A2APushConfig:
        schemes = json.loads(str(row["auth_schemes_json"] or "[]"))
        return A2APushConfig(
            config_id=str(row["config_id"]),
            task_id=str(row["task_id"]),
            workspace_id=str(row["workspace_id"]),
            org_id=str(row["org_id"]) if row["org_id"] is not None else None,
            url=str(row["url"]),
            token=str(row["token"]) if row["token"] is not None else None,
            auth_schemes=tuple(str(s) for s in schemes) if isinstance(schemes, list) else (),
            created_at=float(row["created_at"]),
        )

    @staticmethod
    def _tenant_allowed(
        rec_ws: str,
        rec_org: str | None,
        *,
        workspace_id: str | None,
        org_id: str | None,
        is_owner: bool,
    ) -> bool:
        if is_owner:
            return True
        if not workspace_id or rec_ws != workspace_id:
            return False
        if rec_org is not None and org_id is not None and rec_org != org_id:
            return False
        if rec_org is not None and org_id is None:
            return False
        return True

    def create_task(
        self,
        *,
        workspace_id: str = "default",
        org_id: str | None = None,
        owner_principal_id: str = "owner/local",
        context_id: str | None = None,
        task_id: str | None = None,
        agent_id: str | None = None,
        initial_message: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> A2ATaskRecord:
        tid = str(task_id or "").strip() or f"a2a_{secrets.token_urlsafe(12)}"
        if not _TASK_ID_RE.fullmatch(tid):
            raise ValueError("invalid A2A task_id format")
        cid = str(context_id or "").strip() or f"ctx_{secrets.token_urlsafe(12)}"
        hist = [initial_message] if initial_message is not None else []
        now = time.time()
        with self._lock, self._store.transaction():
            existing = self._store.fetchone("SELECT task_id FROM a2a_tasks WHERE task_id = ?", (tid,))
            if existing is not None:
                raise ValueError(f"task_id already exists: {tid!r}")
            self._store.execute(
                """
                INSERT INTO a2a_tasks (
                    task_id, context_id, workspace_id, org_id, owner_principal_id,
                    agent_id, state, status_message_json, history_json, artifacts_json,
                    metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'submitted', NULL, ?, '[]', ?, ?, ?)
                """,
                (
                    tid,
                    cid,
                    str(workspace_id or "default"),
                    org_id,
                    str(owner_principal_id or "owner/local"),
                    agent_id,
                    json.dumps(hist, ensure_ascii=False),
                    json.dumps(dict(metadata or {}), ensure_ascii=False),
                    now,
                    now,
                ),
            )
            row = self._store.fetchone("SELECT * FROM a2a_tasks WHERE task_id = ?", (tid,))
        assert row is not None
        return self._row_to_task(row)

    def get_task(
        self,
        task_id: str,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
        is_owner: bool = False,
    ) -> tuple[A2ATaskRecord | None, int]:
        tid = str(task_id or "").strip()
        if not tid:
            return None, 404
        with self._lock:
            row = self._store.fetchone("SELECT * FROM a2a_tasks WHERE task_id = ?", (tid,))
        if row is None:
            return None, 404
        rec = self._row_to_task(row)
        if not self._tenant_allowed(
            rec.workspace_id,
            rec.org_id,
            workspace_id=workspace_id,
            org_id=org_id,
            is_owner=is_owner,
        ):
            return None, 403
        return rec, 0

    def list_tasks(
        self,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
        is_owner: bool = False,
        context_id: str | None = None,
        state: str | None = None,
        limit: int = 50,
    ) -> list[A2ATaskRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if not is_owner:
            clauses.append("workspace_id = ?")
            params.append(str(workspace_id or "default"))
            if org_id is not None:
                clauses.append("(org_id IS NULL OR org_id = ?)")
                params.append(org_id)
            else:
                clauses.append("org_id IS NULL")
        elif workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        if context_id is not None:
            clauses.append("context_id = ?")
            params.append(context_id)
        if state is not None:
            clauses.append("state = ?")
            params.append(state)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        eff_limit = max(1, min(200, int(limit)))
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM a2a_tasks {where} ORDER BY updated_at DESC LIMIT ?",
                (*params, eff_limit),
            )
        return [self._row_to_task(r) for r in rows]

    def transition_task(
        self,
        task_id: str,
        *,
        state: str,
        status_message: dict[str, Any] | None = None,
        append_history: dict[str, Any] | None = None,
        append_artifact: dict[str, Any] | None = None,
        metadata_patch: dict[str, Any] | None = None,
    ) -> A2ATaskRecord | None:
        if state not in A2A_TASK_STATES:
            raise ValueError(f"invalid A2A task state: {state!r}")
        now = time.time()
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM a2a_tasks WHERE task_id = ?", (task_id,))
            if row is None:
                return None
            cur_state = str(row["state"])
            if cur_state in A2A_TERMINAL_STATES:
                return None
            hist = json.loads(str(row["history_json"] or "[]"))
            if not isinstance(hist, list):
                hist = []
            if append_history is not None:
                hist.append(append_history)
                if len(hist) > _MAX_HISTORY:
                    hist = hist[-_MAX_HISTORY:]
            arts = json.loads(str(row["artifacts_json"] or "[]"))
            if not isinstance(arts, list):
                arts = []
            if append_artifact is not None:
                arts.append(append_artifact)
                if len(arts) > _MAX_ARTIFACTS:
                    arts = arts[-_MAX_ARTIFACTS:]
            sm_json = json.dumps(status_message, ensure_ascii=False) if status_message is not None else row["status_message_json"]
            meta_json = row["metadata_json"]
            if metadata_patch is not None:
                try:
                    raw_meta = json.loads(str(row["metadata_json"] or "{}"))
                    meta = raw_meta if isinstance(raw_meta, dict) else {}
                except (TypeError, ValueError):
                    meta = {}
                for k, v in metadata_patch.items():
                    if v is None:
                        meta.pop(k, None)
                    else:
                        meta[k] = v
                meta_json = json.dumps(meta, ensure_ascii=False)
            cur = self._store.execute(
                """
                UPDATE a2a_tasks
                SET state = ?, status_message_json = ?, history_json = ?, artifacts_json = ?, metadata_json = ?, updated_at = ?
                WHERE task_id = ? AND state NOT IN ('completed', 'failed', 'canceled', 'rejected')
                """,
                (state, sm_json, json.dumps(hist, ensure_ascii=False), json.dumps(arts, ensure_ascii=False), meta_json, now, task_id),
            )
            if cur.rowcount != 1:
                return None
            updated = self._store.fetchone("SELECT * FROM a2a_tasks WHERE task_id = ?", (task_id,))
        return self._row_to_task(updated) if updated is not None else None

    def cancel_task(
        self,
        task_id: str,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
        is_owner: bool = False,
    ) -> tuple[A2ATaskRecord | None, int]:
        rec, err = self.get_task(task_id, workspace_id=workspace_id, org_id=org_id, is_owner=is_owner)
        if err:
            return None, err
        assert rec is not None
        if rec.state in A2A_TERMINAL_STATES:
            return None, 409
        updated = self.transition_task(
            task_id,
            state="canceled",
            status_message={"role": "agent", "parts": [{"kind": "text", "text": "Task canceled"}]},
            metadata_patch={"pending_wait": None},
        )
        if updated is None:
            return None, 409
        return updated, 0

    def set_push_config(
        self,
        task_id: str,
        *,
        url: str,
        token: str | None = None,
        auth_schemes: list[str] | tuple[str, ...] = (),
        workspace_id: str = "default",
        org_id: str | None = None,
        is_owner: bool = False,
        config_id: str | None = None,
    ) -> tuple[A2APushConfig | None, int]:
        rec, err = self.get_task(task_id, workspace_id=workspace_id, org_id=org_id, is_owner=is_owner)
        if err:
            return None, err
        assert rec is not None
        cid = str(config_id or "").strip() or f"pc_{secrets.token_urlsafe(10)}"
        now = time.time()
        schemes = [str(s) for s in auth_schemes if isinstance(s, str) and s.strip()]
        with self._lock, self._store.transaction():
            existing = self._store.fetchone(
                "SELECT task_id, workspace_id FROM a2a_push_configs WHERE config_id = ?",
                (cid,),
            )
            if existing is not None:
                if str(existing["task_id"]) != rec.task_id or str(existing["workspace_id"]) != rec.workspace_id:
                    return None, 403
            else:
                cnt_row = self._store.fetchone(
                    "SELECT COUNT(*) AS cnt FROM a2a_push_configs WHERE task_id = ?",
                    (rec.task_id,),
                )
                if cnt_row is not None and int(cnt_row["cnt"]) >= MAX_PUSH_CONFIGS_PER_TASK:
                    raise ValueError("maximum push notification configs reached for task")
            cur = self._store.execute(
                """
                INSERT INTO a2a_push_configs (config_id, task_id, workspace_id, org_id, url, token, auth_schemes_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(config_id) DO UPDATE SET
                    url = excluded.url,
                    token = excluded.token,
                    auth_schemes_json = excluded.auth_schemes_json
                WHERE a2a_push_configs.task_id = excluded.task_id
                  AND a2a_push_configs.workspace_id = excluded.workspace_id
                """,
                (cid, rec.task_id, rec.workspace_id, rec.org_id, url, token, json.dumps(schemes), now),
            )
            if cur.rowcount != 1:
                return None, 403
            row = self._store.fetchone("SELECT * FROM a2a_push_configs WHERE config_id = ?", (cid,))
        return (self._row_to_push(row) if row is not None else None), 0

    def list_push_configs(
        self,
        task_id: str,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
        is_owner: bool = False,
    ) -> tuple[list[A2APushConfig], int]:
        rec, err = self.get_task(task_id, workspace_id=workspace_id, org_id=org_id, is_owner=is_owner)
        if err:
            return [], err
        assert rec is not None
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM a2a_push_configs WHERE task_id = ? ORDER BY created_at ASC",
                (rec.task_id,),
            )
        return [self._row_to_push(r) for r in rows], 0

    def delete_push_config(
        self,
        task_id: str,
        config_id: str,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
        is_owner: bool = False,
    ) -> tuple[bool, int]:
        rec, err = self.get_task(task_id, workspace_id=workspace_id, org_id=org_id, is_owner=is_owner)
        if err:
            return False, err
        assert rec is not None
        with self._lock, self._store.transaction():
            cur = self._store.execute(
                "DELETE FROM a2a_push_configs WHERE task_id = ? AND config_id = ?",
                (rec.task_id, str(config_id or "").strip()),
            )
        return cur.rowcount > 0, 0


_DEFAULT_STORE: A2AStore | None = None
_STORE_LOCK = threading.Lock()


def get_a2a_store() -> A2AStore:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = A2AStore()
        return _DEFAULT_STORE


def reset_a2a_store() -> None:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is not None:
            try:
                _DEFAULT_STORE.close()
            finally:
                _DEFAULT_STORE = None


__all__ = [
    "A2APushConfig",
    "A2AStore",
    "A2ATaskRecord",
    "A2A_TASK_STATES",
    "A2A_TERMINAL_STATES",
    "get_a2a_store",
    "reset_a2a_store",
]
