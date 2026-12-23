"""SQLite + PostgreSQL dual-dialect store for GitHub App, GitLab, Linear & Jira forge bindings."""
from __future__ import annotations

import contextlib
import json
import math
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Iterator, Mapping, Sequence
from urllib.parse import urlparse

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state import work
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)
from openprogram.state.secrets.removal import remove_secret_values, remove_secrets

DEFAULT_API_BASES: dict[str, str] = {
    "github_app": "https://api.github.com",
    "gitlab": "https://gitlab.com/api/v4",
    "linear": "https://api.linear.app/graphql",
    "jira": "https://api.atlassian.com",
}

VALID_FORGE_PROVIDERS = frozenset(DEFAULT_API_BASES)
VALID_INSTALLATION_STATUSES = frozenset({"active", "disabled", "revoked"})
VALID_BINDING_STATUSES = frozenset({"active", "healing", "passed", "escalated", "merged", "closed"})
VALID_WEBHOOK_JOB_STATUSES = frozenset({"queued", "running", "completed", "dead_letter"})
_SENSITIVE_WEBHOOK_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "x-gitlab-token",
    "x-hub-signature",
    "x-hub-signature-256",
    "linear-signature",
})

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

_SQL_V1_POSTGRES = (
    _SQL_V1_SQLITE
    .replace(" REAL NOT NULL", " DOUBLE PRECISION NOT NULL")
    .replace(" REAL,", " DOUBLE PRECISION,")
    .replace(" REAL\n", " DOUBLE PRECISION\n")
)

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

_SQL_V2_POSTGRES = (
    _SQL_V2_SQLITE
    .replace(" REAL NOT NULL", " DOUBLE PRECISION NOT NULL")
    .replace(" REAL,", " DOUBLE PRECISION,")
    .replace(" REAL\n", " DOUBLE PRECISION\n")
)

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create forge_installations, forge_pr_bindings, and forge_event_cursors",
        sql_sqlite=_SQL_V1_SQLITE,
        sql_postgres=_SQL_V1_POSTGRES,
    ),
    SchemaMigration(
        version=2,
        description="create durable forge_webhook_jobs queue",
        sql_sqlite=_SQL_V2_SQLITE,
        sql_postgres=_SQL_V2_POSTGRES,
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


def _validate_api_base(provider: str, raw_url: str) -> str:
    clean = str(raw_url or "").strip().rstrip("/")
    if not clean:
        return DEFAULT_API_BASES[provider]
    parsed = urlparse(clean)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError("api_base_url must use https:// with a valid host")
    return clean


class ForgeConnectionStore:
    """Thread-safe SQLite + PostgreSQL repository for GitHub App / GitLab / Linear / Jira bindings."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        resolved = Path(db_path) if db_path is not None else self._default_path()
        self.db_path = resolved
        if store is not None:
            self._store = store
        else:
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
    def _row_to_installation(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "installation_id": str(row["installation_id"]),
            "workspace_id": str(row["workspace_id"]),
            "org_id": row["org_id"],
            "provider": str(row["provider"]),
            "external_account": str(row["external_account"] or ""),
            "api_base_url": str(row["api_base_url"] or ""),
            "secret_ref_id": str(row["secret_ref_id"] or ""),
            "webhook_secret_ref_id": str(row["webhook_secret_ref_id"] or ""),
            "repo_allowlist": _decode_json(row.get("repo_allowlist_json"), []),
            "policy": _decode_json(row.get("policy_json"), {}),
            "status": str(row["status"] or "active"),
            "created_at": _finite_float(row.get("created_at"), 0.0),
            "updated_at": _finite_float(row.get("updated_at"), 0.0),
        }

    @staticmethod
    def _row_to_binding(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "binding_id": str(row["binding_id"]),
            "workspace_id": str(row["workspace_id"]),
            "org_id": row["org_id"],
            "installation_id": str(row["installation_id"]),
            "provider": str(row["provider"]),
            "repo_full_name": str(row["repo_full_name"]),
            "pr_number": int(row["pr_number"]),
            "branch": str(row["branch"]),
            "base_branch": str(row["base_branch"] or "main"),
            "head_sha": str(row["head_sha"] or ""),
            "repo_path": str(row["repo_path"] or ""),
            "session_id": row.get("session_id"),
            "sandbox_id": row.get("sandbox_id"),
            "watchdog_run_id": row.get("watchdog_run_id"),
            "check_run_id": row.get("check_run_id"),
            "preview_url": str(row["preview_url"] or ""),
            "parent_binding_id": row.get("parent_binding_id"),
            "status": str(row["status"] or "active"),
            "metadata": _decode_json(row.get("metadata_json"), {}),
            "created_at": _finite_float(row.get("created_at"), 0.0),
            "updated_at": _finite_float(row.get("updated_at"), 0.0),
        }

    def create_installation(
        self,
        *,
        workspace_id: str = "default",
        org_id: str | None = None,
        provider: str,
        external_account: str = "",
        api_base_url: str = "",
        secret_ref_id: str = "",
        webhook_secret_ref_id: str = "",
        repo_allowlist: Sequence[str] = (),
        policy: Mapping[str, Any] | None = None,
        status: str = "active",
        installation_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ws = str(workspace_id or "default").strip() or "default"
        prov = str(provider or "").strip().lower()
        if prov not in VALID_FORGE_PROVIDERS:
            raise ValueError(f"unsupported forge provider: {provider!r}")
        eff_status = str(status or "active").strip().lower()
        if eff_status not in VALID_INSTALLATION_STATUSES:
            raise ValueError(f"unsupported installation status: {status!r}")
        base_url = _validate_api_base(prov, api_base_url)
        allow = [str(r).strip() for r in repo_allowlist if str(r).strip()][:128]
        pol = dict(policy or {})
        iid = str(installation_id or "").strip() or f"fi_{secrets.token_hex(8)}"
        ts = float(now if now is not None else time.time())
        with self._lock, self._store.transaction():
            self._store.execute(
                "INSERT INTO forge_installations ("
                "installation_id, workspace_id, org_id, provider, external_account, "
                "api_base_url, secret_ref_id, webhook_secret_ref_id, repo_allowlist_json, "
                "policy_json, status, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    iid,
                    ws,
                    org_id,
                    prov,
                    str(external_account or "").strip()[:256],
                    base_url,
                    str(secret_ref_id or "").strip()[:128],
                    str(webhook_secret_ref_id or "").strip()[:128],
                    json.dumps(allow),
                    json.dumps(pol),
                    eff_status,
                    ts,
                    ts,
                ),
            )
            doc = self.get_installation(iid, workspace_id=ws)
            assert doc is not None
            return doc

    def get_installation(self, installation_id: str, *, workspace_id: str | None = None) -> dict[str, Any] | None:
        if workspace_id is not None:
            row = self._store.fetchone(
                "SELECT * FROM forge_installations WHERE installation_id = ? AND workspace_id = ?",
                (installation_id, workspace_id),
            )
        else:
            row = self._store.fetchone(
                "SELECT * FROM forge_installations WHERE installation_id = ?",
                (installation_id,),
            )
        return self._row_to_installation(row) if row is not None else None

    def list_installations(
        self,
        *,
        workspace_id: str | None = None,
        provider: str | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        if provider is not None:
            clauses.append("provider = ?")
            params.append(str(provider).strip().lower())
        if status is not None:
            clauses.append("status = ?")
            params.append(str(status).strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(int(limit), 500))
        off = max(0, int(offset))
        params.append(lim)
        if off > 0:
            params.append(off)
            sql = f"SELECT * FROM forge_installations {where} ORDER BY created_at DESC LIMIT ? OFFSET ?"
        else:
            sql = f"SELECT * FROM forge_installations {where} ORDER BY created_at DESC LIMIT ?"
        rows = self._store.fetchall(sql, tuple(params))
        return [self._row_to_installation(r) for r in rows]

    def update_installation(
        self,
        installation_id: str,
        *,
        workspace_id: str | None = None,
        external_account: str | None = None,
        api_base_url: str | None = None,
        secret_ref_id: str | None = None,
        webhook_secret_ref_id: str | None = None,
        repo_allowlist: Sequence[str] | None = None,
        policy: Mapping[str, Any] | None = None,
        status: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        ts = float(now if now is not None else time.time())
        with self._lock, self._store.transaction():
            existing = self.get_installation(installation_id, workspace_id=workspace_id)
            if existing is None:
                return None
            sets = ["updated_at = ?"]
            params: list[Any] = [ts]
            if external_account is not None:
                sets.append("external_account = ?")
                params.append(str(external_account).strip()[:256])
            if api_base_url is not None:
                sets.append("api_base_url = ?")
                params.append(_validate_api_base(existing["provider"], api_base_url))
            if secret_ref_id is not None:
                sets.append("secret_ref_id = ?")
                params.append(str(secret_ref_id).strip()[:128])
            if webhook_secret_ref_id is not None:
                sets.append("webhook_secret_ref_id = ?")
                params.append(str(webhook_secret_ref_id).strip()[:128])
            if repo_allowlist is not None:
                sets.append("repo_allowlist_json = ?")
                params.append(json.dumps([str(r).strip() for r in repo_allowlist if str(r).strip()][:128]))
            if policy is not None:
                sets.append("policy_json = ?")
                params.append(json.dumps(dict(policy)))
            if status is not None:
                eff_status = str(status).strip().lower()
                if eff_status not in VALID_INSTALLATION_STATUSES:
                    raise ValueError(f"unsupported installation status: {status!r}")
                sets.append("status = ?")
                params.append(eff_status)
            params.append(installation_id)
            where = "installation_id = ?"
            if workspace_id is not None:
                where += " AND workspace_id = ?"
                params.append(workspace_id)
            self._store.execute(f"UPDATE forge_installations SET {', '.join(sets)} WHERE {where}", tuple(params))
            return self.get_installation(installation_id, workspace_id=workspace_id)

    def delete_installation(self, installation_id: str, *, workspace_id: str | None = None) -> bool:
        with self._lock, self._store.transaction():
            if workspace_id is not None:
                row = self._store.fetchone(
                    "SELECT installation_id FROM forge_installations WHERE installation_id = ? AND workspace_id = ?",
                    (installation_id, workspace_id),
                )
            else:
                row = self._store.fetchone(
                    "SELECT installation_id FROM forge_installations WHERE installation_id = ?",
                    (installation_id,),
                )
            if row is None:
                return False
            self._store.execute("DELETE FROM forge_pr_bindings WHERE installation_id = ?", (installation_id,))
            self._store.execute("DELETE FROM forge_installations WHERE installation_id = ?", (installation_id,))
            return True

    def upsert_pr_binding(
        self,
        *,
        workspace_id: str = "default",
        org_id: str | None = None,
        installation_id: str,
        provider: str,
        repo_full_name: str,
        pr_number: int,
        branch: str,
        base_branch: str = "main",
        head_sha: str = "",
        repo_path: str = "",
        session_id: str | None = None,
        sandbox_id: str | None = None,
        watchdog_run_id: str | None = None,
        check_run_id: str | None = None,
        preview_url: str = "",
        parent_binding_id: str | None = None,
        status: str = "active",
        metadata: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ws = str(workspace_id or "default").strip() or "default"
        prov = str(provider or "").strip().lower()
        if prov not in VALID_FORGE_PROVIDERS:
            raise ValueError(f"unsupported forge provider: {provider!r}")
        eff_status = str(status or "active").strip().lower()
        if eff_status not in VALID_BINDING_STATUSES:
            raise ValueError(f"unsupported binding status: {status!r}")
        repo = str(repo_full_name or "").strip()
        br = str(branch or "").strip()
        if not repo or not br:
            raise ValueError("repo_full_name and branch are required")
        if isinstance(pr_number, bool) or int(pr_number) <= 0:
            raise ValueError("pr_number must be a positive integer")
        ts = float(now if now is not None else time.time())

        with self._adding_work():
            existing = self.find_pr_binding_by_pr(installation_id, repo, int(pr_number), workspace_id=ws)
            if existing is not None:
                updated = self._update_pr_binding_in_tx(
                    existing["binding_id"],
                    workspace_id=ws,
                    branch=br,
                    base_branch=base_branch,
                    head_sha=head_sha or existing["head_sha"],
                    repo_path=repo_path or existing["repo_path"],
                    session_id=session_id if session_id is not None else existing["session_id"],
                    sandbox_id=sandbox_id if sandbox_id is not None else existing["sandbox_id"],
                    watchdog_run_id=watchdog_run_id if watchdog_run_id is not None else existing["watchdog_run_id"],
                    check_run_id=check_run_id if check_run_id is not None else existing["check_run_id"],
                    preview_url=preview_url or existing["preview_url"],
                    parent_binding_id=parent_binding_id if parent_binding_id is not None else existing["parent_binding_id"],
                    status=eff_status,
                    metadata={**existing["metadata"], **(dict(metadata) if metadata else {})},
                    now=ts,
                )
                assert updated is not None
                return updated

            bid = f"fpb_{secrets.token_hex(8)}"
            self._store.execute(
                "INSERT INTO forge_pr_bindings ("
                "binding_id, workspace_id, org_id, installation_id, provider, repo_full_name, "
                "pr_number, branch, base_branch, head_sha, repo_path, session_id, sandbox_id, "
                "watchdog_run_id, check_run_id, preview_url, parent_binding_id, status, "
                "metadata_json, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    bid,
                    ws,
                    org_id,
                    installation_id,
                    prov,
                    repo,
                    int(pr_number),
                    br,
                    str(base_branch or "main").strip() or "main",
                    str(head_sha or "").strip()[:128],
                    str(repo_path or "").strip(),
                    session_id,
                    sandbox_id,
                    watchdog_run_id,
                    check_run_id,
                    str(preview_url or "").strip()[:2048],
                    parent_binding_id,
                    eff_status,
                    json.dumps(dict(metadata or {})),
                    ts,
                    ts,
                ),
            )
            doc = self.get_pr_binding(bid, workspace_id=ws)
            assert doc is not None
            return doc

    def get_pr_binding(self, binding_id: str, *, workspace_id: str | None = None) -> dict[str, Any] | None:
        if workspace_id is not None:
            row = self._store.fetchone(
                "SELECT * FROM forge_pr_bindings WHERE binding_id = ? AND workspace_id = ?",
                (binding_id, workspace_id),
            )
        else:
            row = self._store.fetchone(
                "SELECT * FROM forge_pr_bindings WHERE binding_id = ?",
                (binding_id,),
            )
        return self._row_to_binding(row) if row is not None else None

    def find_pr_binding_by_pr(
        self,
        installation_id: str,
        repo_full_name: str,
        pr_number: int,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any] | None:
        if workspace_id is not None:
            row = self._store.fetchone(
                "SELECT * FROM forge_pr_bindings WHERE workspace_id = ? AND installation_id = ? "
                "AND repo_full_name = ? AND pr_number = ?",
                (workspace_id, installation_id, repo_full_name, int(pr_number)),
            )
        else:
            row = self._store.fetchone(
                "SELECT * FROM forge_pr_bindings WHERE installation_id = ? AND repo_full_name = ? AND pr_number = ?",
                (installation_id, repo_full_name, int(pr_number)),
            )
        return self._row_to_binding(row) if row is not None else None

    def find_pr_binding_by_watchdog_run(
        self,
        watchdog_run_id: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any] | None:
        if workspace_id is not None:
            row = self._store.fetchone(
                "SELECT * FROM forge_pr_bindings WHERE watchdog_run_id = ? AND workspace_id = ?",
                (watchdog_run_id, workspace_id),
            )
        else:
            row = self._store.fetchone(
                "SELECT * FROM forge_pr_bindings WHERE watchdog_run_id = ?",
                (watchdog_run_id,),
            )
        return self._row_to_binding(row) if row is not None else None

    def list_pr_bindings(
        self,
        *,
        workspace_id: str | None = None,
        installation_id: str | None = None,
        status: str | None = None,
        parent_binding_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        if installation_id is not None:
            clauses.append("installation_id = ?")
            params.append(installation_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(str(status).strip().lower())
        if parent_binding_id is not None:
            clauses.append("parent_binding_id = ?")
            params.append(parent_binding_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(int(limit), 500))
        params.append(lim)
        rows = self._store.fetchall(
            f"SELECT * FROM forge_pr_bindings {where} ORDER BY updated_at DESC LIMIT ?",
            tuple(params),
        )
        return [self._row_to_binding(r) for r in rows]

    def list_child_bindings(self, parent_binding_id: str, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        return self.list_pr_bindings(
            workspace_id=workspace_id,
            parent_binding_id=parent_binding_id,
            limit=100,
        )

    def update_pr_binding(
        self,
        binding_id: str,
        *,
        workspace_id: str | None = None,
        branch: str | None = None,
        base_branch: str | None = None,
        head_sha: str | None = None,
        repo_path: str | None = None,
        session_id: str | None = None,
        sandbox_id: str | None = None,
        watchdog_run_id: str | None = None,
        check_run_id: str | None = None,
        preview_url: str | None = None,
        parent_binding_id: str | None = None,
        status: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        with self._adding_work():
            return self._update_pr_binding_in_tx(
                binding_id,
                workspace_id=workspace_id,
                branch=branch,
                base_branch=base_branch,
                head_sha=head_sha,
                repo_path=repo_path,
                session_id=session_id,
                sandbox_id=sandbox_id,
                watchdog_run_id=watchdog_run_id,
                check_run_id=check_run_id,
                preview_url=preview_url,
                parent_binding_id=parent_binding_id,
                status=status,
                metadata=metadata,
                now=now,
            )

    def _update_pr_binding_in_tx(
        self,
        binding_id: str,
        *,
        workspace_id: str | None = None,
        branch: str | None = None,
        base_branch: str | None = None,
        head_sha: str | None = None,
        repo_path: str | None = None,
        session_id: str | None = None,
        sandbox_id: str | None = None,
        watchdog_run_id: str | None = None,
        check_run_id: str | None = None,
        preview_url: str | None = None,
        parent_binding_id: str | None = None,
        status: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        ts = float(now if now is not None else time.time())
        existing = self.get_pr_binding(binding_id, workspace_id=workspace_id)
        if existing is None:
            return None
        sets = ["updated_at = ?"]
        params: list[Any] = [ts]
        if branch is not None:
            sets.append("branch = ?")
            params.append(str(branch).strip())
        if base_branch is not None:
            sets.append("base_branch = ?")
            params.append(str(base_branch).strip())
        if head_sha is not None:
            sets.append("head_sha = ?")
            params.append(str(head_sha).strip()[:128])
        if repo_path is not None:
            sets.append("repo_path = ?")
            params.append(str(repo_path).strip())
        if session_id is not None:
            sets.append("session_id = ?")
            params.append(session_id)
        if sandbox_id is not None:
            sets.append("sandbox_id = ?")
            params.append(sandbox_id)
        if watchdog_run_id is not None:
            sets.append("watchdog_run_id = ?")
            params.append(watchdog_run_id)
        if check_run_id is not None:
            sets.append("check_run_id = ?")
            params.append(check_run_id)
        if preview_url is not None:
            sets.append("preview_url = ?")
            params.append(str(preview_url).strip()[:2048])
        if parent_binding_id is not None:
            sets.append("parent_binding_id = ?")
            params.append(parent_binding_id)
        if status is not None:
            eff_status = str(status).strip().lower()
            if eff_status not in VALID_BINDING_STATUSES:
                raise ValueError(f"unsupported binding status: {status!r}")
            sets.append("status = ?")
            params.append(eff_status)
        if metadata is not None:
            sets.append("metadata_json = ?")
            params.append(json.dumps(dict(metadata)))

        params.append(binding_id)
        where = "binding_id = ?"
        if workspace_id is not None:
            where += " AND workspace_id = ?"
            params.append(workspace_id)
        self._store.execute(f"UPDATE forge_pr_bindings SET {', '.join(sets)} WHERE {where}", tuple(params))
        return self.get_pr_binding(binding_id, workspace_id=workspace_id)

    def claim_delivery(
        self,
        delivery_key: str,
        *,
        workspace_id: str = "default",
        provider: str,
        event_type: str,
        now: float | None = None,
    ) -> bool:
        """Atomically claim a webhook delivery ID once; returns False on duplicate replay."""
        clean_key = str(delivery_key or "").strip()[:256]
        if not clean_key:
            raise ValueError("delivery_key must be non-empty")
        ts = float(now if now is not None else time.time())
        with self._lock, self._store.transaction():
            if self.dialect == "postgres":
                cur = self._store.execute(
                    "INSERT INTO forge_event_cursors (delivery_key, workspace_id, provider, event_type, created_at) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT (delivery_key) DO NOTHING",
                    (clean_key, workspace_id, str(provider), str(event_type), ts),
                )
            else:
                cur = self._store.execute(
                    "INSERT OR IGNORE INTO forge_event_cursors (delivery_key, workspace_id, provider, event_type, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (clean_key, workspace_id, str(provider), str(event_type), ts),
                )
            return int(getattr(cur, "rowcount", 0) or 0) > 0

    @staticmethod
    def _row_to_webhook_job(row: Mapping[str, Any]) -> dict[str, Any]:
        raw_res = row.get("result_json")
        return {
            "job_id": str(row["job_id"]),
            "delivery_key": str(row["delivery_key"]),
            "workspace_id": str(row["workspace_id"]),
            "installation_id": str(row["installation_id"]),
            "provider": str(row["provider"]),
            "event_type": str(row["event_type"]),
            "headers": _decode_json(row.get("headers_json"), {}),
            "payload": _decode_json(row.get("payload_json"), {}),
            "status": str(row["status"] or "queued"),
            "attempts": int(row["attempts"]),
            "max_attempts": int(row["max_attempts"]),
            "worker_id": row.get("worker_id"),
            "lease_expires_at": _finite_float(row.get("lease_expires_at"), 0.0)
            if row.get("lease_expires_at") is not None
            else None,
            "next_run_at": _finite_float(row.get("next_run_at"), 0.0),
            "result": json.loads(str(raw_res)) if raw_res else None,
            "last_error": row.get("last_error"),
            "created_at": _finite_float(row.get("created_at"), 0.0),
            "updated_at": _finite_float(row.get("updated_at"), 0.0),
        }

    def enqueue_webhook_job(
        self,
        *,
        delivery_key: str,
        workspace_id: str = "default",
        installation_id: str,
        provider: str,
        event_type: str,
        headers: Mapping[str, Any] | None = None,
        payload: Mapping[str, Any] | None = None,
        max_attempts: int = 3,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Persist a verified webhook delivery into the durable HA async job queue."""
        ws = str(workspace_id or "default").strip() or "default"
        ts = float(now if now is not None else time.time())
        jid = f"fwh_{secrets.token_hex(10)}"
        safe_headers = {
            str(k).lower(): str(remove_secret_values(remove_secrets(str(v))))
            for k, v in (headers or {}).items()
            if str(k).lower() not in _SENSITIVE_WEBHOOK_HEADERS
        }
        with self._adding_work():
            self._store.execute(
                "INSERT INTO forge_webhook_jobs ("
                "job_id, delivery_key, workspace_id, installation_id, provider, event_type, "
                "headers_json, payload_json, status, attempts, max_attempts, worker_id, "
                "lease_expires_at, next_run_at, result_json, last_error, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', 0, ?, NULL, NULL, ?, NULL, NULL, ?, ?)",
                (
                    jid,
                    str(delivery_key or "")[:256],
                    ws,
                    str(installation_id or ""),
                    str(provider or "").strip().lower(),
                    str(event_type or "event"),
                    json.dumps(safe_headers),
                    json.dumps(_scrub_webhook_value(dict(payload or {}))),
                    max(1, min(10, int(max_attempts))),
                    ts,
                    ts,
                    ts,
                ),
            )
            doc = self.get_webhook_job(jid, workspace_id=ws)
            assert doc is not None
            return doc

    def next_webhook_due(self) -> float | None:
        """When the next webhook job may run, or the lease of a running one ends."""
        row = self._store.fetchone(
            "SELECT MIN(CASE status WHEN 'queued' THEN next_run_at ELSE lease_expires_at END) AS due "
            "FROM forge_webhook_jobs WHERE status IN ('queued', 'running')")
        return float(row["due"]) if row is not None and row["due"] is not None else None

    def get_webhook_job(self, job_id: str, *, workspace_id: str | None = None) -> dict[str, Any] | None:
        if workspace_id is not None:
            row = self._store.fetchone(
                "SELECT * FROM forge_webhook_jobs WHERE job_id = ? AND workspace_id = ?",
                (job_id, workspace_id),
            )
        else:
            row = self._store.fetchone(
                "SELECT * FROM forge_webhook_jobs WHERE job_id = ?",
                (job_id,),
            )
        return self._row_to_webhook_job(row) if row is not None else None

    def list_webhook_jobs(
        self,
        *,
        workspace_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        if status is not None:
            st_clean = str(status).strip().lower()
            if st_clean not in VALID_WEBHOOK_JOB_STATUSES:
                raise ValueError(f"unsupported webhook job status: {status!r}")
            clauses.append("status = ?")
            params.append(st_clean)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(200, int(limit)))
        params.append(lim)
        rows = self._store.fetchall(
            f"SELECT * FROM forge_webhook_jobs {where} ORDER BY created_at DESC LIMIT ?",
            tuple(params),
        )
        return [self._row_to_webhook_job(r) for r in rows]

    def claim_next_webhook_job(
        self,
        worker_id: str,
        *,
        lease_s: float = 120.0,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Atomically lease one due queued or expired-lease webhook job using CAS."""
        wid = str(worker_id or "worker-local").strip() or "worker-local"
        ts = float(now if now is not None else time.time())
        lease_until = ts + max(5.0, float(lease_s))
        skip_locked = " FOR UPDATE SKIP LOCKED" if configured_relational_dialect() == "postgres" else ""
        with self._lock, self._store.transaction():
            self._store.execute(
                "UPDATE forge_webhook_jobs "
                "SET status = 'dead_letter', lease_expires_at = NULL, "
                "    last_error = COALESCE(last_error, 'lease expired at max_attempts'), updated_at = ? "
                "WHERE status = 'running' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ? "
                "  AND attempts >= max_attempts",
                (ts, ts),
            )
            for _ in range(4):
                row = self._store.fetchone(
                    "SELECT * FROM forge_webhook_jobs "
                    "WHERE (status = 'queued' AND next_run_at <= ? AND attempts < max_attempts) "
                    "   OR (status = 'running' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ? AND attempts < max_attempts) "
                    f"ORDER BY next_run_at ASC, created_at ASC LIMIT 1{skip_locked}",
                    (ts, ts),
                )
                if row is None:
                    return None
                jid = str(row["job_id"])
                cur = self._store.execute(
                    "UPDATE forge_webhook_jobs "
                    "SET status = 'running', attempts = attempts + 1, worker_id = ?, "
                    "    lease_expires_at = ?, updated_at = ? "
                    "WHERE job_id = ? AND status = ? AND updated_at = ? AND attempts < max_attempts",
                    (wid, lease_until, ts, jid, row["status"], row["updated_at"]),
                )
                if int(getattr(cur, "rowcount", 0) or 0) > 0:
                    return self.get_webhook_job(jid)
        return None

    def complete_webhook_job(
        self,
        job_id: str,
        *,
        result: Mapping[str, Any] | None = None,
        worker_id: str | None = None,
        expected_attempts: int | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        ts = float(now if now is not None else time.time())
        res_json = json.dumps(dict(result)) if result is not None else None
        clauses = ["job_id = ?", "status = 'running'"]
        params: list[Any] = [res_json, ts, job_id]
        if worker_id is not None:
            clauses.append("worker_id = ?")
            params.append(str(worker_id))
        if expected_attempts is not None:
            clauses.append("attempts = ?")
            params.append(int(expected_attempts))
        with self._lock, self._store.transaction():
            cur = self._store.execute(
                "UPDATE forge_webhook_jobs "
                "SET status = 'completed', lease_expires_at = NULL, result_json = ?, last_error = NULL, updated_at = ? "
                f"WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
            if int(getattr(cur, "rowcount", 0) or 0) <= 0:
                return None
            return self.get_webhook_job(job_id)

    def fail_webhook_job(
        self,
        job_id: str,
        *,
        error: str,
        retry_delay_s: float = 30.0,
        worker_id: str | None = None,
        expected_attempts: int | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        ts = float(now if now is not None else time.time())
        clean_err = str(remove_secret_values(remove_secrets(str(error or "webhook job failed"))))[:1024]
        with self._adding_work():
            existing = self.get_webhook_job(job_id)
            if existing is None or str(existing.get("status") or "") != "running":
                return None
            if worker_id is not None and str(existing.get("worker_id") or "") != str(worker_id):
                return None
            attempts = int(existing["attempts"])
            if expected_attempts is not None and attempts != int(expected_attempts):
                return None
            max_att = int(existing["max_attempts"])
            if attempts < max_att:
                backoff = max(0.0, float(retry_delay_s)) * (2 ** max(0, attempts - 1))
                next_run = ts + backoff
                new_status = "queued"
            else:
                next_run = ts
                new_status = "dead_letter"
            clauses = ["job_id = ?", "status = 'running'", "attempts = ?"]
            params: list[Any] = [new_status, next_run, clean_err, ts, job_id, attempts]
            if worker_id is not None:
                clauses.append("worker_id = ?")
                params.append(str(worker_id))
            cur = self._store.execute(
                "UPDATE forge_webhook_jobs "
                "SET status = ?, lease_expires_at = NULL, next_run_at = ?, last_error = ?, updated_at = ? "
                f"WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
            if int(getattr(cur, "rowcount", 0) or 0) <= 0:
                return None
            return self.get_webhook_job(job_id)


def _scrub_webhook_value(val: Any) -> Any:
    if isinstance(val, str):
        return str(remove_secret_values(remove_secrets(val)))
    if isinstance(val, Mapping):
        return {str(k): _scrub_webhook_value(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_scrub_webhook_value(v) for v in val]
    return val


def has_initialized_forge_store() -> bool:
    """Return True if forge connections store singleton or DB exists (avoids cold SQLite creation)."""
    if _DEFAULT_FORGE_STORE is not None:
        return True
    if configured_relational_dialect() == "postgres":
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
    "DEFAULT_API_BASES",
    "ForgeConnectionStore",
    "VALID_BINDING_STATUSES",
    "VALID_FORGE_PROVIDERS",
    "VALID_INSTALLATION_STATUSES",
    "VALID_WEBHOOK_JOB_STATUSES",
    "_SQL_V2_POSTGRES",
    "get_forge_connection_store",
    "has_initialized_forge_store",
    "reset_forge_connection_store",
]
