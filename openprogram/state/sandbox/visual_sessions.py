"""Durable SQLite + PostgreSQL RelationalStore for Cloud Sandbox & Mesh Visual Browser/Desktop sessions."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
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
    configured_relational_dialect,
    open_relational_store,
)

VALID_HOST_KINDS = frozenset({"sandbox", "mesh_node"})
VALID_VISUAL_MODES = frozenset({"cdp_browser", "xvfb_desktop"})
VALID_VISUAL_STATUSES = frozenset({
    "starting",
    "agent_active",
    "awaiting_human",
    "human_takeover",
    "closed",
})
ACTIVE_VISUAL_STATUSES = frozenset({
    "starting",
    "agent_active",
    "awaiting_human",
    "human_takeover",
})
_SAFE_VISUAL_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,96}$")

_SQL_V1_SQLITE = """
CREATE TABLE IF NOT EXISTS visual_sessions (
    visual_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    org_id TEXT,
    host_kind TEXT NOT NULL DEFAULT 'sandbox',
    sandbox_id TEXT,
    node_id TEXT,
    session_id TEXT,
    execution_id TEXT,
    wait_id TEXT,
    mode TEXT NOT NULL DEFAULT 'cdp_browser',
    profile_volume_id TEXT,
    viewport_width INTEGER NOT NULL DEFAULT 1280,
    viewport_height INTEGER NOT NULL DEFAULT 800,
    current_url TEXT NOT NULL DEFAULT 'about:blank',
    status TEXT NOT NULL DEFAULT 'agent_active',
    takeover_reason TEXT,
    takeover_actor TEXT,
    takeover_token_hash TEXT,
    takeover_expires_at REAL,
    frame_seq INTEGER NOT NULL DEFAULT 0,
    last_frame_digest TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    closed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_visual_ws_status
    ON visual_sessions(workspace_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_visual_node_status
    ON visual_sessions(node_id, status);
CREATE INDEX IF NOT EXISTS idx_visual_sbx_status
    ON visual_sessions(sandbox_id, status);

CREATE TABLE IF NOT EXISTS visual_action_audit (
    audit_id TEXT PRIMARY KEY,
    visual_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    actor TEXT NOT NULL,
    actor_principal TEXT,
    action TEXT NOT NULL,
    target_summary TEXT NOT NULL DEFAULT '',
    frame_digest TEXT,
    dom_hash TEXT,
    taint_tier TEXT NOT NULL DEFAULT 'trusted_owner',
    outcome TEXT NOT NULL DEFAULT 'ok',
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_visual_audit_sess
    ON visual_action_audit(visual_id, created_at DESC);
"""

_SQL_V1_POSTGRES = """
CREATE TABLE IF NOT EXISTS visual_sessions (
    visual_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    org_id TEXT,
    host_kind TEXT NOT NULL DEFAULT 'sandbox',
    sandbox_id TEXT,
    node_id TEXT,
    session_id TEXT,
    execution_id TEXT,
    wait_id TEXT,
    mode TEXT NOT NULL DEFAULT 'cdp_browser',
    profile_volume_id TEXT,
    viewport_width INTEGER NOT NULL DEFAULT 1280,
    viewport_height INTEGER NOT NULL DEFAULT 800,
    current_url TEXT NOT NULL DEFAULT 'about:blank',
    status TEXT NOT NULL DEFAULT 'agent_active',
    takeover_reason TEXT,
    takeover_actor TEXT,
    takeover_token_hash TEXT,
    takeover_expires_at DOUBLE PRECISION,
    frame_seq BIGINT NOT NULL DEFAULT 0,
    last_frame_digest TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    closed_at DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS idx_visual_ws_status
    ON visual_sessions(workspace_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_visual_node_status
    ON visual_sessions(node_id, status);
CREATE INDEX IF NOT EXISTS idx_visual_sbx_status
    ON visual_sessions(sandbox_id, status);

CREATE TABLE IF NOT EXISTS visual_action_audit (
    audit_id TEXT PRIMARY KEY,
    visual_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    actor TEXT NOT NULL,
    actor_principal TEXT,
    action TEXT NOT NULL,
    target_summary TEXT NOT NULL DEFAULT '',
    frame_digest TEXT,
    dom_hash TEXT,
    taint_tier TEXT NOT NULL DEFAULT 'trusted_owner',
    outcome TEXT NOT NULL DEFAULT 'ok',
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_visual_audit_sess
    ON visual_action_audit(visual_id, created_at DESC);
"""

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create visual_sessions and visual_action_audit tables",
        sql_sqlite=_SQL_V1_SQLITE,
        sql_postgres=_SQL_V1_POSTGRES,
    ),
)

_LOCK = threading.Lock()
_DEFAULT_VISUAL_STORE: VisualSessionStore | None = None


def default_visual_store_path() -> Path:
    return get_state_dir() / "sandboxes" / "visual_sessions.sqlite"


def has_initialized_visual_store() -> bool:
    """Return True if the visual session store is already initialized or configured."""
    return (
        _DEFAULT_VISUAL_STORE is not None
        or configured_relational_dialect() == "postgres"
        or default_visual_store_path().exists()
    )


def hash_takeover_token(raw_token: str) -> str:
    return hashlib.sha256(str(raw_token).encode("utf-8")).hexdigest()


def _normalize_id(value: str, *, field: str = "visual_id") -> str:
    clean = str(value or "").strip()
    if not _SAFE_VISUAL_ID_RE.fullmatch(clean):
        raise ValueError(f"invalid {field}: {value!r}")
    return clean


def _loads_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception as exc:
            logging.getLogger(__name__).debug("malformed metadata_json ignored: %s", exc)
    return {}


class VisualSessionStore:
    """Thread-safe dual-dialect store for visual browser/desktop sessions & takeover state."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        resolved = Path(db_path) if db_path is not None else default_visual_store_path()
        resolved.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
        self._db_path = resolved
        self._store = store or open_relational_store("visual_sessions", resolved)
        self._store.apply_migrations("visual_sessions", _MIGRATIONS)

    @staticmethod
    def _row_to_session(row: Any, *, include_token_hash: bool = False) -> dict[str, Any]:
        out = {
            "visual_id": str(row["visual_id"]),
            "workspace_id": str(row["workspace_id"] or "default"),
            "org_id": row["org_id"],
            "host_kind": str(row["host_kind"]),
            "sandbox_id": row["sandbox_id"],
            "node_id": row["node_id"],
            "session_id": row["session_id"],
            "execution_id": row["execution_id"],
            "wait_id": row["wait_id"],
            "mode": str(row["mode"]),
            "profile_volume_id": row["profile_volume_id"],
            "viewport_width": int(row["viewport_width"]),
            "viewport_height": int(row["viewport_height"]),
            "current_url": str(row["current_url"] or "about:blank"),
            "status": str(row["status"]),
            "takeover_reason": row["takeover_reason"],
            "takeover_actor": row["takeover_actor"],
            "takeover_expires_at": (
                float(row["takeover_expires_at"]) if row["takeover_expires_at"] is not None else None
            ),
            "frame_seq": int(row["frame_seq"] or 0),
            "last_frame_digest": row["last_frame_digest"],
            "metadata": _loads_dict(row["metadata_json"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "closed_at": float(row["closed_at"]) if row["closed_at"] is not None else None,
        }
        if include_token_hash:
            out["takeover_token_hash"] = row["takeover_token_hash"]
        return out

    @staticmethod
    def _row_to_audit(row: Any) -> dict[str, Any]:
        return {
            "audit_id": str(row["audit_id"]),
            "visual_id": str(row["visual_id"]),
            "workspace_id": str(row["workspace_id"] or "default"),
            "actor": str(row["actor"]),
            "actor_principal": row["actor_principal"],
            "action": str(row["action"]),
            "target_summary": str(row["target_summary"] or ""),
            "frame_digest": row["frame_digest"],
            "dom_hash": row["dom_hash"],
            "taint_tier": str(row["taint_tier"] or "trusted_owner"),
            "outcome": str(row["outcome"] or "ok"),
            "details": _loads_dict(row["details_json"]),
            "created_at": float(row["created_at"]),
        }

    def create_session(
        self,
        *,
        visual_id: str | None = None,
        workspace_id: str = "default",
        org_id: str | None = None,
        host_kind: str = "sandbox",
        sandbox_id: str | None = None,
        node_id: str | None = None,
        session_id: str | None = None,
        execution_id: str | None = None,
        mode: str = "cdp_browser",
        profile_volume_id: str | None = None,
        viewport_width: int = 1280,
        viewport_height: int = 800,
        current_url: str = "about:blank",
        status: str = "agent_active",
        metadata: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        vid = _normalize_id(visual_id or f"vis_{secrets.token_hex(8)}", field="visual_id")
        ws = str(workspace_id or "default").strip() or "default"
        clean_host = str(host_kind or "sandbox").strip()
        if clean_host not in VALID_HOST_KINDS:
            raise ValueError(f"unsupported host_kind: {host_kind!r}")
        clean_mode = str(mode or "cdp_browser").strip()
        if clean_mode not in VALID_VISUAL_MODES:
            raise ValueError(f"unsupported visual mode: {mode!r}")
        clean_status = str(status or "agent_active").strip()
        if clean_status not in VALID_VISUAL_STATUSES:
            raise ValueError(f"unsupported visual status: {status!r}")
        if clean_host == "sandbox" and not (isinstance(sandbox_id, str) and sandbox_id.strip()):
            raise ValueError("sandbox_id is required when host_kind='sandbox'")
        if clean_host == "mesh_node" and not (isinstance(node_id, str) and node_id.strip()):
            raise ValueError("node_id is required when host_kind='mesh_node'")

        vw = max(320, min(int(viewport_width), 4096))
        vh = max(240, min(int(viewport_height), 4096))
        ts = float(now if now is not None else time.time())
        meta_json = json.dumps(dict(metadata or {}), separators=(",", ":"), sort_keys=True)
        clean_org = str(org_id).strip() if isinstance(org_id, str) and org_id.strip() else None

        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO visual_sessions (
                    visual_id, workspace_id, org_id, host_kind, sandbox_id, node_id,
                    session_id, execution_id, wait_id, mode, profile_volume_id,
                    viewport_width, viewport_height, current_url, status,
                    takeover_reason, takeover_actor, takeover_token_hash, takeover_expires_at,
                    frame_seq, last_frame_digest, metadata_json, created_at, updated_at, closed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, 0, NULL, ?, ?, ?, NULL)
                """,
                (
                    vid,
                    ws,
                    clean_org,
                    clean_host,
                    str(sandbox_id).strip() if sandbox_id else None,
                    str(node_id).strip() if node_id else None,
                    str(session_id).strip() if session_id else None,
                    str(execution_id).strip() if execution_id else None,
                    clean_mode,
                    str(profile_volume_id).strip() if profile_volume_id else None,
                    vw,
                    vh,
                    str(current_url or "about:blank")[:2048],
                    clean_status,
                    meta_json,
                    ts,
                    ts,
                ),
            )
            row = self._store.fetchone("SELECT * FROM visual_sessions WHERE visual_id = ?", (vid,))
        assert row is not None
        return self._row_to_session(row)

    def _recover_expired_row_locked(self, row: Any, ts: float) -> Any:
        if row is None:
            return None
        cur_status = str(row["status"] or "")
        exp = row["takeover_expires_at"]
        if cur_status in {"awaiting_human", "human_takeover"} and exp is not None and float(exp) <= ts:
            vid = str(row["visual_id"])
            self._store.execute(
                """
                UPDATE visual_sessions
                SET status = 'agent_active',
                    takeover_token_hash = NULL,
                    takeover_expires_at = NULL,
                    wait_id = NULL,
                    updated_at = ?
                WHERE visual_id = ? AND status IN ('awaiting_human', 'human_takeover')
                """,
                (ts, vid),
            )
            refreshed = self._store.fetchone("SELECT * FROM visual_sessions WHERE visual_id = ?", (vid,))
            if refreshed is not None:
                return refreshed
        return row

    def get_session(
        self,
        visual_id: str,
        *,
        workspace_id: str | None = None,
        include_token_hash: bool = False,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        vid = str(visual_id or "").strip()
        if not vid or not _SAFE_VISUAL_ID_RE.fullmatch(vid):
            return None
        ts = float(now if now is not None else time.time())
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM visual_sessions WHERE visual_id = ?", (vid,))
            if row is None:
                return None
            if workspace_id is not None and str(row["workspace_id"] or "default") != str(workspace_id):
                return None
            row = self._recover_expired_row_locked(row, ts)
        return self._row_to_session(row, include_token_hash=include_token_hash)

    def list_sessions(
        self,
        *,
        workspace_id: str | None = None,
        status: str | None = None,
        host_kind: str | None = None,
        node_id: str | None = None,
        sandbox_id: str | None = None,
        limit: int = 100,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        ts = float(now if now is not None else time.time())
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(str(workspace_id))
        if status is not None:
            clauses.append("status = ?")
            params.append(str(status))
        if host_kind is not None:
            clauses.append("host_kind = ?")
            params.append(str(host_kind))
        if node_id is not None:
            clauses.append("node_id = ?")
            params.append(str(node_id))
        if sandbox_id is not None:
            clauses.append("sandbox_id = ?")
            params.append(str(sandbox_id))
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        lim = max(1, min(int(limit), 500))
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                UPDATE visual_sessions
                SET status = 'agent_active',
                    takeover_token_hash = NULL,
                    takeover_expires_at = NULL,
                    wait_id = NULL,
                    updated_at = ?
                WHERE status IN ('awaiting_human', 'human_takeover')
                  AND takeover_expires_at IS NOT NULL
                  AND takeover_expires_at <= ?
                """,
                (ts, ts),
            )
            rows = self._store.fetchall(
                f"SELECT * FROM visual_sessions {where_sql} ORDER BY updated_at DESC LIMIT ?",
                (*params, lim),
            )
        return [self._row_to_session(r) for r in rows]

    def update_session(
        self,
        visual_id: str,
        *,
        workspace_id: str | None = None,
        current_url: str | None = None,
        frame_seq: int | None = None,
        last_frame_digest: str | None = None,
        status: str | None = None,
        viewport_width: int | None = None,
        viewport_height: int | None = None,
        metadata: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        vid = _normalize_id(visual_id)
        ts = float(now if now is not None else time.time())
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM visual_sessions WHERE visual_id = ?", (vid,))
            if row is None:
                return None
            if workspace_id is not None and str(row["workspace_id"] or "default") != str(workspace_id):
                return None
            if str(row["status"] or "") == "closed":
                raise ValueError(f"visual session is closed: {vid}")
            sets: list[str] = ["updated_at = ?"]
            params: list[Any] = [ts]
            if current_url is not None:
                sets.append("current_url = ?")
                params.append(str(current_url)[:2048])
            if frame_seq is not None:
                sets.append("frame_seq = ?")
                params.append(int(frame_seq))
            if last_frame_digest is not None:
                sets.append("last_frame_digest = ?")
                params.append(str(last_frame_digest)[:128])
            if status is not None:
                if status not in VALID_VISUAL_STATUSES:
                    raise ValueError(f"unsupported visual status: {status!r}")
                sets.append("status = ?")
                params.append(status)
            if viewport_width is not None:
                sets.append("viewport_width = ?")
                params.append(max(320, min(int(viewport_width), 4096)))
            if viewport_height is not None:
                sets.append("viewport_height = ?")
                params.append(max(240, min(int(viewport_height), 4096)))
            if metadata is not None:
                merged = _loads_dict(row["metadata_json"])
                merged.update(metadata)
                sets.append("metadata_json = ?")
                params.append(json.dumps(merged, separators=(",", ":"), sort_keys=True))
            params.append(vid)
            self._store.execute(
                f"UPDATE visual_sessions SET {', '.join(sets)} WHERE visual_id = ? AND status != 'closed'",
                tuple(params),
            )
            updated = self._store.fetchone("SELECT * FROM visual_sessions WHERE visual_id = ?", (vid,))
        return self._row_to_session(updated) if updated is not None else None

    def set_takeover_state(
        self,
        visual_id: str,
        *,
        status: str,
        reason: str | None = None,
        token_hash: str | None = None,
        expires_at: float | None = None,
        wait_id: str | None = None,
        actor: str | None = None,
        workspace_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if status not in VALID_VISUAL_STATUSES:
            raise ValueError(f"unsupported visual status: {status!r}")
        if expires_at is not None and not math.isfinite(float(expires_at)):
            raise ValueError("expires_at must be finite")
        vid = _normalize_id(visual_id)
        ts = float(now if now is not None else time.time())
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM visual_sessions WHERE visual_id = ?", (vid,))
            if row is None:
                return None
            if workspace_id is not None and str(row["workspace_id"] or "default") != str(workspace_id):
                return None
            if str(row["status"]) == "closed":
                raise ValueError("cannot change takeover state on closed visual session")
            sets = ["status = ?", "updated_at = ?"]
            params: list[Any] = [status, ts]
            if reason is not None:
                sets.append("takeover_reason = ?")
                params.append(str(reason)[:1024])
            if token_hash is not None:
                sets.append("takeover_token_hash = ?")
                params.append(str(token_hash))
            if expires_at is not None:
                sets.append("takeover_expires_at = ?")
                params.append(float(expires_at))
            if wait_id is not None:
                sets.append("wait_id = ?")
                params.append(str(wait_id))
            if actor is not None:
                sets.append("takeover_actor = ?")
                params.append(str(actor)[:128])
            params.append(vid)
            self._store.execute(
                f"UPDATE visual_sessions SET {', '.join(sets)} WHERE visual_id = ?",
                tuple(params),
            )
            updated = self._store.fetchone("SELECT * FROM visual_sessions WHERE visual_id = ?", (vid,))
        return self._row_to_session(updated) if updated is not None else None

    def verify_takeover_token(
        self,
        visual_id: str,
        raw_token: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(raw_token, str) or not raw_token.strip():
            return None
        ts = float(now if now is not None else time.time())
        sess = self.get_session(visual_id, include_token_hash=True, now=ts)
        if sess is None:
            return None
        if sess["status"] not in {"awaiting_human", "human_takeover"}:
            return None
        stored_hash = str(sess.get("takeover_token_hash") or "")
        exp = sess.get("takeover_expires_at")
        if not stored_hash or exp is None or float(exp) <= ts:
            return None
        candidate_hash = hash_takeover_token(raw_token.strip())
        if not hmac.compare_digest(stored_hash, candidate_hash):
            return None
        sess.pop("takeover_token_hash", None)
        return sess

    def consume_takeover_token(
        self,
        visual_id: str,
        *,
        takeover_token: str | None = None,
        owner_authenticated: bool = False,
        workspace_id: str | None = None,
        new_status: str = "agent_active",
        clear_wait_id: bool = True,
        now: float | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        """Atomically verify & clear takeover token under lock/FOR UPDATE, returning (updated, prev_wait_id)."""
        if new_status not in VALID_VISUAL_STATUSES:
            raise ValueError(f"unsupported visual status: {new_status!r}")
        vid = _normalize_id(visual_id)
        ts = float(now if now is not None else time.time())
        for_upd = " FOR UPDATE" if self._store.dialect == "postgres" else ""
        with self._lock, self._store.transaction():
            row = self._store.fetchone(
                f"SELECT * FROM visual_sessions WHERE visual_id = ?{for_upd}",
                (vid,),
            )
            if row is None:
                raise FileNotFoundError(f"visual session {visual_id!r} not found")
            if workspace_id is not None and str(row["workspace_id"] or "default") != str(workspace_id):
                raise FileNotFoundError(f"visual session {visual_id!r} not found")
            cur_status = str(row["status"] or "")
            if cur_status == "closed":
                raise ValueError("visual session is closed")
            stored_hash = str(row["takeover_token_hash"] or "")
            exp = row["takeover_expires_at"]
            prev_wait_id = str(row["wait_id"]) if row["wait_id"] else None
            if takeover_token:
                if cur_status not in {"awaiting_human", "human_takeover"} or not stored_hash or exp is None or float(exp) <= ts:
                    raise PermissionError("invalid or expired takeover token")
                if not hmac.compare_digest(stored_hash, hash_takeover_token(takeover_token.strip())):
                    raise PermissionError("invalid or expired takeover token")
            elif not owner_authenticated:
                raise PermissionError("human takeover requires owner auth or valid takeover_token")
            wait_clause = ", wait_id = NULL" if clear_wait_id else ""
            self._store.execute(
                f"""
                UPDATE visual_sessions
                SET status = ?, takeover_token_hash = NULL, takeover_expires_at = NULL{wait_clause},
                    updated_at = ?
                WHERE visual_id = ?
                """,
                (new_status, ts, vid),
            )
            updated = self._store.fetchone("SELECT * FROM visual_sessions WHERE visual_id = ?", (vid,))
        assert updated is not None
        return self._row_to_session(updated), prev_wait_id

    def clear_takeover_token(
        self,
        visual_id: str,
        *,
        new_status: str = "agent_active",
        workspace_id: str | None = None,
        clear_wait_id: bool = False,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if new_status not in VALID_VISUAL_STATUSES:
            raise ValueError(f"unsupported visual status: {new_status!r}")
        vid = _normalize_id(visual_id)
        ts = float(now if now is not None else time.time())
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM visual_sessions WHERE visual_id = ?", (vid,))
            if row is None:
                return None
            if workspace_id is not None and str(row["workspace_id"] or "default") != str(workspace_id):
                return None
            if str(row["status"] or "") == "closed" and new_status != "closed":
                raise ValueError("visual session is closed")
            wait_clause = ", wait_id = NULL" if clear_wait_id else ""
            self._store.execute(
                f"""
                UPDATE visual_sessions
                SET status = ?, takeover_token_hash = NULL, takeover_expires_at = NULL{wait_clause},
                    updated_at = ?
                WHERE visual_id = ?
                """,
                (new_status, ts, vid),
            )
            updated = self._store.fetchone("SELECT * FROM visual_sessions WHERE visual_id = ?", (vid,))
        return self._row_to_session(updated) if updated is not None else None

    def close_session(
        self,
        visual_id: str,
        *,
        workspace_id: str | None = None,
        reason: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        vid = _normalize_id(visual_id)
        ts = float(now if now is not None else time.time())
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM visual_sessions WHERE visual_id = ?", (vid,))
            if row is None:
                return None
            if workspace_id is not None and str(row["workspace_id"] or "default") != str(workspace_id):
                return None
            meta = _loads_dict(row["metadata_json"])
            if reason:
                meta["close_reason"] = str(reason)[:256]
            self._store.execute(
                """
                UPDATE visual_sessions
                SET status = 'closed',
                    takeover_token_hash = NULL,
                    takeover_expires_at = NULL,
                    metadata_json = ?,
                    closed_at = COALESCE(closed_at, ?),
                    updated_at = ?
                WHERE visual_id = ?
                """,
                (json.dumps(meta, separators=(",", ":"), sort_keys=True), ts, ts, vid),
            )
            updated = self._store.fetchone("SELECT * FROM visual_sessions WHERE visual_id = ?", (vid,))
        return self._row_to_session(updated) if updated is not None else None

    def revoke_sessions_for_node(self, node_id: str, *, now: float | None = None) -> int:
        nid = str(node_id or "").strip()
        if not nid:
            return 0
        ts = float(now if now is not None else time.time())
        with self._lock, self._store.transaction():
            cur = self._store.execute(
                """
                UPDATE visual_sessions
                SET status = 'closed',
                    takeover_token_hash = NULL,
                    takeover_expires_at = NULL,
                    closed_at = COALESCE(closed_at, ?),
                    updated_at = ?
                WHERE host_kind = 'mesh_node' AND node_id = ? AND status != 'closed'
                """,
                (ts, ts, nid),
            )
            return int(getattr(cur, "rowcount", 0) or 0)

    def append_audit(
        self,
        *,
        visual_id: str,
        workspace_id: str = "default",
        actor: str = "agent",
        actor_principal: str | None = None,
        action: str,
        target_summary: str = "",
        frame_digest: str | None = None,
        dom_hash: str | None = None,
        taint_tier: str = "trusted_owner",
        outcome: str = "ok",
        details: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        vid = _normalize_id(visual_id)
        aid = f"vaud_{secrets.token_hex(8)}"
        ts = float(now if now is not None else time.time())
        ws = str(workspace_id or "default").strip() or "default"
        details_json = json.dumps(dict(details or {}), separators=(",", ":"), sort_keys=True)[:8192]
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO visual_action_audit (
                    audit_id, visual_id, workspace_id, actor, actor_principal,
                    action, target_summary, frame_digest, dom_hash, taint_tier,
                    outcome, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    aid,
                    vid,
                    ws,
                    str(actor or "agent")[:32],
                    str(actor_principal)[:128] if actor_principal else None,
                    str(action)[:128],
                    str(target_summary)[:512],
                    str(frame_digest)[:128] if frame_digest else None,
                    str(dom_hash)[:128] if dom_hash else None,
                    str(taint_tier or "trusted_owner")[:64],
                    str(outcome or "ok")[:64],
                    details_json,
                    ts,
                ),
            )
            row = self._store.fetchone("SELECT * FROM visual_action_audit WHERE audit_id = ?", (aid,))
        assert row is not None
        return self._row_to_audit(row)

    def list_audit(
        self,
        visual_id: str,
        *,
        workspace_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        vid = str(visual_id or "").strip()
        if not vid or not _SAFE_VISUAL_ID_RE.fullmatch(vid):
            return []
        lim = max(1, min(int(limit), 500))
        clauses = ["visual_id = ?"]
        params: list[Any] = [vid]
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(str(workspace_id))
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM visual_action_audit WHERE {' AND '.join(clauses)} "
                f"ORDER BY created_at DESC LIMIT ?",
                (*params, lim),
            )
        return [self._row_to_audit(r) for r in rows]


def get_visual_session_store() -> VisualSessionStore:
    global _DEFAULT_VISUAL_STORE
    with _LOCK:
        if _DEFAULT_VISUAL_STORE is None:
            _DEFAULT_VISUAL_STORE = VisualSessionStore()
        return _DEFAULT_VISUAL_STORE


def reset_visual_session_store() -> None:
    global _DEFAULT_VISUAL_STORE
    with _LOCK:
        _DEFAULT_VISUAL_STORE = None


__all__ = [
    "ACTIVE_VISUAL_STATUSES",
    "VALID_HOST_KINDS",
    "VALID_VISUAL_MODES",
    "VALID_VISUAL_STATUSES",
    "VisualSessionStore",
    "default_visual_store_path",
    "get_visual_session_store",
    "has_initialized_visual_store",
    "hash_takeover_token",
    "reset_visual_session_store",
]
