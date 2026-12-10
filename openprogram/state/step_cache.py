"""Content-addressed cross-run workflow step memoization store with TTL & invalidation."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import threading
import time
from typing import Any

from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

_SQL_SQLITE_V1 = """
CREATE TABLE IF NOT EXISTS workflow_step_cache (
    cache_key TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    workflow_name TEXT NOT NULL,
    step_name TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    output_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wsc_scope
    ON workflow_step_cache(workspace_id, workflow_name, step_name);
CREATE INDEX IF NOT EXISTS idx_wsc_expires
    ON workflow_step_cache(expires_at);
"""

_SQL_POSTGRES_V1 = _SQL_SQLITE_V1.replace(" REAL NOT NULL", " DOUBLE PRECISION NOT NULL")

_STEP_CACHE_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create workflow_step_cache table and indexes",
        sql_sqlite=_SQL_SQLITE_V1,
        sql_postgres=_SQL_POSTGRES_V1,
    ),
)


def _canonical_encode(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("canonical_input_hash rejects non-finite float (NaN/Inf)")
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__t__": "bytes", "v": bytes(value).hex()}
    if isinstance(value, (tuple, set, frozenset)):
        items = [_canonical_encode(v) for v in value]
        if isinstance(value, (set, frozenset)):
            items.sort(key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
            return {"__t__": "set", "v": items}
        return {"__t__": "tuple", "v": items}
    if isinstance(value, list):
        return [_canonical_encode(v) for v in value]
    if isinstance(value, dict):
        pairs = []
        for k, v in value.items():
            ek = _canonical_encode(k)
            ev = _canonical_encode(v)
            ksort = (type(k).__qualname__, json.dumps(ek, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
            pairs.append((ksort, [ek, ev]))
        pairs.sort(key=lambda item: item[0])
        return {"__t__": "dict", "v": [p[1] for p in pairs]}
    if hasattr(value, "model_dump"):
        return {"__t__": type(value).__qualname__, "v": _canonical_encode(value.model_dump())}
    return {"__t__": type(value).__qualname__, "v": str(value)}


def canonical_input_hash(value: Any) -> str:
    """Return deterministic SHA-256 hex digest for arbitrary step input without type-confusion collisions."""
    encoded = _canonical_encode(value)
    raw = json.dumps(encoded, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _compose_cache_key(workspace_id: str, workflow_name: str, step_name: str, input_hash: str) -> str:
    payload = json.dumps(
        [workspace_id, workflow_name, step_name, input_hash],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class WorkflowStepCacheStore:
    """RelationalStore-backed cross-run step memoization store."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        store: RelationalStore | None = None,
        max_entries: int = 10_000,
    ) -> None:
        self._lock = threading.RLock()
        self._max_entries = max(1, int(max_entries))
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        resolved = db_path or self._default_path()
        self.db_path = resolved
        if store is not None:
            self._store = store
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            self._store = open_relational_store("workflow_step_cache", resolved)
        self._store.apply_migrations("workflow_step_cache", _STEP_CACHE_MIGRATIONS)

    @staticmethod
    def _default_path() -> Path:
        return get_state_dir() / "cache" / "workflow_step_cache.sqlite"

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _clean_scope(workspace_id: str, workflow_name: str, step_name: str) -> tuple[str, str, str]:
        ws = str(workspace_id or "default").strip() or "default"
        wf = str(workflow_name or "").strip()
        st = str(step_name or "").strip()
        if not wf:
            raise ValueError("workflow_name must be non-empty")
        if not st:
            raise ValueError("step_name must be non-empty")
        return ws, wf, st

    def get(
        self,
        workspace_id: str,
        workflow_name: str,
        step_name: str,
        input_hash: str,
        *,
        now: float | None = None,
    ) -> tuple[bool, Any]:
        ws, wf, st = self._clean_scope(workspace_id, workflow_name, step_name)
        ihash = str(input_hash or "").strip()
        if not ihash:
            return False, None
        ckey = _compose_cache_key(ws, wf, st, ihash)
        eff_now = float(time.time() if now is None else now)

        with self._lock:
            row = self._store.fetchone(
                "SELECT output_json, expires_at FROM workflow_step_cache WHERE cache_key = ?",
                (ckey,),
            )
            if row is None:
                return False, None
            if float(row["expires_at"]) <= eff_now:
                with self._store.transaction():
                    self._store.execute("DELETE FROM workflow_step_cache WHERE cache_key = ?", (ckey,))
                return False, None
            try:
                return True, json.loads(str(row["output_json"]))
            except ValueError:
                with self._store.transaction():
                    self._store.execute("DELETE FROM workflow_step_cache WHERE cache_key = ?", (ckey,))
                return False, None

    def put(
        self,
        workspace_id: str,
        workflow_name: str,
        step_name: str,
        input_hash: str,
        output: Any,
        *,
        ttl_s: float,
        now: float | None = None,
    ) -> str | None:
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)):
            raise ValueError("ttl_s must be a positive finite number")
        ttl_val = float(ttl_s)
        if not math.isfinite(ttl_val) or ttl_val <= 0.0:
            raise ValueError("ttl_s must be a positive finite number")
        ws, wf, st = self._clean_scope(workspace_id, workflow_name, step_name)
        ihash = str(input_hash or "").strip()
        if not ihash:
            raise ValueError("input_hash must be non-empty")
        ckey = _compose_cache_key(ws, wf, st, ihash)
        eff_now = float(time.time() if now is None else now)
        exp = eff_now + ttl_val
        out_json = json.dumps(output, ensure_ascii=False, separators=(",", ":"), default=str)

        with self._lock:
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO workflow_step_cache (
                        cache_key, workspace_id, workflow_name, step_name,
                        input_hash, output_json, created_at, expires_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        output_json = excluded.output_json,
                        created_at = excluded.created_at,
                        expires_at = excluded.expires_at
                    """,
                    (ckey, ws, wf, st, ihash, out_json, eff_now, exp),
                )
                self._store.execute(
                    "DELETE FROM workflow_step_cache WHERE expires_at <= ?",
                    (eff_now,),
                )
                cnt_row = self._store.fetchone("SELECT COUNT(*) AS cnt FROM workflow_step_cache", ())
                total = int(cnt_row["cnt"]) if cnt_row is not None else 0
                if total > self._max_entries:
                    excess = total - self._max_entries
                    self._store.execute(
                        "DELETE FROM workflow_step_cache WHERE cache_key IN "
                        "(SELECT cache_key FROM workflow_step_cache ORDER BY created_at ASC LIMIT ?)",
                        (excess,),
                    )
        return ckey

    def invalidate(
        self,
        *,
        workspace_id: str | None = None,
        workflow_name: str | None = None,
        step_name: str | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(str(workspace_id or "default").strip() or "default")
        if workflow_name is not None:
            clauses.append("workflow_name = ?")
            params.append(str(workflow_name).strip())
        if step_name is not None:
            clauses.append("step_name = ?")
            params.append(str(step_name).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            with self._store.transaction():
                cur = self._store.execute(
                    f"DELETE FROM workflow_step_cache {where}",
                    tuple(params),
                )
                return int(cur.rowcount or 0)

    def stats(
        self,
        *,
        workspace_id: str | None = None,
        workflow_name: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        eff_now = float(time.time() if now is None else now)
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(str(workspace_id or "default").strip() or "default")
        if workflow_name is not None:
            clauses.append("workflow_name = ?")
            params.append(str(workflow_name).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            tot = self._store.fetchone(
                f"SELECT COUNT(*) AS cnt FROM workflow_step_cache {where}",
                tuple(params),
            )
            act_clause = f"{where} AND expires_at > ?" if where else "WHERE expires_at > ?"
            act = self._store.fetchone(
                f"SELECT COUNT(*) AS cnt FROM workflow_step_cache {act_clause}",
                tuple(params + [eff_now]),
            )
        return {
            "entries": int(tot["cnt"]) if tot is not None else 0,
            "active_entries": int(act["cnt"]) if act is not None else 0,
        }


_STEP_CACHE_LOCK = threading.Lock()
_DEFAULT_STEP_CACHE: WorkflowStepCacheStore | None = None


def get_workflow_step_cache_store() -> WorkflowStepCacheStore:
    global _DEFAULT_STEP_CACHE
    with _STEP_CACHE_LOCK:
        if _DEFAULT_STEP_CACHE is None:
            _DEFAULT_STEP_CACHE = WorkflowStepCacheStore()
        return _DEFAULT_STEP_CACHE


def reset_workflow_step_cache_store() -> None:
    global _DEFAULT_STEP_CACHE
    with _STEP_CACHE_LOCK:
        st = _DEFAULT_STEP_CACHE
        _DEFAULT_STEP_CACHE = None
    if st is not None:
        st.close()


__all__ = [
    "WorkflowStepCacheStore",
    "canonical_input_hash",
    "get_workflow_step_cache_store",
    "reset_workflow_step_cache_store",
]
