"""The pull requests under automatic repair, in SQLite."""
from __future__ import annotations

import contextlib
import json
import math
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Iterator, Mapping

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state import work
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    open_relational_store,
)

VALID_FORGE_PROVIDERS = frozenset({"github_app", "gitlab"})
VALID_BINDING_STATUSES = frozenset({"active", "escalated", "merged", "closed"})

_SQL_V1_SQLITE = """
CREATE TABLE IF NOT EXISTS forge_installations (
    installation_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    org_id TEXT,
    provider TEXT NOT NULL,
    external_account TEXT NOT NULL DEFAULT '',
    api_base_url TEXT NOT NULL DEFAULT '',
    secret_ref_id TEXT NOT NULL DEFAULT '',
    webhook_secret_ref_id TEXT NOT NULL DEFAULT '',
    repo_allowlist_json TEXT NOT NULL DEFAULT '[]',
    policy_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_forge_inst_ws_prov
    ON forge_installations(workspace_id, provider, status);

CREATE TABLE IF NOT EXISTS forge_pr_bindings (
    binding_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    org_id TEXT,
    installation_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    repo_full_name TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    branch TEXT NOT NULL,
    base_branch TEXT NOT NULL DEFAULT 'main',
    head_sha TEXT NOT NULL DEFAULT '',
    repo_path TEXT NOT NULL DEFAULT '',
    session_id TEXT,
    sandbox_id TEXT,
    watchdog_run_id TEXT,
    check_run_id TEXT,
    preview_url TEXT NOT NULL DEFAULT '',
    parent_binding_id TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(workspace_id, installation_id, repo_full_name, pr_number)
);
CREATE INDEX IF NOT EXISTS idx_forge_pr_ws_status
    ON forge_pr_bindings(workspace_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_forge_pr_watchdog
    ON forge_pr_bindings(watchdog_run_id);
CREATE INDEX IF NOT EXISTS idx_forge_pr_parent
    ON forge_pr_bindings(parent_binding_id);

CREATE TABLE IF NOT EXISTS forge_event_cursors (
    delivery_key TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    provider TEXT NOT NULL,
    event_type TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_forge_evt_created
    ON forge_event_cursors(created_at DESC);
"""

_SQL_V2_SQLITE = """
CREATE TABLE IF NOT EXISTS forge_webhook_jobs (
    job_id TEXT PRIMARY KEY,
    delivery_key TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    installation_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    event_type TEXT NOT NULL,
    headers_json TEXT NOT NULL DEFAULT '{}',
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    worker_id TEXT,
    lease_expires_at REAL,
    next_run_at REAL NOT NULL,
    result_json TEXT,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_forge_wh_jobs_due
    ON forge_webhook_jobs(status, next_run_at ASC);
CREATE INDEX IF NOT EXISTS idx_forge_wh_jobs_ws_created
    ON forge_webhook_jobs(workspace_id, created_at DESC);
"""

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create forge_installations, forge_pr_bindings, and forge_event_cursors",
        sql_sqlite=_SQL_V1_SQLITE,
    ),
    SchemaMigration(
        version=2,
        description="create durable forge_webhook_jobs queue",
        sql_sqlite=_SQL_V2_SQLITE,
    ),
)

_STORE_LOCK = threading.Lock()
_DEFAULT_FORGE_STORE: ForgeConnectionStore | None = None


def _finite_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _decode_json(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, type(default)):
        return raw
    if isinstance(raw, str):
        try:
            decoded = json.loads(raw)
            return decoded if isinstance(decoded, type(default)) else default
        except ValueError:
            return default
    return default


def _binding_status(raw: str) -> str:
    status = str(raw or "").strip().lower()
    if status not in VALID_BINDING_STATUSES:
        raise ValueError(f"unsupported binding status: {raw!r}")
    return status


class ForgeConnectionStore:
    """Thread-safe repository of the pull requests under repair, one binding each."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        if store is not None:
            self._store = store
        else:
            resolved = Path(db_path) if db_path is not None else self._default_path()
            resolved.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            self._store = open_relational_store("forge_connections", resolved)
        self._store.apply_migrations("forge_connections", _MIGRATIONS)

    @contextlib.contextmanager
    def _adding_work(self) -> Iterator[None]:
        """A transaction that may leave work for the control plane, which is told once it is committed."""
        with self._lock, self._store.transaction():
            yield
        work.added(work.FORGE)

    @staticmethod
    def _default_path() -> Path:
        return get_state_dir() / "forge" / "forge_connections.sqlite"

    @staticmethod
    def _row_to_binding(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "binding_id": str(row["binding_id"]),
            "workspace_id": str(row["workspace_id"]),
            "installation_id": str(row["installation_id"]),
            "provider": str(row["provider"]),
            "repo_full_name": str(row["repo_full_name"]),
            "pr_number": int(row["pr_number"]),
            "branch": str(row["branch"]),
            "base_branch": str(row["base_branch"] or "main"),
            "head_sha": str(row["head_sha"] or ""),
            "repo_path": str(row["repo_path"] or ""),
            "session_id": row.get("session_id"),
            "watchdog_run_id": row.get("watchdog_run_id"),
            "status": str(row["status"] or "active"),
            "metadata": _decode_json(row.get("metadata_json"), {}),
            "created_at": _finite_float(row.get("created_at"), 0.0),
            "updated_at": _finite_float(row.get("updated_at"), 0.0),
        }

    def upsert_pr_binding(
        self,
        *,
        workspace_id: str = "default",
        installation_id: str,
        provider: str,
        repo_full_name: str,
        pr_number: int,
        branch: str,
        base_branch: str = "main",
        head_sha: str = "",
        repo_path: str = "",
        session_id: str | None = None,
        watchdog_run_id: str | None = None,
        status: str = "active",
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        ws = str(workspace_id or "default").strip() or "default"
        prov = str(provider or "").strip().lower()
        if prov not in VALID_FORGE_PROVIDERS:
            raise ValueError(f"unsupported forge provider: {provider!r}")
        eff_status = _binding_status(status)
        repo = str(repo_full_name or "").strip()
        br = str(branch or "").strip()
        if not repo or not br:
            raise ValueError("repo_full_name and branch are required")
        if isinstance(pr_number, bool) or int(pr_number) <= 0:
            raise ValueError("pr_number must be a positive integer")
        base = str(base_branch or "main").strip() or "main"
        head = str(head_sha or "").strip()[:128]
        path = str(repo_path or "").strip()
        ts = time.time()

        with self._adding_work():
            existing = self.find_pr_binding_by_pr(installation_id, repo, int(pr_number), workspace_id=ws)
            if existing is not None:
                bid = existing["binding_id"]
                self._store.execute(
                    "UPDATE forge_pr_bindings SET branch = ?, base_branch = ?, head_sha = ?, repo_path = ?, "
                    "session_id = ?, watchdog_run_id = ?, status = ?, metadata_json = ?, updated_at = ? "
                    "WHERE binding_id = ?",
                    (
                        br,
                        base,
                        head or existing["head_sha"],
                        path or existing["repo_path"],
                        session_id if session_id is not None else existing["session_id"],
                        watchdog_run_id if watchdog_run_id is not None else existing["watchdog_run_id"],
                        eff_status,
                        json.dumps({**existing["metadata"], **(metadata or {})}),
                        ts,
                        bid,
                    ),
                )
            else:
                bid = f"fpb_{secrets.token_hex(8)}"
                self._store.execute(
                    "INSERT INTO forge_pr_bindings ("
                    "binding_id, workspace_id, installation_id, provider, repo_full_name, "
                    "pr_number, branch, base_branch, head_sha, repo_path, session_id, "
                    "watchdog_run_id, status, metadata_json, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        bid,
                        ws,
                        installation_id,
                        prov,
                        repo,
                        int(pr_number),
                        br,
                        base,
                        head,
                        path,
                        session_id,
                        watchdog_run_id,
                        eff_status,
                        json.dumps(dict(metadata or {})),
                        ts,
                        ts,
                    ),
                )
            doc = self.get_pr_binding(bid)
            assert doc is not None
            return doc

    def get_pr_binding(self, binding_id: str) -> dict[str, Any] | None:
        row = self._store.fetchone("SELECT * FROM forge_pr_bindings WHERE binding_id = ?", (binding_id,))
        return self._row_to_binding(row) if row is not None else None

    def find_pr_binding_by_pr(
        self,
        installation_id: str,
        repo_full_name: str,
        pr_number: int,
        *,
        workspace_id: str,
    ) -> dict[str, Any] | None:
        row = self._store.fetchone(
            "SELECT * FROM forge_pr_bindings WHERE workspace_id = ? AND installation_id = ? "
            "AND repo_full_name = ? AND pr_number = ?",
            (workspace_id, installation_id, repo_full_name, int(pr_number)),
        )
        return self._row_to_binding(row) if row is not None else None

    def list_pr_bindings(
        self,
        *,
        installation_id: str | None = None,
        status: str,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        where, params = "status = ?", [status]
        if installation_id is not None:
            where += " AND installation_id = ?"
            params.append(installation_id)
        rows = self._store.fetchall(
            f"SELECT * FROM forge_pr_bindings WHERE {where} ORDER BY updated_at DESC LIMIT ?",
            (*params, max(1, min(int(limit), 500))),
        )
        return [self._row_to_binding(r) for r in rows]

    def update_pr_binding(
        self,
        binding_id: str,
        *,
        head_sha: str | None = None,
        status: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        sets, params = ["updated_at = ?"], [time.time()]
        if head_sha is not None:
            sets.append("head_sha = ?")
            params.append(str(head_sha).strip()[:128])
        if status is not None:
            sets.append("status = ?")
            params.append(_binding_status(status))
        if metadata is not None:
            sets.append("metadata_json = ?")
            params.append(json.dumps(dict(metadata)))
        with self._adding_work():
            self._store.execute(
                f"UPDATE forge_pr_bindings SET {', '.join(sets)} WHERE binding_id = ?", (*params, binding_id))
            return self.get_pr_binding(binding_id)


def has_initialized_forge_store() -> bool:
    """Return True if forge connections store singleton or DB exists (avoids cold SQLite creation)."""
    if _DEFAULT_FORGE_STORE is not None:
        return True
    return ForgeConnectionStore._default_path().exists()


def get_forge_connection_store() -> ForgeConnectionStore:
    global _DEFAULT_FORGE_STORE
    with _STORE_LOCK:
        if _DEFAULT_FORGE_STORE is None:
            _DEFAULT_FORGE_STORE = ForgeConnectionStore()
        return _DEFAULT_FORGE_STORE


def reset_forge_connection_store() -> None:
    global _DEFAULT_FORGE_STORE
    with _STORE_LOCK:
        _DEFAULT_FORGE_STORE = None


__all__ = [
    "ForgeConnectionStore",
    "VALID_BINDING_STATUSES",
    "VALID_FORGE_PROVIDERS",
    "get_forge_connection_store",
    "has_initialized_forge_store",
    "reset_forge_connection_store",
]
