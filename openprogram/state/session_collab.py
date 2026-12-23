"""Dual-dialect RelationalStore for multi-user session collaboration, fencing steering leases & quorums."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Iterable

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

_log = logging.getLogger(__name__)

COLLAB_ROLES: tuple[str, ...] = ("viewer", "approver", "co_pilot", "driver", "owner")
COLLAB_ROLE_RANK: dict[str, int] = {
    "viewer": 1,
    "approver": 2,
    "co_pilot": 3,
    "driver": 4,
    "owner": 5,
}
STEER_ELIGIBLE_ROLES = frozenset({"co_pilot", "driver", "owner"})
QUORUM_ELIGIBLE_ROLES = frozenset({"approver", "owner"})
VALID_SURFACES = frozenset({"chat", "pty", "diff", "visual"})
VALID_VOTE_DECISIONS = frozenset({"approve", "reject", "deny"})

_SQL_V1_SQLITE = """
CREATE TABLE IF NOT EXISTS session_collaborators (
    session_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    org_id TEXT,
    principal_id TEXT NOT NULL,
    role TEXT NOT NULL,
    granted_by TEXT,
    expires_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (session_id, principal_id)
);
CREATE INDEX IF NOT EXISTS idx_collab_principal_ws
    ON session_collaborators(principal_id, workspace_id);
CREATE INDEX IF NOT EXISTS idx_collab_ws_sess
    ON session_collaborators(workspace_id, session_id);

CREATE TABLE IF NOT EXISTS session_share_invites (
    invite_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    org_id TEXT,
    role TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_by TEXT NOT NULL,
    max_uses INTEGER NOT NULL DEFAULT 1,
    uses_count INTEGER NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_collab_invite_sess
    ON session_share_invites(session_id, created_at DESC);

CREATE TABLE IF NOT EXISTS session_steering_leases (
    session_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    holder_principal_id TEXT,
    holder_node_id TEXT,
    fencing_token INTEGER NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL DEFAULT 0,
    acquired_at REAL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS session_presence (
    session_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    active_surface TEXT NOT NULL DEFAULT 'chat',
    active_file TEXT,
    cursor_line INTEGER,
    follow_principal_id TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (session_id, principal_id, node_id)
);
CREATE INDEX IF NOT EXISTS idx_collab_presence_sess
    ON session_presence(session_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS session_diff_comments (
    comment_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    author_principal TEXT NOT NULL,
    file_path TEXT NOT NULL,
    line_number INTEGER NOT NULL DEFAULT 1,
    body TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_collab_comments_sess
    ON session_diff_comments(session_id, created_at ASC);

CREATE TABLE IF NOT EXISTS approval_quorums (
    approval_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    org_id TEXT,
    session_id TEXT,
    execution_id TEXT,
    action_summary TEXT NOT NULL DEFAULT '',
    required_approvals INTEGER NOT NULL DEFAULT 2,
    distinct_principals_only INTEGER NOT NULL DEFAULT 1,
    eligible_roles_json TEXT NOT NULL DEFAULT '["approver","owner"]',
    votes_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending',
    created_by TEXT,
    expires_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    resolved_at REAL
);
CREATE INDEX IF NOT EXISTS idx_collab_quorums_ws_status
    ON approval_quorums(workspace_id, status, updated_at DESC);
"""

_SQL_V1_POSTGRES = """
CREATE TABLE IF NOT EXISTS session_collaborators (
    session_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    org_id TEXT,
    principal_id TEXT NOT NULL,
    role TEXT NOT NULL,
    granted_by TEXT,
    expires_at DOUBLE PRECISION,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (session_id, principal_id)
);
CREATE INDEX IF NOT EXISTS idx_collab_principal_ws
    ON session_collaborators(principal_id, workspace_id);
CREATE INDEX IF NOT EXISTS idx_collab_ws_sess
    ON session_collaborators(workspace_id, session_id);

CREATE TABLE IF NOT EXISTS session_share_invites (
    invite_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    org_id TEXT,
    role TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_by TEXT NOT NULL,
    max_uses INTEGER NOT NULL DEFAULT 1,
    uses_count INTEGER NOT NULL DEFAULT 0,
    expires_at DOUBLE PRECISION NOT NULL,
    created_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_collab_invite_sess
    ON session_share_invites(session_id, created_at DESC);

CREATE TABLE IF NOT EXISTS session_steering_leases (
    session_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    holder_principal_id TEXT,
    holder_node_id TEXT,
    fencing_token BIGINT NOT NULL DEFAULT 0,
    expires_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    acquired_at DOUBLE PRECISION,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS session_presence (
    session_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    active_surface TEXT NOT NULL DEFAULT 'chat',
    active_file TEXT,
    cursor_line INTEGER,
    follow_principal_id TEXT,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (session_id, principal_id, node_id)
);
CREATE INDEX IF NOT EXISTS idx_collab_presence_sess
    ON session_presence(session_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS session_diff_comments (
    comment_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    author_principal TEXT NOT NULL,
    file_path TEXT NOT NULL,
    line_number INTEGER NOT NULL DEFAULT 1,
    body TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_collab_comments_sess
    ON session_diff_comments(session_id, created_at ASC);

CREATE TABLE IF NOT EXISTS approval_quorums (
    approval_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    org_id TEXT,
    session_id TEXT,
    execution_id TEXT,
    action_summary TEXT NOT NULL DEFAULT '',
    required_approvals INTEGER NOT NULL DEFAULT 2,
    distinct_principals_only INTEGER NOT NULL DEFAULT 1,
    eligible_roles_json TEXT NOT NULL DEFAULT '["approver","owner"]',
    votes_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending',
    created_by TEXT,
    expires_at DOUBLE PRECISION,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    resolved_at DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS idx_collab_quorums_ws_status
    ON approval_quorums(workspace_id, status, updated_at DESC);
"""

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create collaborative sessions, steering leases, presence, comments & approval quorums",
        sql_sqlite=_SQL_V1_SQLITE,
        sql_postgres=_SQL_V1_POSTGRES,
    ),
)

_LOCK = threading.Lock()
_DEFAULT_COLLAB_STORE: SessionCollabStore | None = None


def default_collab_store_path() -> Path:
    return get_state_dir() / "collab" / "session_collab.sqlite"


def has_initialized_collab_store() -> bool:
    """Return True if collaborative workspace state exists or PostgreSQL dialect is configured."""
    return (
        _DEFAULT_COLLAB_STORE is not None
        or configured_relational_dialect() == "postgres"
        or default_collab_store_path().exists()
    )


def _hash_invite_token(raw_token: str) -> str:
    return hashlib.sha256(str(raw_token).encode("utf-8")).hexdigest()


def _loads_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return list(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return parsed
        except Exception as exc:
            _log.debug("malformed JSON list ignored: %s", exc)
    return []


class SessionCollabStore:
    """Thread-safe dual-dialect store for multi-user workspaces, leases & quorums."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        resolved = Path(db_path) if db_path is not None else default_collab_store_path()
        resolved.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
        self._db_path = resolved
        self._store = store or open_relational_store("session_collab", resolved)
        self._store.apply_migrations("session_collab", _MIGRATIONS)

    def _for_update_clause(self) -> str:
        return " FOR UPDATE" if self._store.dialect == "postgres" else ""

    @staticmethod
    def _row_to_collab(row: Any) -> dict[str, Any]:
        return {
            "session_id": str(row["session_id"]),
            "workspace_id": str(row["workspace_id"] or "default"),
            "org_id": row["org_id"],
            "principal_id": str(row["principal_id"]),
            "role": str(row["role"]),
            "granted_by": row["granted_by"],
            "expires_at": float(row["expires_at"]) if row["expires_at"] is not None else None,
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    @staticmethod
    def _row_to_lease(row: Any) -> dict[str, Any]:
        return {
            "session_id": str(row["session_id"]),
            "workspace_id": str(row["workspace_id"] or "default"),
            "holder_principal_id": row["holder_principal_id"],
            "holder_node_id": row["holder_node_id"],
            "fencing_token": int(row["fencing_token"] or 0),
            "expires_at": float(row["expires_at"] or 0.0),
            "acquired_at": float(row["acquired_at"]) if row["acquired_at"] is not None else None,
            "updated_at": float(row["updated_at"]),
        }

    @staticmethod
    def _row_to_presence(row: Any) -> dict[str, Any]:
        return {
            "session_id": str(row["session_id"]),
            "principal_id": str(row["principal_id"]),
            "node_id": str(row["node_id"]),
            "display_name": str(row["display_name"] or row["principal_id"]),
            "active_surface": str(row["active_surface"] or "chat"),
            "active_file": row["active_file"],
            "cursor_line": int(row["cursor_line"]) if row["cursor_line"] is not None else None,
            "follow_principal_id": row["follow_principal_id"],
            "updated_at": float(row["updated_at"]),
        }

    @staticmethod
    def _row_to_comment(row: Any) -> dict[str, Any]:
        return {
            "comment_id": str(row["comment_id"]),
            "session_id": str(row["session_id"]),
            "workspace_id": str(row["workspace_id"] or "default"),
            "author_principal": str(row["author_principal"]),
            "file_path": str(row["file_path"]),
            "line_number": int(row["line_number"] or 1),
            "body": str(row["body"]),
            "resolved": bool(row["resolved"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    @staticmethod
    def _row_to_quorum(row: Any) -> dict[str, Any]:
        return {
            "approval_id": str(row["approval_id"]),
            "workspace_id": str(row["workspace_id"] or "default"),
            "org_id": row["org_id"],
            "session_id": row["session_id"],
            "execution_id": row["execution_id"],
            "action_summary": str(row["action_summary"] or ""),
            "required_approvals": int(row["required_approvals"]),
            "distinct_principals_only": bool(row["distinct_principals_only"]),
            "eligible_roles": [str(r) for r in _loads_list(row["eligible_roles_json"])],
            "votes": [dict(v) for v in _loads_list(row["votes_json"]) if isinstance(v, dict)],
            "status": str(row["status"]),
            "created_by": row["created_by"],
            "expires_at": float(row["expires_at"]) if row["expires_at"] is not None else None,
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "resolved_at": float(row["resolved_at"]) if row["resolved_at"] is not None else None,
        }

    # -- Collaborators & Invites -----------------------------------------------

    def add_collaborator(
        self,
        session_id: str,
        principal_id: str,
        role: str,
        *,
        workspace_id: str = "default",
        org_id: str | None = None,
        granted_by: str | None = None,
        expires_at: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        pid = str(principal_id or "").strip()
        clean_role = str(role or "").strip()
        if not sid or not pid:
            raise ValueError("session_id and principal_id are required")
        if clean_role not in COLLAB_ROLE_RANK:
            raise ValueError(f"unsupported collaborator role: {role!r}")
        if expires_at is not None and not math.isfinite(float(expires_at)):
            raise ValueError("expires_at must be finite")
        ws = str(workspace_id or "default").strip() or "default"
        clean_org = str(org_id).strip() if isinstance(org_id, str) and org_id.strip() else None
        ts = float(now if now is not None else time.time())

        with self._lock, self._store.transaction():
            return self._upsert_collaborator_in_tx(
                sid,
                pid,
                clean_role,
                workspace_id=ws,
                org_id=clean_org,
                granted_by=granted_by,
                expires_at=expires_at,
                ts=ts,
                preserve_higher_role=False,
            )

    def _upsert_collaborator_in_tx(
        self,
        sid: str,
        pid: str,
        clean_role: str,
        *,
        workspace_id: str,
        org_id: str | None,
        granted_by: str | None,
        expires_at: float | None,
        ts: float,
        preserve_higher_role: bool = False,
    ) -> dict[str, Any]:
        eff_role = clean_role
        if preserve_higher_role:
            existing = self._store.fetchone(
                f"SELECT role FROM session_collaborators WHERE session_id = ? AND principal_id = ?{self._for_update_clause()}",
                (sid, pid),
            )
            if existing is not None:
                ex_role = str(existing["role"] or "")
                if COLLAB_ROLE_RANK.get(ex_role, -1) > COLLAB_ROLE_RANK.get(eff_role, -1):
                    eff_role = ex_role
        self._store.execute(
            """
            INSERT INTO session_collaborators (
                session_id, workspace_id, org_id, principal_id, role,
                granted_by, expires_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (session_id, principal_id) DO UPDATE SET
                workspace_id = excluded.workspace_id,
                org_id = excluded.org_id,
                role = excluded.role,
                granted_by = excluded.granted_by,
                expires_at = excluded.expires_at,
                updated_at = excluded.updated_at
            """,
            (sid, workspace_id, org_id, pid, eff_role, granted_by, expires_at, ts, ts),
        )
        row = self._store.fetchone(
            "SELECT * FROM session_collaborators WHERE session_id = ? AND principal_id = ?",
            (sid, pid),
        )
        assert row is not None
        return self._row_to_collab(row)

    def remove_collaborator(
        self,
        session_id: str,
        principal_id: str,
        *,
        workspace_id: str | None = None,
        now: float | None = None,
    ) -> bool:
        sid = str(session_id or "").strip()
        pid = str(principal_id or "").strip()
        if not sid or not pid:
            return False
        ts = float(now if now is not None else time.time())
        with self._lock, self._store.transaction():
            existing = self._store.fetchone(
                "SELECT * FROM session_collaborators WHERE session_id = ? AND principal_id = ?",
                (sid, pid),
            )
            if existing is None:
                return False
            if workspace_id is not None and str(existing["workspace_id"] or "default") != str(workspace_id):
                return False
            self._store.execute(
                "DELETE FROM session_collaborators WHERE session_id = ? AND principal_id = ?",
                (sid, pid),
            )
            self._store.execute(
                "DELETE FROM session_presence WHERE session_id = ? AND principal_id = ?",
                (sid, pid),
            )
            self._store.execute(
                """
                UPDATE session_steering_leases
                SET holder_principal_id = NULL, holder_node_id = NULL, expires_at = 0, updated_at = ?
                WHERE session_id = ? AND holder_principal_id = ?
                """,
                (ts, sid, pid),
            )
            return True

    def get_collaborator(
        self,
        session_id: str,
        principal_id: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        pid = str(principal_id or "").strip()
        if not sid or not pid:
            return None
        ts = float(now if now is not None else time.time())
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM session_collaborators WHERE session_id = ? AND principal_id = ?",
                (sid, pid),
            )
        if row is None:
            return None
        rec = self._row_to_collab(row)
        if rec["expires_at"] is not None and rec["expires_at"] <= ts:
            return None
        return rec

    def list_collaborators(
        self,
        session_id: str,
        *,
        workspace_id: str | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        sid = str(session_id or "").strip()
        if not sid:
            return []
        ts = float(now if now is not None else time.time())
        clauses = ["session_id = ?"]
        params: list[Any] = [sid]
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(str(workspace_id))
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM session_collaborators WHERE {' AND '.join(clauses)} ORDER BY created_at ASC",
                tuple(params),
            )
        out: list[dict[str, Any]] = []
        for r in rows:
            rec = self._row_to_collab(r)
            if rec["expires_at"] is not None and rec["expires_at"] <= ts:
                continue
            out.append(rec)
        return out

    def session_has_collaborators(self, session_id: str) -> bool:
        return bool(self.list_collaborators(session_id))

    def list_sessions_for_principal(
        self,
        principal_id: str,
        *,
        workspace_id: str | None = None,
        now: float | None = None,
    ) -> set[str]:
        pid = str(principal_id or "").strip()
        if not pid:
            return set()
        ts = float(now if now is not None else time.time())
        clauses = ["principal_id = ?"]
        params: list[Any] = [pid]
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(str(workspace_id))
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT session_id, expires_at FROM session_collaborators WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
        out: set[str] = set()
        for r in rows:
            exp = r["expires_at"]
            if exp is not None and float(exp) <= ts:
                continue
            out.add(str(r["session_id"]))
        return out

    def can_principal_access(
        self,
        session_id: str,
        principal_id: str,
        *,
        min_role: str = "viewer",
        now: float | None = None,
    ) -> bool:
        if min_role not in COLLAB_ROLE_RANK:
            return False
        rec = self.get_collaborator(session_id, principal_id, now=now)
        if rec is None:
            return False
        return COLLAB_ROLE_RANK.get(rec["role"], 0) >= COLLAB_ROLE_RANK[min_role]

    def create_share_invite(
        self,
        session_id: str,
        *,
        role: str = "viewer",
        workspace_id: str = "default",
        org_id: str | None = None,
        created_by: str = "owner",
        max_uses: int = 1,
        ttl_s: float = 3600.0,
        now: float | None = None,
    ) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id is required")
        clean_role = str(role or "viewer").strip()
        if clean_role not in COLLAB_ROLE_RANK:
            raise ValueError(f"unsupported collaborator role: {role!r}")
        ts = float(now if now is not None else time.time())
        bounded_ttl = max(30.0, min(float(ttl_s), 7 * 86400.0))
        expires_at = ts + bounded_ttl
        inv_id = f"inv_{secrets.token_hex(8)}"
        raw_token = f"opci_{secrets.token_urlsafe(24)}"
        tok_hash = _hash_invite_token(raw_token)
        ws = str(workspace_id or "default").strip() or "default"
        uses_lim = max(1, min(int(max_uses), 1000))

        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO session_share_invites (
                    invite_id, session_id, workspace_id, org_id, role,
                    token_hash, created_by, max_uses, uses_count, expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (inv_id, sid, ws, org_id, clean_role, tok_hash, created_by, uses_lim, expires_at, ts),
            )
        return {
            "invite_id": inv_id,
            "session_id": sid,
            "workspace_id": ws,
            "role": clean_role,
            "invite_token": raw_token,
            "max_uses": uses_lim,
            "expires_at": expires_at,
        }

    def redeem_share_invite(
        self,
        session_id: str,
        raw_token: str,
        *,
        principal_id: str,
        now: float | None = None,
    ) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        pid = str(principal_id or "").strip()
        tok = str(raw_token or "").strip()
        if not sid or not pid or not tok:
            raise PermissionError("invalid_share_invite")
        ts = float(now if now is not None else time.time())
        tok_hash = _hash_invite_token(tok)

        with self._lock, self._store.transaction():
            row = self._store.fetchone(
                f"SELECT * FROM session_share_invites WHERE token_hash = ?{self._for_update_clause()}",
                (tok_hash,),
            )
            if row is None or not hmac.compare_digest(str(row["token_hash"]), tok_hash):
                raise PermissionError("invalid_share_invite")
            if str(row["session_id"]) != sid:
                raise PermissionError("invite_session_mismatch")
            if float(row["expires_at"]) <= ts:
                raise PermissionError("invite_expired")
            if int(row["uses_count"]) >= int(row["max_uses"]):
                raise PermissionError("invite_exhausted")
            self._store.execute(
                "UPDATE session_share_invites SET uses_count = uses_count + 1 WHERE invite_id = ?",
                (str(row["invite_id"]),),
            )
            role = str(row["role"])
            ws = str(row["workspace_id"] or "default")
            org = row["org_id"]
            granted_by = str(row["created_by"] or "invite")
            return self._upsert_collaborator_in_tx(
                sid,
                pid,
                role,
                workspace_id=ws,
                org_id=org,
                granted_by=granted_by,
                expires_at=None,
                ts=ts,
                preserve_higher_role=True,
            )

    # -- Atomic CAS Monotonic Fencing-Token Steering Leases ----------------------

    def acquire_steering_lease(
        self,
        session_id: str,
        *,
        principal_id: str,
        node_id: str = "local",
        workspace_id: str = "default",
        ttl_s: float = 60.0,
        force: bool = False,
        now: float | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        sid = str(session_id or "").strip()
        pid = str(principal_id or "").strip()
        nid = str(node_id or "local").strip() or "local"
        ws = str(workspace_id or "default").strip() or "default"
        if not sid or not pid:
            raise ValueError("session_id and principal_id are required")
        ttl = max(5.0, min(float(ttl_s), 600.0))
        ts = float(now if now is not None else time.time())
        exp = ts + ttl

        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO session_steering_leases (
                    session_id, workspace_id, holder_principal_id, holder_node_id,
                    fencing_token, expires_at, acquired_at, updated_at
                ) VALUES (?, ?, NULL, NULL, 0, 0, ?, ?)
                ON CONFLICT (session_id) DO NOTHING
                """,
                (sid, ws, ts, ts),
            )
            row = self._store.fetchone(
                f"SELECT * FROM session_steering_leases WHERE session_id = ?{self._for_update_clause()}",
                (sid,),
            )
            assert row is not None
            cur = self._row_to_lease(row)
            cur_holder = cur["holder_principal_id"]
            active = bool(cur_holder and cur["expires_at"] > ts)
            if active and cur_holder != pid and not force:
                return False, cur
            if active and cur_holder == pid and not force:
                self._store.execute(
                    """
                    UPDATE session_steering_leases
                    SET holder_node_id = ?, expires_at = ?, updated_at = ?
                    WHERE session_id = ?
                    """,
                    (nid, exp, ts, sid),
                )
            else:
                next_token = int(cur["fencing_token"]) + 1
                self._store.execute(
                    """
                    UPDATE session_steering_leases
                    SET holder_principal_id = ?, holder_node_id = ?, fencing_token = ?,
                        expires_at = ?, acquired_at = ?, updated_at = ?
                    WHERE session_id = ?
                    """,
                    (pid, nid, next_token, exp, ts, ts, sid),
                )
            updated = self._store.fetchone(
                "SELECT * FROM session_steering_leases WHERE session_id = ?",
                (sid,),
            )
            assert updated is not None
            return True, self._row_to_lease(updated)

    def release_steering_lease(
        self,
        session_id: str,
        *,
        principal_id: str,
        fencing_token: int | None = None,
        force: bool = False,
        workspace_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        pid = str(principal_id or "").strip()
        if not sid or not pid:
            return None
        ts = float(now if now is not None else time.time())
        with self._lock, self._store.transaction():
            row = self._store.fetchone(
                f"SELECT * FROM session_steering_leases WHERE session_id = ?{self._for_update_clause()}",
                (sid,),
            )
            if row is None:
                return None
            if workspace_id is not None and str(row["workspace_id"] or "default") != str(workspace_id):
                raise PermissionError("workspace_mismatch")
            cur = self._row_to_lease(row)
            if not force:
                if cur["holder_principal_id"] and cur["holder_principal_id"] != pid and cur["expires_at"] > ts:
                    raise PermissionError("steering_lease_held_by_other")
                if fencing_token is not None and int(fencing_token) != int(cur["fencing_token"]):
                    raise PermissionError("stale_fencing_token")
            self._store.execute(
                """
                UPDATE session_steering_leases
                SET holder_principal_id = NULL, holder_node_id = NULL, expires_at = 0, updated_at = ?
                WHERE session_id = ?
                """,
                (ts, sid),
            )
            updated = self._store.fetchone(
                "SELECT * FROM session_steering_leases WHERE session_id = ?",
                (sid,),
            )
            return self._row_to_lease(updated) if updated is not None else None

    def handoff_steering_lease(
        self,
        session_id: str,
        *,
        from_principal_id: str,
        to_principal_id: str,
        to_node_id: str = "local",
        workspace_id: str = "default",
        ttl_s: float = 60.0,
        force: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        from_pid = str(from_principal_id or "").strip()
        to_pid = str(to_principal_id or "").strip()
        to_nid = str(to_node_id or "local").strip() or "local"
        if not sid or not to_pid:
            raise ValueError("session_id and to_principal_id are required")
        ts = float(now if now is not None else time.time())
        exp = ts + max(5.0, min(float(ttl_s), 600.0))

        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO session_steering_leases (
                    session_id, workspace_id, holder_principal_id, holder_node_id,
                    fencing_token, expires_at, acquired_at, updated_at
                ) VALUES (?, ?, NULL, NULL, 0, 0, ?, ?)
                ON CONFLICT (session_id) DO NOTHING
                """,
                (sid, workspace_id, ts, ts),
            )
            row = self._store.fetchone(
                f"SELECT * FROM session_steering_leases WHERE session_id = ?{self._for_update_clause()}",
                (sid,),
            )
            assert row is not None
            cur = self._row_to_lease(row)
            if workspace_id is not None and str(row["workspace_id"] or "default") != str(workspace_id):
                raise PermissionError("workspace_mismatch")
            cur_holder = cur["holder_principal_id"]
            if (
                not force
                and cur_holder
                and cur["expires_at"] > ts
                and cur_holder != from_pid
            ):
                raise PermissionError("steering_lease_held_by_other")
            next_tok = int(cur["fencing_token"]) + 1
            self._store.execute(
                """
                UPDATE session_steering_leases
                SET holder_principal_id = ?, holder_node_id = ?, fencing_token = ?,
                    expires_at = ?, acquired_at = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (to_pid, to_nid, next_tok, exp, ts, ts, sid),
            )
            updated = self._store.fetchone(
                "SELECT * FROM session_steering_leases WHERE session_id = ?",
                (sid,),
            )
        assert updated is not None
        return self._row_to_lease(updated)

    def get_steering_lease(self, session_id: str) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM session_steering_leases WHERE session_id = ?",
                (sid,),
            )
        return self._row_to_lease(row) if row is not None else None

    def verify_steering_authorization(
        self,
        session_id: str | None,
        *,
        principal_id: str | None = None,
        fencing_token: int | None = None,
        now: float | None = None,
    ) -> tuple[bool, str]:
        if not session_id:
            return True, "no_session"
        lease = self.get_steering_lease(session_id)
        ts = float(now if now is not None else time.time())
        if lease is None or not lease["holder_principal_id"] or lease["expires_at"] <= ts:
            if lease is not None and fencing_token is not None and int(fencing_token) < int(lease["fencing_token"]):
                return False, "stale_fencing_token"
            return True, "no_active_lease"

        if fencing_token is not None:
            if int(fencing_token) < int(lease["fencing_token"]):
                return False, "stale_fencing_token"
            if int(fencing_token) != int(lease["fencing_token"]):
                return False, "invalid_fencing_token"

        if principal_id and str(principal_id).strip() != str(lease["holder_principal_id"]):
            return False, "steering_lease_held_by_other"

        return True, "authorized"

    # -- Presence & Diff Comments ----------------------------------------------

    def upsert_presence(
        self,
        session_id: str,
        *,
        principal_id: str,
        node_id: str = "local",
        display_name: str = "",
        active_surface: str = "chat",
        active_file: str | None = None,
        cursor_line: int | None = None,
        follow_principal_id: str | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        sid = str(session_id or "").strip()
        pid = str(principal_id or "").strip()
        nid = str(node_id or "local").strip() or "local"
        if not sid or not pid:
            raise ValueError("session_id and principal_id are required")
        surf = str(active_surface or "chat").strip().lower()
        if surf not in VALID_SURFACES:
            surf = "chat"
        ts = float(now if now is not None else time.time())
        line_num = int(cursor_line) if cursor_line is not None and not isinstance(cursor_line, bool) else None
        clean_file = str(active_file)[:512] if isinstance(active_file, str) and active_file.strip() else None
        clean_follow = (
            str(follow_principal_id)[:128]
            if isinstance(follow_principal_id, str) and follow_principal_id.strip()
            else None
        )

        with self._lock, self._store.transaction():
            self._store.execute("DELETE FROM session_presence WHERE session_id = ? AND updated_at <= ?", (sid, ts - 60.0))
            self._store.execute(
                """
                INSERT INTO session_presence (
                    session_id, principal_id, node_id, display_name,
                    active_surface, active_file, cursor_line, follow_principal_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (session_id, principal_id, node_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    active_surface = excluded.active_surface,
                    active_file = excluded.active_file,
                    cursor_line = excluded.cursor_line,
                    follow_principal_id = excluded.follow_principal_id,
                    updated_at = excluded.updated_at
                """,
                (sid, pid, nid, str(display_name or pid)[:128], surf, clean_file, line_num, clean_follow, ts),
            )
        return self.list_presence(sid, now=ts)

    def list_presence(
        self,
        session_id: str,
        *,
        ttl_s: float = 60.0,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        sid = str(session_id or "").strip()
        if not sid:
            return []
        ts = float(now if now is not None else time.time())
        cutoff = ts - max(5.0, float(ttl_s))
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM session_presence WHERE session_id = ? AND updated_at > ? ORDER BY updated_at DESC",
                (sid, cutoff),
            )
        return [self._row_to_presence(r) for r in rows]

    def remove_presence(self, session_id: str, *, principal_id: str, node_id: str | None = None) -> int:
        sid = str(session_id or "").strip()
        pid = str(principal_id or "").strip()
        if not sid or not pid:
            return 0
        with self._lock, self._store.transaction():
            if node_id:
                cur = self._store.execute(
                    "DELETE FROM session_presence WHERE session_id = ? AND principal_id = ? AND node_id = ?",
                    (sid, pid, node_id),
                )
            else:
                cur = self._store.execute(
                    "DELETE FROM session_presence WHERE session_id = ? AND principal_id = ?",
                    (sid, pid),
                )
            return int(getattr(cur, "rowcount", 0) or 0)

    def add_diff_comment(
        self,
        session_id: str,
        *,
        author_principal: str,
        file_path: str,
        line_number: int = 1,
        body: str,
        workspace_id: str = "default",
        now: float | None = None,
    ) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        author = str(author_principal or "").strip()
        fpath = str(file_path or "").strip()
        text = str(body or "").strip()
        if not sid or not author or not fpath or not text:
            raise ValueError("session_id, author_principal, file_path, and body are required")
        cid = f"dcmt_{secrets.token_hex(8)}"
        ts = float(now if now is not None else time.time())
        ws = str(workspace_id or "default").strip() or "default"
        ln = max(1, int(line_number))

        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO session_diff_comments (
                    comment_id, session_id, workspace_id, author_principal,
                    file_path, line_number, body, resolved, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (cid, sid, ws, author[:128], fpath[:512], ln, text[:4096], ts, ts),
            )
            row = self._store.fetchone("SELECT * FROM session_diff_comments WHERE comment_id = ?", (cid,))
        assert row is not None
        return self._row_to_comment(row)

    def list_diff_comments(
        self,
        session_id: str,
        *,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        sid = str(session_id or "").strip()
        if not sid:
            return []
        lim = max(1, min(int(limit), 500))
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM session_diff_comments WHERE session_id = ? ORDER BY created_at ASC LIMIT ?",
                (sid, lim),
            )
        return [self._row_to_comment(r) for r in rows]

    def resolve_diff_comment(self, comment_id: str, *, resolved: bool = True, now: float | None = None) -> dict[str, Any] | None:
        cid = str(comment_id or "").strip()
        if not cid:
            return None
        ts = float(now if now is not None else time.time())
        with self._lock, self._store.transaction():
            self._store.execute(
                "UPDATE session_diff_comments SET resolved = ?, updated_at = ? WHERE comment_id = ?",
                (1 if resolved else 0, ts, cid),
            )
            row = self._store.fetchone("SELECT * FROM session_diff_comments WHERE comment_id = ?", (cid,))
        return self._row_to_comment(row) if row is not None else None

    # -- Four-Eyes Approval Quorums --------------------------------------------

    def create_quorum(
        self,
        *,
        approval_id: str | None = None,
        workspace_id: str = "default",
        org_id: str | None = None,
        session_id: str | None = None,
        execution_id: str | None = None,
        action_summary: str = "",
        required_approvals: int = 2,
        distinct_principals_only: bool = True,
        eligible_roles: Iterable[str] = ("approver", "owner"),
        created_by: str | None = None,
        ttl_s: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        aid = str(approval_id or f"qrm_{secrets.token_hex(8)}").strip()
        ws = str(workspace_id or "default").strip() or "default"
        req_count = max(1, min(int(required_approvals), 20))
        roles = [str(r).strip() for r in eligible_roles if str(r).strip() in COLLAB_ROLE_RANK]
        if not roles:
            roles = ["approver", "owner"]
        ts = float(now if now is not None else time.time())
        exp = (ts + max(10.0, float(ttl_s))) if ttl_s is not None else None

        with self._lock, self._store.transaction():
            if self._store.fetchone("SELECT approval_id FROM approval_quorums WHERE approval_id = ?", (aid,)) is not None:
                raise ValueError(f"quorum_already_exists: {aid}")
            try:
                self._store.execute(
                    """
                    INSERT INTO approval_quorums (
                        approval_id, workspace_id, org_id, session_id, execution_id,
                        action_summary, required_approvals, distinct_principals_only,
                        eligible_roles_json, votes_json, status, created_by, expires_at,
                        created_at, updated_at, resolved_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', 'pending', ?, ?, ?, ?, NULL)
                    """,
                    (
                        aid,
                        ws,
                        org_id,
                        session_id,
                        execution_id,
                        str(action_summary or "")[:512],
                        req_count,
                        1 if distinct_principals_only else 0,
                        json.dumps(roles),
                        created_by,
                        exp,
                        ts,
                        ts,
                    ),
                )
            except Exception as exc:
                if "unique" in str(exc).lower() or "constraint" in str(exc).lower():
                    raise ValueError(f"quorum_already_exists: {aid}") from exc
                raise
            row = self._store.fetchone("SELECT * FROM approval_quorums WHERE approval_id = ?", (aid,))
        assert row is not None
        return self._row_to_quorum(row)

    def get_quorum(
        self,
        approval_id: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any] | None:
        aid = str(approval_id or "").strip()
        if not aid:
            return None
        with self._lock:
            row = self._store.fetchone("SELECT * FROM approval_quorums WHERE approval_id = ?", (aid,))
        if row is None:
            return None
        if workspace_id is not None and str(row["workspace_id"] or "default") != str(workspace_id):
            return None
        return self._row_to_quorum(row)

    def list_quorums(
        self,
        *,
        workspace_id: str | None = None,
        session_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(str(workspace_id))
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(str(session_id))
        if status is not None:
            clauses.append("status = ?")
            params.append(str(status))
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        lim = max(1, min(int(limit), 500))
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM approval_quorums {where_sql} ORDER BY updated_at DESC LIMIT ?",
                (*params, lim),
            )
        return [self._row_to_quorum(r) for r in rows]

    def cast_vote(
        self,
        approval_id: str,
        *,
        principal_id: str,
        decision: str,
        role: str | None = None,
        comment: str = "",
        workspace_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        aid = str(approval_id or "").strip()
        pid = str(principal_id or "").strip()
        dec = str(decision or "").strip().lower()
        if not aid or not pid:
            raise ValueError("approval_id and principal_id are required")
        if dec not in VALID_VOTE_DECISIONS:
            raise ValueError(f"unsupported vote decision: {decision!r}")
        ts = float(now if now is not None else time.time())

        expired_now = False
        out_quorum: dict[str, Any] | None = None
        with self._lock, self._store.transaction():
            row = self._store.fetchone(
                f"SELECT * FROM approval_quorums WHERE approval_id = ?{self._for_update_clause()}",
                (aid,),
            )
            if row is None:
                raise FileNotFoundError(f"approval quorum {aid!r} not found")
            rec = self._row_to_quorum(row)
            if workspace_id is not None and rec["workspace_id"] != str(workspace_id):
                raise FileNotFoundError(f"approval quorum {aid!r} not found")
            if rec["expires_at"] is not None and rec["expires_at"] <= ts and rec["status"] == "pending":
                self._store.execute(
                    "UPDATE approval_quorums SET status = 'expired', updated_at = ?, resolved_at = ? WHERE approval_id = ?",
                    (ts, ts, aid),
                )
                expired_now = True
            if not expired_now:
                if rec["status"] != "pending":
                    raise ValueError(f"approval quorum already terminal ({rec['status']})")

                eligible = set(rec["eligible_roles"])
                eff_role = str(role or "").strip()
                if not eff_role and rec["session_id"]:
                    collab = self.get_collaborator(rec["session_id"], pid, now=ts)
                    if collab is not None:
                        eff_role = collab["role"]
                if eff_role not in eligible:
                    raise PermissionError(f"ineligible_quorum_role: {eff_role or 'none'}")

                votes = list(rec["votes"])
                if rec["distinct_principals_only"] and any(v.get("principal_id") == pid for v in votes):
                    raise ValueError("duplicate_quorum_voter: principal already voted")

                votes.append({
                    "principal_id": pid,
                    "role": eff_role,
                    "decision": "reject" if dec in {"reject", "deny"} else "approve",
                    "comment": str(comment or "")[:512],
                    "voted_at": ts,
                })

                new_status = "pending"
                resolved_at = None
                if dec in {"reject", "deny"}:
                    new_status = "rejected"
                    resolved_at = ts
                else:
                    approves = [v for v in votes if v.get("decision") == "approve"]
                    if len(approves) >= int(rec["required_approvals"]):
                        new_status = "approved"
                        resolved_at = ts

                self._store.execute(
                    """
                    UPDATE approval_quorums
                    SET votes_json = ?, status = ?, updated_at = ?, resolved_at = ?
                    WHERE approval_id = ?
                    """,
                    (json.dumps(votes, separators=(",", ":")), new_status, ts, resolved_at, aid),
                )
                updated = self._store.fetchone("SELECT * FROM approval_quorums WHERE approval_id = ?", (aid,))
                assert updated is not None
                out_quorum = self._row_to_quorum(updated)
        if expired_now:
            raise ValueError("approval quorum has expired")
        assert out_quorum is not None
        return out_quorum


def get_session_collab_store() -> SessionCollabStore:
    global _DEFAULT_COLLAB_STORE
    with _LOCK:
        if _DEFAULT_COLLAB_STORE is None:
            _DEFAULT_COLLAB_STORE = SessionCollabStore()
        return _DEFAULT_COLLAB_STORE


def reset_session_collab_store() -> None:
    global _DEFAULT_COLLAB_STORE
    with _LOCK:
        _DEFAULT_COLLAB_STORE = None


__all__ = [
    "COLLAB_ROLE_RANK",
    "COLLAB_ROLES",
    "QUORUM_ELIGIBLE_ROLES",
    "STEER_ELIGIBLE_ROLES",
    "SessionCollabStore",
    "VALID_SURFACES",
    "VALID_VOTE_DECISIONS",
    "default_collab_store_path",
    "get_session_collab_store",
    "has_initialized_collab_store",
    "reset_session_collab_store",
]
