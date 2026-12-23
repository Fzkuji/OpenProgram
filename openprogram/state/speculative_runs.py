"""Durable RelationalStore for speculative Best-of-N / tree-search execution runs & branches."""
from __future__ import annotations

import json
import math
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

_SQL_V1_SQLITE = """
CREATE TABLE IF NOT EXISTS speculative_runs (
    search_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    org_id TEXT,
    session_id TEXT,
    parent_execution_id TEXT,
    prompt TEXT NOT NULL DEFAULT '',
    strategy TEXT NOT NULL,
    n_branches INTEGER NOT NULL DEFAULT 3,
    total_budget_usd REAL,
    spent_usd REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'queued',
    winning_branch_id TEXT,
    selection_report_json TEXT NOT NULL DEFAULT '{}',
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    completed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_spec_runs_ws_created
    ON speculative_runs(workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS speculative_branches (
    branch_id TEXT PRIMARY KEY,
    search_id TEXT NOT NULL,
    parent_branch_id TEXT,
    depth INTEGER NOT NULL DEFAULT 0,
    execution_id TEXT,
    sandbox_id TEXT,
    checkpoint_id TEXT,
    mesh_node_id TEXT,
    model_id TEXT NOT NULL DEFAULT '',
    temperature REAL NOT NULL DEFAULT 0.7,
    status TEXT NOT NULL DEFAULT 'pending',
    verifier_score REAL NOT NULL DEFAULT 0.0,
    arena_elo REAL NOT NULL DEFAULT 1500.0,
    taint_violations INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    output_text TEXT NOT NULL DEFAULT '',
    diff_stat_json TEXT NOT NULL DEFAULT '{}',
    verifier_report_json TEXT NOT NULL DEFAULT '{}',
    prune_reason TEXT,
    created_at REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_spec_branches_search
    ON speculative_branches(search_id, created_at ASC);
"""

_SQL_V1_POSTGRES = (
    _SQL_V1_SQLITE
    .replace(" REAL NOT NULL", " DOUBLE PRECISION NOT NULL")
    .replace(" REAL,", " DOUBLE PRECISION,")
    .replace(" REAL\n", " DOUBLE PRECISION\n")
)

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create speculative_runs and speculative_branches tables",
        sql_sqlite=_SQL_V1_SQLITE,
        sql_postgres=_SQL_V1_POSTGRES,
    ),
)

_STORE_LOCK = threading.Lock()
_DEFAULT_STORE: SpeculativeRunStore | None = None


def _finite_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


class SpeculativeRunStore:
    """Thread-safe repository tracking speculative branch races & tree-search rollouts."""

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
            self._store = open_relational_store("speculative_runs", resolved)
        self._store.apply_migrations("speculative_runs", _MIGRATIONS)

    @staticmethod
    def _default_path() -> Path:
        return get_state_dir() / "sandboxes" / "speculative_runs.sqlite"

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _row_to_run(row: Any) -> dict[str, Any]:
        d = dict(row)
        for jkey, outkey in (("selection_report_json", "selection_report"), ("config_json", "config")):
            raw = d.pop(jkey, None)
            try:
                parsed = json.loads(str(raw or "{}"))
            except ValueError:
                parsed = {}
            d[outkey] = parsed if isinstance(parsed, dict) else {}
        return d

    @staticmethod
    def _row_to_branch(row: Any) -> dict[str, Any]:
        d = dict(row)
        for jkey, outkey in (("diff_stat_json", "diff_stat"), ("verifier_report_json", "verifier_report")):
            raw = d.pop(jkey, None)
            try:
                parsed = json.loads(str(raw or "{}"))
            except ValueError:
                parsed = {}
            d[outkey] = parsed if isinstance(parsed, dict) else {}
        return d

    def create_run(
        self,
        *,
        search_id: str | None = None,
        workspace_id: str = "default",
        org_id: str | None = None,
        session_id: str | None = None,
        parent_execution_id: str | None = None,
        prompt: str = "",
        strategy: str = "best_of_n",
        n_branches: int = 3,
        total_budget_usd: float | None = None,
        config: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        sid = str(search_id or f"sp_{secrets.token_hex(10)}").strip()
        ts = float(now) if now is not None else time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO speculative_runs (
                    search_id, workspace_id, org_id, session_id, parent_execution_id,
                    prompt, strategy, n_branches, total_budget_usd, spent_usd, status,
                    winning_branch_id, selection_report_json, config_json, created_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 'running', NULL, '{}', ?, ?, NULL)
                """,
                (
                    sid,
                    str(workspace_id or "default").strip() or "default",
                    org_id,
                    session_id,
                    parent_execution_id,
                    str(prompt or "")[:32768],
                    str(strategy),
                    max(1, int(n_branches)),
                    float(total_budget_usd) if total_budget_usd is not None else None,
                    json.dumps(config or {}, ensure_ascii=False, separators=(",", ":")),
                    ts,
                ),
            )
            row = self._store.fetchone("SELECT * FROM speculative_runs WHERE search_id = ?", (sid,))
            assert row is not None
            return self._row_to_run(row)

    def get_run(self, search_id: str, *, workspace_id: str | None = None) -> dict[str, Any] | None:
        sid = str(search_id or "").strip()
        if not sid:
            return None
        with self._lock:
            row = self._store.fetchone("SELECT * FROM speculative_runs WHERE search_id = ?", (sid,))
            if row is None:
                return None
            if workspace_id is not None and str(row["workspace_id"]) != workspace_id:
                return None
            return self._row_to_run(row)

    def list_runs(
        self,
        *,
        workspace_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(500, int(limit)))
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM speculative_runs {where} ORDER BY created_at DESC LIMIT ?",
                (*params, lim),
            )
            return [self._row_to_run(r) for r in rows]

    def update_run(
        self,
        search_id: str,
        *,
        status: str | None = None,
        winning_branch_id: str | None = None,
        selection_report: dict[str, Any] | None = None,
        spent_usd: float | None = None,
        completed_at: float | None = None,
    ) -> dict[str, Any] | None:
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM speculative_runs WHERE search_id = ?", (search_id,))
            if row is None:
                return None
            self._store.execute(
                """
                UPDATE speculative_runs
                SET status = ?, winning_branch_id = ?, selection_report_json = ?, spent_usd = ?, completed_at = ?
                WHERE search_id = ?
                """,
                (
                    status if status is not None else str(row["status"]),
                    winning_branch_id if winning_branch_id is not None else row["winning_branch_id"],
                    (
                        json.dumps(selection_report, ensure_ascii=False, separators=(",", ":"))
                        if selection_report is not None
                        else str(row["selection_report_json"])
                    ),
                    max(0.0, _finite_float(spent_usd, float(row["spent_usd"])))
                    if spent_usd is not None
                    else float(row["spent_usd"]),
                    completed_at if completed_at is not None else row["completed_at"],
                    search_id,
                ),
            )
            fresh = self._store.fetchone("SELECT * FROM speculative_runs WHERE search_id = ?", (search_id,))
            return self._row_to_run(fresh) if fresh is not None else None

    def add_spent_usd(self, search_id: str, delta_usd: float) -> float:
        delta = max(0.0, _finite_float(delta_usd, 0.0))
        with self._lock, self._store.transaction():
            self._store.execute(
                "UPDATE speculative_runs SET spent_usd = spent_usd + ? WHERE search_id = ?",
                (delta, search_id),
            )
            row = self._store.fetchone("SELECT spent_usd FROM speculative_runs WHERE search_id = ?", (search_id,))
            return float(row["spent_usd"]) if row is not None else 0.0

    def create_branch(
        self,
        *,
        branch_id: str | None = None,
        search_id: str,
        parent_branch_id: str | None = None,
        depth: int = 0,
        execution_id: str | None = None,
        sandbox_id: str | None = None,
        checkpoint_id: str | None = None,
        mesh_node_id: str | None = None,
        model_id: str = "",
        temperature: float = 0.7,
        now: float | None = None,
    ) -> dict[str, Any]:
        bid = str(branch_id or f"spb_{secrets.token_hex(8)}").strip()
        ts = float(now) if now is not None else time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO speculative_branches (
                    branch_id, search_id, parent_branch_id, depth, execution_id,
                    sandbox_id, checkpoint_id, mesh_node_id, model_id, temperature,
                    status, verifier_score, arena_elo, taint_violations, cost_usd,
                    output_text, diff_stat_json, verifier_report_json, prune_reason,
                    created_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', 0.0, 1500.0, 0, 0.0, '', '{}', '{}', NULL, ?, NULL)
                """,
                (
                    bid,
                    str(search_id),
                    parent_branch_id,
                    max(0, int(depth)),
                    execution_id,
                    sandbox_id,
                    checkpoint_id,
                    mesh_node_id,
                    str(model_id or "")[:128],
                    _finite_float(temperature, 0.7),
                    ts,
                ),
            )
            row = self._store.fetchone("SELECT * FROM speculative_branches WHERE branch_id = ?", (bid,))
            assert row is not None
            return self._row_to_branch(row)

    def get_branch(self, branch_id: str) -> dict[str, Any] | None:
        bid = str(branch_id or "").strip()
        if not bid:
            return None
        with self._lock:
            row = self._store.fetchone("SELECT * FROM speculative_branches WHERE branch_id = ?", (bid,))
            return self._row_to_branch(row) if row is not None else None

    def list_branches(self, search_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM speculative_branches WHERE search_id = ? ORDER BY depth ASC, created_at ASC",
                (str(search_id),),
            )
            return [self._row_to_branch(r) for r in rows]

    def update_branch(self, branch_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM speculative_branches WHERE branch_id = ?", (branch_id,))
            if row is None:
                return None
            sets: list[str] = []
            params: list[Any] = []
            mapping = {
                "status": ("status", str),
                "verifier_score": ("verifier_score", lambda x: _finite_float(x, 0.0)),
                "arena_elo": ("arena_elo", lambda x: _finite_float(x, 1500.0)),
                "taint_violations": ("taint_violations", lambda x: max(0, int(x))),
                "cost_usd": ("cost_usd", lambda x: max(0.0, _finite_float(x, 0.0))),
                "output_text": ("output_text", lambda x: str(x or "")[:65536]),
                "sandbox_id": ("sandbox_id", lambda x: x),
                "checkpoint_id": ("checkpoint_id", lambda x: x),
                "mesh_node_id": ("mesh_node_id", lambda x: x),
                "prune_reason": ("prune_reason", lambda x: str(x)[:512] if x is not None else None),
                "finished_at": ("finished_at", lambda x: float(x) if x is not None else None),
                "diff_stat": ("diff_stat_json", lambda x: json.dumps(x or {}, ensure_ascii=False, separators=(",", ":"))),
                "verifier_report": ("verifier_report_json", lambda x: json.dumps(x or {}, ensure_ascii=False, separators=(",", ":"))),
            }
            for key, (col, conv) in mapping.items():
                if key in fields:
                    sets.append(f"{col} = ?")
                    params.append(conv(fields[key]))
            if sets:
                params.append(branch_id)
                self._store.execute(
                    f"UPDATE speculative_branches SET {', '.join(sets)} WHERE branch_id = ?",
                    tuple(params),
                )
            fresh = self._store.fetchone("SELECT * FROM speculative_branches WHERE branch_id = ?", (branch_id,))
            return self._row_to_branch(fresh) if fresh is not None else None


def get_speculative_run_store() -> SpeculativeRunStore:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = SpeculativeRunStore()
        return _DEFAULT_STORE


def reset_speculative_run_store() -> None:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        inst = _DEFAULT_STORE
        _DEFAULT_STORE = None
    if inst is not None:
        inst.close()


__all__ = [
    "SpeculativeRunStore",
    "get_speculative_run_store",
    "reset_speculative_run_store",
]
