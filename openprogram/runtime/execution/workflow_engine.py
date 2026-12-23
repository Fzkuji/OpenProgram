"""Active durable workflow orchestration: registry, SQLite state/DLQ, signal resume, and recovery."""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field, replace
import hashlib
import inspect
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Callable, Literal, Sequence
import uuid

from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CapabilitySet, ExecutionStatus
from openprogram.runtime.execution.recovery.effects import EffectStatus, EffectStore
from openprogram.runtime.execution.store import ExecutionConflict, ExecutionStore
from openprogram.runtime.execution.workflows import (
    DurableWorkflowRuntime,
    StepDefinition,
)
from openprogram.state import work
from openprogram.state.backend_adapter import get_state_backend_adapter
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)
from openprogram.state.trace_context import (
    bind_trace_context,
    current_traceparent,
    new_child_span,
    parse_traceparent,
)

_log = logging.getLogger(__name__)


def _enter_trace_stack(tp: str | None) -> contextlib.ExitStack:
    stack = contextlib.ExitStack()
    parsed = parse_traceparent(tp)
    if parsed is not None:
        stack.enter_context(bind_trace_context(trace_id=parsed[0], span_id=parsed[1]))
        stack.enter_context(new_child_span())
    return stack

_WORKFLOW_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS workflow_runs (
    execution_id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL,
    workflow_name TEXT NOT NULL,
    session_id TEXT NOT NULL,
    status TEXT NOT NULL,
    input_json TEXT NOT NULL DEFAULT '{}',
    outputs_json TEXT NOT NULL DEFAULT '{}',
    suspended_signal TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 2,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workflow_runs_status
    ON workflow_runs(status, updated_at DESC);
CREATE TABLE IF NOT EXISTS workflow_dlq (
    dlq_id TEXT PRIMARY KEY,
    execution_id TEXT NOT NULL,
    workflow_name TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT 'workflow',
    input_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    replay_count INTEGER NOT NULL DEFAULT 0,
    replayed_execution_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workflow_dlq_status
    ON workflow_dlq(status, created_at DESC);
"""

_WORKFLOW_TIMERS_DDL = """
CREATE TABLE IF NOT EXISTS workflow_timers (
    timer_id TEXT PRIMARY KEY,
    execution_id TEXT NOT NULL,
    signal_key TEXT NOT NULL,
    wake_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    fired_at REAL
);
CREATE INDEX IF NOT EXISTS idx_workflow_timers_due
    ON workflow_timers(status, wake_at ASC);
"""

_WORKFLOW_TIMERS_LEASE_DDL = """
ALTER TABLE workflow_timers ADD COLUMN claimed_by TEXT;
ALTER TABLE workflow_timers ADD COLUMN lease_expires_at REAL;
CREATE INDEX IF NOT EXISTS idx_workflow_timers_lease
    ON workflow_timers(status, lease_expires_at ASC);
"""


@dataclass(frozen=True)
class WorkflowDefinition:
    """Declarative durable workflow registered for execution and scheduling."""

    name: str
    steps_factory: Callable[..., Sequence[StepDefinition | tuple[StepDefinition, Any]]]
    description: str = ""
    max_retries: int = 2
    default_max_concurrency: int = 4
    mode: Literal["sequence", "parallel", "dag"] = "sequence"
    version: str = "1.0"
    query_handlers: dict[str, Callable[["WorkflowRunRecord", dict[str, Any]], Any]] = field(
        default_factory=dict
    )


@dataclass(frozen=True)
class WorkflowRunRecord:
    execution_id: str
    attempt_id: str
    workflow_name: str
    session_id: str
    status: str
    input_data: dict[str, Any] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)
    suspended_signal: str | None = None
    retry_count: int = 0
    max_retries: int = 2
    last_error: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    workspace_id: str = "default"
    parent_execution_id: str | None = None
    traceparent: str | None = None
    compensation_epoch: int = 0

    @property
    def step_namespace(self) -> str:
        """Ordinary retries reuse the epoch. A retry after compensation begins a new one."""
        return f"comp{self.compensation_epoch}" if self.compensation_epoch else ""


@dataclass(frozen=True)
class WorkflowDLQRecord:
    dlq_id: str
    execution_id: str
    workflow_name: str
    attempt_id: str
    session_id: str = "workflow"
    input_data: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    status: str = "pending"
    replay_count: int = 0
    replayed_execution_id: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    workspace_id: str = "default"
    traceparent: str | None = None


class WorkflowRegistry:
    """Thread-safe catalog of named durable workflow definitions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._defs: dict[str, WorkflowDefinition] = {}

    def register(self, definition: WorkflowDefinition) -> WorkflowDefinition:
        name = str(definition.name or "").strip()
        if not name:
            raise ValueError("workflow name must be non-empty")
        normalized = WorkflowDefinition(
            name=name,
            steps_factory=definition.steps_factory,
            description=str(definition.description or ""),
            max_retries=max(0, int(definition.max_retries)),
            default_max_concurrency=max(1, int(definition.default_max_concurrency)),
            mode=definition.mode,
            version=str(definition.version or "1.0"),
            query_handlers=dict(definition.query_handlers or {}),
        )
        with self._lock:
            self._defs[name] = normalized
        return normalized

    def unregister(self, name: str) -> bool:
        with self._lock:
            return self._defs.pop(name, None) is not None

    def get(self, name: str) -> WorkflowDefinition | None:
        with self._lock:
            return self._defs.get(name)

    def list_names(self) -> list[str]:
        with self._lock:
            return sorted(self._defs.keys())

    def list_definitions(self) -> list[WorkflowDefinition]:
        with self._lock:
            return [self._defs[k] for k in sorted(self._defs)]


class WorkflowStateStore:
    """WAL-mode SQLite / PostgreSQL persistence for workflow runs and dead-lettered failures."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        relational: RelationalStore | None = None,
    ) -> None:
        self._relational = relational
        self._lock = threading.Lock()
        if relational is None and configured_relational_dialect() == "postgres":
            relational = open_relational_store(
                "workflow_state",
                Path(db_path) if db_path is not None else Path("workflows.sqlite"),
            )
            self._relational = relational
        if relational is not None:
            self.path = relational.db_path or Path("workflows.sqlite")
            self._conn: Any = relational
            relational.apply_migrations(
                "workflow_state",
                [
                    SchemaMigration(version=1, description="initial workflow runs and DLQ", sql_sqlite=_WORKFLOW_SCHEMA_SQL),
                    SchemaMigration(version=2, description="durable workflow timers", sql_sqlite=_WORKFLOW_TIMERS_DDL),
                    SchemaMigration(
                        version=3,
                        description="lease columns for durable workflow timers",
                        sql_sqlite=_WORKFLOW_TIMERS_LEASE_DDL,
                        sql_postgres=(
                            "ALTER TABLE workflow_timers ADD COLUMN IF NOT EXISTS claimed_by TEXT;\n"
                            "ALTER TABLE workflow_timers ADD COLUMN IF NOT EXISTS lease_expires_at DOUBLE PRECISION;\n"
                            "CREATE INDEX IF NOT EXISTS idx_workflow_timers_lease ON workflow_timers(status, lease_expires_at ASC);"
                        ),
                    ),
                    SchemaMigration(
                        version=4,
                        description="workspace_id column for workflow runs and DLQ",
                        sql_sqlite=(
                            "ALTER TABLE workflow_runs ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default';\n"
                            "ALTER TABLE workflow_dlq ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default';\n"
                            "CREATE INDEX IF NOT EXISTS idx_workflow_runs_ws ON workflow_runs(workspace_id, updated_at DESC);\n"
                            "CREATE INDEX IF NOT EXISTS idx_workflow_dlq_ws ON workflow_dlq(workspace_id, created_at DESC);"
                        ),
                        sql_postgres=(
                            "ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS workspace_id TEXT NOT NULL DEFAULT 'default';\n"
                            "ALTER TABLE workflow_dlq ADD COLUMN IF NOT EXISTS workspace_id TEXT NOT NULL DEFAULT 'default';\n"
                            "CREATE INDEX IF NOT EXISTS idx_workflow_runs_ws ON workflow_runs(workspace_id, updated_at DESC);\n"
                            "CREATE INDEX IF NOT EXISTS idx_workflow_dlq_ws ON workflow_dlq(workspace_id, created_at DESC);"
                        ),
                    ),
                    SchemaMigration(
                        version=5,
                        description="parent_execution_id column for child workflow lineage",
                        sql_sqlite=(
                            "ALTER TABLE workflow_runs ADD COLUMN parent_execution_id TEXT;\n"
                            "CREATE INDEX IF NOT EXISTS idx_workflow_runs_parent ON workflow_runs(parent_execution_id);"
                        ),
                        sql_postgres=(
                            "ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS parent_execution_id TEXT;\n"
                            "CREATE INDEX IF NOT EXISTS idx_workflow_runs_parent ON workflow_runs(parent_execution_id);"
                        ),
                    ),
                    SchemaMigration(
                        version=6,
                        description="W3C traceparent column on workflow_runs and workflow_dlq",
                        sql_sqlite=(
                            "ALTER TABLE workflow_runs ADD COLUMN traceparent TEXT;\n"
                            "ALTER TABLE workflow_dlq ADD COLUMN traceparent TEXT;"
                        ),
                        sql_postgres=(
                            "ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS traceparent TEXT;\n"
                            "ALTER TABLE workflow_dlq ADD COLUMN IF NOT EXISTS traceparent TEXT;"
                        ),
                    ),
                    SchemaMigration(
                        version=7,
                        description="persist the current workflow compensation epoch",
                        sql_sqlite="ALTER TABLE workflow_runs ADD COLUMN compensation_epoch INTEGER NOT NULL DEFAULT 0;",
                        sql_postgres=(
                            "ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS "
                            "compensation_epoch INTEGER NOT NULL DEFAULT 0;"
                        ),
                    ),
                ],
            )
            return
        self.path = Path(db_path) if db_path is not None else Path("workflows.sqlite")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(_WORKFLOW_SCHEMA_SQL + "\n" + _WORKFLOW_TIMERS_DDL)
            rcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(workflow_runs)").fetchall()}
            if "compensation_epoch" not in rcols:
                self._conn.execute(
                    "ALTER TABLE workflow_runs ADD COLUMN compensation_epoch INTEGER NOT NULL DEFAULT 0"
                )
            if "workspace_id" not in rcols:
                self._conn.execute(
                    "ALTER TABLE workflow_runs ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default'"
                )
            if "parent_execution_id" not in rcols:
                self._conn.execute(
                    "ALTER TABLE workflow_runs ADD COLUMN parent_execution_id TEXT"
                )
            if "traceparent" not in rcols:
                self._conn.execute(
                    "ALTER TABLE workflow_runs ADD COLUMN traceparent TEXT"
                )
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(workflow_dlq)").fetchall()}
            if "session_id" not in cols:
                self._conn.execute(
                    "ALTER TABLE workflow_dlq ADD COLUMN session_id TEXT NOT NULL DEFAULT 'workflow'"
                )
            if "workspace_id" not in cols:
                self._conn.execute(
                    "ALTER TABLE workflow_dlq ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default'"
                )
            if "traceparent" not in cols:
                self._conn.execute(
                    "ALTER TABLE workflow_dlq ADD COLUMN traceparent TEXT"
                )
            tcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(workflow_timers)").fetchall()}
            if "claimed_by" not in tcols:
                self._conn.execute("ALTER TABLE workflow_timers ADD COLUMN claimed_by TEXT")
            if "lease_expires_at" not in tcols:
                self._conn.execute("ALTER TABLE workflow_timers ADD COLUMN lease_expires_at REAL")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_workflow_timers_lease ON workflow_timers(status, lease_expires_at ASC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_workflow_runs_ws ON workflow_runs(workspace_id, updated_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_workflow_runs_parent ON workflow_runs(parent_execution_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_workflow_dlq_ws ON workflow_dlq(workspace_id, created_at DESC)"
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> WorkflowRunRecord:
        try:
            input_data = json.loads(row["input_json"] or "{}")
        except (TypeError, ValueError):
            input_data = {}
        try:
            outputs = json.loads(row["outputs_json"] or "{}")
        except (TypeError, ValueError):
            outputs = {}
        keys = row.keys() if hasattr(row, "keys") else ()
        return WorkflowRunRecord(
            execution_id=str(row["execution_id"]),
            attempt_id=str(row["attempt_id"]),
            workflow_name=str(row["workflow_name"]),
            session_id=str(row["session_id"]),
            status=str(row["status"]),
            input_data=input_data if isinstance(input_data, dict) else {},
            outputs=outputs if isinstance(outputs, dict) else {},
            suspended_signal=row["suspended_signal"],
            retry_count=int(row["retry_count"]),
            compensation_epoch=int(row["compensation_epoch"]),
            max_retries=int(row["max_retries"]),
            last_error=row["last_error"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            workspace_id=str(row["workspace_id"]) if "workspace_id" in keys and row["workspace_id"] else "default",
            parent_execution_id=(
                str(row["parent_execution_id"])
                if "parent_execution_id" in keys and row["parent_execution_id"]
                else None
            ),
            traceparent=(
                str(row["traceparent"])
                if "traceparent" in keys and row["traceparent"]
                else None
            ),
        )

    @staticmethod
    def _row_to_dlq(row: sqlite3.Row) -> WorkflowDLQRecord:
        try:
            input_data = json.loads(row["input_json"] or "{}")
        except (TypeError, ValueError):
            input_data = {}
        keys = row.keys() if hasattr(row, "keys") else ()
        return WorkflowDLQRecord(
            dlq_id=str(row["dlq_id"]),
            execution_id=str(row["execution_id"]),
            workflow_name=str(row["workflow_name"]),
            attempt_id=str(row["attempt_id"]),
            session_id=str(row["session_id"]) if "session_id" in keys and row["session_id"] else "workflow",
            input_data=input_data if isinstance(input_data, dict) else {},
            error=str(row["error"]),
            status=str(row["status"]),
            replay_count=int(row["replay_count"]),
            replayed_execution_id=row["replayed_execution_id"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            workspace_id=str(row["workspace_id"]) if "workspace_id" in keys and row["workspace_id"] else "default",
            traceparent=(
                str(row["traceparent"])
                if "traceparent" in keys and row["traceparent"]
                else None
            ),
        )

    def create_run_if_absent(self, rec: WorkflowRunRecord) -> bool:
        """Atomically insert ``rec`` only when ``execution_id`` does not already exist."""
        ws = str(rec.workspace_id or "default").strip() or "default"
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO workflow_runs (
                    execution_id, attempt_id, workflow_name, session_id, status,
                    input_json, outputs_json, suspended_signal, retry_count, compensation_epoch,
                    max_retries, last_error, created_at, updated_at, workspace_id, parent_execution_id, traceparent
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(execution_id) DO NOTHING
                """,
                (
                    rec.execution_id,
                    rec.attempt_id,
                    rec.workflow_name,
                    rec.session_id,
                    rec.status,
                    json.dumps(rec.input_data, ensure_ascii=False, default=str),
                    json.dumps(rec.outputs, ensure_ascii=False, default=str),
                    rec.suspended_signal,
                    int(rec.retry_count),
                    int(rec.compensation_epoch),
                    int(rec.max_retries),
                    rec.last_error,
                    float(rec.created_at),
                    float(rec.updated_at),
                    ws,
                    rec.parent_execution_id,
                    rec.traceparent,
                ),
            )
            self._conn.commit()
            return int(getattr(cur, "rowcount", 0) or 0) == 1

    def is_cancelled(self, execution_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM workflow_runs WHERE execution_id = ?",
                (str(execution_id),),
            ).fetchone()
            return row is not None and str(row["status"]) == "cancelled"

    def mark_cancelled_if_active(
        self,
        execution_id: str,
        *,
        reason: str = "cancelled_by_user",
        updated_at: float | None = None,
        outputs: dict[str, Any] | None = None,
    ) -> tuple[bool, WorkflowRunRecord | None]:
        """Atomically cancel ``execution_id`` if not already terminal; returns ``(changed, record)``."""
        ts = time.time() if updated_at is None else float(updated_at)
        out_json = (
            json.dumps(outputs, ensure_ascii=False, default=str) if outputs is not None else None
        )
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE workflow_runs
                   SET status = 'cancelled',
                       suspended_signal = NULL,
                       last_error = COALESCE(NULLIF(last_error, ''), ?),
                       updated_at = ?,
                       outputs_json = COALESCE(?, outputs_json)
                 WHERE execution_id = ?
                   AND status NOT IN ('completed', 'dead_lettered', 'cancelled')
                """,
                (str(reason or "cancelled_by_user"), ts, out_json, str(execution_id)),
            )
            self._conn.commit()
            changed = int(getattr(cur, "rowcount", 0) or 0) == 1
            row = self._conn.execute(
                "SELECT * FROM workflow_runs WHERE execution_id = ?",
                (str(execution_id),),
            ).fetchone()
            return changed, (self._row_to_run(row) if row is not None else None)

    def upsert_run(self, rec: WorkflowRunRecord) -> WorkflowRunRecord:
        ws = str(rec.workspace_id or "default").strip() or "default"
        guard = "" if rec.status == "cancelled" else " WHERE workflow_runs.status != 'cancelled'"
        with self._lock:
            self._conn.execute(
                f"""
                INSERT INTO workflow_runs (
                    execution_id, attempt_id, workflow_name, session_id, status,
                    input_json, outputs_json, suspended_signal, retry_count, compensation_epoch,
                    max_retries, last_error, created_at, updated_at, workspace_id, parent_execution_id, traceparent
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(execution_id) DO UPDATE SET
                    attempt_id = excluded.attempt_id,
                    status = excluded.status,
                    outputs_json = excluded.outputs_json,
                    suspended_signal = excluded.suspended_signal,
                    retry_count = excluded.retry_count,
                    compensation_epoch = excluded.compensation_epoch,
                    max_retries = excluded.max_retries,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at,
                    workspace_id = excluded.workspace_id,
                    parent_execution_id = COALESCE(excluded.parent_execution_id, workflow_runs.parent_execution_id),
                    traceparent = COALESCE(excluded.traceparent, workflow_runs.traceparent)
                {guard}
                """,
                (
                    rec.execution_id,
                    rec.attempt_id,
                    rec.workflow_name,
                    rec.session_id,
                    rec.status,
                    json.dumps(rec.input_data, ensure_ascii=False, default=str),
                    json.dumps(rec.outputs, ensure_ascii=False, default=str),
                    rec.suspended_signal,
                    int(rec.retry_count),
                    int(rec.compensation_epoch),
                    int(rec.max_retries),
                    rec.last_error,
                    float(rec.created_at),
                    float(rec.updated_at),
                    ws,
                    rec.parent_execution_id,
                    rec.traceparent,
                ),
            )
            self._conn.commit()
        return rec

    def list_child_runs(self, parent_execution_id: str) -> list[WorkflowRunRecord]:
        pid = str(parent_execution_id or "").strip()
        if not pid:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM workflow_runs WHERE parent_execution_id = ? ORDER BY created_at ASC",
                (pid,),
            ).fetchall()
            return [self._row_to_run(r) for r in rows]

    def cancel_timers_for_execution(self, execution_id: str) -> int:
        eid = str(execution_id or "").strip()
        if not eid:
            return 0
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE workflow_timers
                SET status = 'cancelled', fired_at = ?
                WHERE execution_id = ? AND status IN ('pending', 'leased', 'firing')
                """,
                (now, eid),
            )
            self._conn.commit()
            return int(getattr(cur, "rowcount", 0) or 0)

    def get_run(self, execution_id: str) -> WorkflowRunRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM workflow_runs WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            return self._row_to_run(row) if row is not None else None

    def list_runs(
        self,
        *,
        status: str | None = None,
        workflow_name: str | None = None,
        session_id: str | None = None,
        workspace_id: str | None = None,
        limit: int = 100,
    ) -> list[WorkflowRunRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if workflow_name is not None:
            clauses.append("workflow_name = ?")
            params.append(workflow_name)
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM workflow_runs {where} ORDER BY updated_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
            return [self._row_to_run(r) for r in rows]

    def enqueue_dlq(
        self,
        *,
        execution_id: str,
        workflow_name: str,
        attempt_id: str,
        session_id: str = "workflow",
        workspace_id: str = "default",
        input_data: dict[str, Any],
        error: str,
        traceparent: str | None = None,
    ) -> WorkflowDLQRecord:
        now = time.time()
        dlq_id = f"dlq_{uuid.uuid4().hex[:12]}"
        ws = str(workspace_id or "default").strip() or "default"
        rec = WorkflowDLQRecord(
            dlq_id=dlq_id,
            execution_id=execution_id,
            workflow_name=workflow_name,
            attempt_id=attempt_id,
            session_id=str(session_id or "workflow"),
            input_data=dict(input_data),
            error=str(error or "workflow failed"),
            status="pending",
            replay_count=0,
            replayed_execution_id=None,
            created_at=now,
            updated_at=now,
            workspace_id=ws,
            traceparent=traceparent,
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO workflow_dlq (
                    dlq_id, execution_id, workflow_name, attempt_id, session_id, input_json,
                    error, status, replay_count, replayed_execution_id, created_at, updated_at, workspace_id, traceparent
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec.dlq_id,
                    rec.execution_id,
                    rec.workflow_name,
                    rec.attempt_id,
                    rec.session_id,
                    json.dumps(rec.input_data, ensure_ascii=False, default=str),
                    rec.error,
                    rec.status,
                    rec.replay_count,
                    rec.replayed_execution_id,
                    rec.created_at,
                    rec.updated_at,
                    rec.workspace_id,
                    rec.traceparent,
                ),
            )
            self._conn.commit()
        return rec

    def get_dlq(self, dlq_id: str) -> WorkflowDLQRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM workflow_dlq WHERE dlq_id = ?",
                (dlq_id,),
            ).fetchone()
            return self._row_to_dlq(row) if row is not None else None

    def list_dlq(
        self,
        *,
        status: str | None = None,
        session_id: str | None = None,
        workspace_id: str | None = None,
        limit: int = 100,
    ) -> list[WorkflowDLQRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM workflow_dlq {where} ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
            return [self._row_to_dlq(r) for r in rows]

    def claim_dlq_for_replay(self, dlq_id: str) -> WorkflowDLQRecord | None:
        """Atomically claim a pending DLQ item so concurrent replays cannot duplicate it."""
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE workflow_dlq
                SET status = 'replaying', updated_at = ?
                WHERE dlq_id = ? AND status = 'pending'
                """,
                (now, dlq_id),
            )
            self._conn.commit()
            if cur.rowcount != 1:
                return None
            row = self._conn.execute(
                "SELECT * FROM workflow_dlq WHERE dlq_id = ?",
                (dlq_id,),
            ).fetchone()
            return self._row_to_dlq(row) if row is not None else None

    def release_dlq_claim(self, dlq_id: str) -> None:
        """Revert an in-flight ``replaying`` DLQ claim back to ``pending`` after failure."""
        with self._lock:
            self._conn.execute(
                """
                UPDATE workflow_dlq
                SET status = 'pending', updated_at = ?
                WHERE dlq_id = ? AND status = 'replaying'
                """,
                (time.time(), dlq_id),
            )
            self._conn.commit()

    def claim_run_for_resume(
        self,
        execution_id: str,
        *,
        expected_signal: str | None = None,
    ) -> WorkflowRunRecord | None:
        """Atomically transition a suspended workflow run to ``running`` once."""
        now = time.time()
        with self._lock:
            if expected_signal is None:
                cur = self._conn.execute(
                    """
                    UPDATE workflow_runs
                    SET status = 'running', suspended_signal = NULL, updated_at = ?
                    WHERE execution_id = ? AND status = 'suspended'
                    """,
                    (now, execution_id),
                )
            else:
                cur = self._conn.execute(
                    """
                    UPDATE workflow_runs
                    SET status = 'running', suspended_signal = NULL, updated_at = ?
                    WHERE execution_id = ? AND status = 'suspended'
                      AND (suspended_signal IS NULL OR suspended_signal = ?)
                    """,
                    (now, execution_id, expected_signal),
                )
            self._conn.commit()
            if cur.rowcount != 1:
                return None
            row = self._conn.execute(
                "SELECT * FROM workflow_runs WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            return self._row_to_run(row) if row is not None else None

    def mark_dlq_replayed(self, dlq_id: str, replayed_execution_id: str) -> WorkflowDLQRecord:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                UPDATE workflow_dlq
                SET status = 'replayed',
                    replay_count = replay_count + 1,
                    replayed_execution_id = ?,
                    updated_at = ?
                WHERE dlq_id = ?
                """,
                (replayed_execution_id, now, dlq_id),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM workflow_dlq WHERE dlq_id = ?",
                (dlq_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown DLQ record: {dlq_id}")
            return self._row_to_dlq(row)

    @staticmethod
    def _row_to_timer(row: Any) -> dict[str, Any]:
        try:
            pl = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            pl = {}
        return {
            "timer_id": str(row["timer_id"]),
            "execution_id": str(row["execution_id"]),
            "signal_key": str(row["signal_key"]),
            "wake_at": float(row["wake_at"]),
            "status": str(row["status"]),
            "payload": pl if isinstance(pl, dict) else {},
            "created_at": float(row["created_at"]),
            "fired_at": float(row["fired_at"]) if row["fired_at"] is not None else None,
            "claimed_by": row["claimed_by"] if "claimed_by" in (row.keys() if hasattr(row, "keys") else ()) else None,
            "lease_expires_at": (
                float(row["lease_expires_at"])
                if ("lease_expires_at" in (row.keys() if hasattr(row, "keys") else ()) and row["lease_expires_at"] is not None)
                else None
            ),
        }

    def schedule_timer(
        self,
        execution_id: str,
        signal_key: str,
        wake_at: float,
        *,
        payload: dict[str, Any] | None = None,
        timer_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Persist or refresh a durable wake timer for a suspended workflow."""
        tid = str(
            timer_id
            or f"tmr_{hashlib.sha256(f'{execution_id}:{signal_key}'.encode('utf-8')).hexdigest()[:16]}"
        )
        created = time.time() if now is None else float(now)
        pl_json = json.dumps(dict(payload or {}), ensure_ascii=False, default=str)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO workflow_timers (
                    timer_id, execution_id, signal_key, wake_at, status, payload_json, created_at, fired_at
                ) VALUES (?, ?, ?, ?, 'pending', ?, ?, NULL)
                ON CONFLICT(timer_id) DO UPDATE SET
                    wake_at = excluded.wake_at,
                    payload_json = excluded.payload_json,
                    status = 'pending',
                    fired_at = NULL
                WHERE workflow_timers.status != 'fired'
                """,
                (tid, str(execution_id), str(signal_key), float(wake_at), pl_json, created),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM workflow_timers WHERE timer_id = ?",
                (tid,),
            ).fetchone()
            assert row is not None
        work.added(work.TIMERS)
        return self._row_to_timer(row)

    def next_due(self) -> float | None:
        """When the next timer wakes, or the lease of one being fired runs out."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(CASE status WHEN 'pending' THEN wake_at ELSE lease_expires_at END) AS due "
                "FROM workflow_timers WHERE status IN ('pending', 'firing')").fetchone()
        return float(row["due"]) if row is not None and row["due"] is not None else None

    def claim_due_timers(
        self,
        *,
        now: float | None = None,
        limit: int = 50,
        worker_id: str = "local",
        lease_ttl_s: float = 60.0,
    ) -> list[dict[str, Any]]:
        """Atomically lease due pending or expired-firing timers before signaling resume."""
        cutoff = time.time() if now is None else float(now)
        lease_until = cutoff + max(1.0, float(lease_ttl_s))
        cap = max(1, int(limit))
        claimed: list[dict[str, Any]] = []
        skip_locked = (
            " FOR UPDATE SKIP LOCKED"
            if getattr(self._relational, "dialect", "sqlite") == "postgres"
            else ""
        )

        def _claim_body() -> list[dict[str, Any]]:
            rows = self._conn.execute(
                f"""
                SELECT * FROM workflow_timers
                WHERE (status = 'pending' AND wake_at <= ?)
                   OR (status = 'firing' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?)
                ORDER BY wake_at ASC, created_at ASC
                LIMIT ?{skip_locked}
                """,
                (cutoff, cutoff, cap),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                tid = str(row["timer_id"])
                cur = self._conn.execute(
                    """
                    UPDATE workflow_timers
                    SET status = 'firing', claimed_by = ?, lease_expires_at = ?
                    WHERE timer_id = ?
                      AND (
                        (status = 'pending' AND wake_at <= ?)
                        OR (status = 'firing' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?)
                      )
                    """,
                    (str(worker_id or "local"), lease_until, tid, cutoff, cutoff),
                )
                if cur.rowcount == 1:
                    updated = self._conn.execute(
                        "SELECT * FROM workflow_timers WHERE timer_id = ?",
                        (tid,),
                    ).fetchone()
                    if updated is not None:
                        out.append(self._row_to_timer(updated))
            if self._relational is None:
                self._conn.commit()
            return out

        with self._lock:
            if self._relational is not None:
                with self._relational.transaction():
                    claimed = _claim_body()
            else:
                claimed = _claim_body()
        return claimed

    def complete_timer(self, timer_id: str, *, fired_at: float | None = None) -> bool:
        """Mark a leased timer as permanently fired after wakeup succeeds."""
        ts = time.time() if fired_at is None else float(fired_at)
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE workflow_timers
                SET status = 'fired', fired_at = COALESCE(fired_at, ?), lease_expires_at = NULL
                WHERE timer_id = ? AND status IN ('pending', 'firing')
                """,
                (ts, str(timer_id)),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def release_timer(
        self,
        timer_id: str,
        *,
        retry_at: float | None = None,
    ) -> bool:
        """Return a leased timer back to ``pending`` after a transient wakeup error."""
        with self._lock:
            if retry_at is not None:
                cur = self._conn.execute(
                    """
                    UPDATE workflow_timers
                    SET status = 'pending', claimed_by = NULL, lease_expires_at = NULL, wake_at = ?
                    WHERE timer_id = ? AND status = 'firing'
                    """,
                    (float(retry_at), str(timer_id)),
                )
            else:
                cur = self._conn.execute(
                    """
                    UPDATE workflow_timers
                    SET status = 'pending', claimed_by = NULL, lease_expires_at = NULL
                    WHERE timer_id = ? AND status = 'firing'
                    """,
                    (str(timer_id),),
                )
            self._conn.commit()
        work.added(work.TIMERS)
        return cur.rowcount == 1

    def list_timers(
        self,
        execution_id: str | None = None,
        *,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if execution_id is not None:
            clauses.append("execution_id = ?")
            params.append(str(execution_id))
        if status is not None:
            clauses.append("status = ?")
            params.append(str(status))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM workflow_timers {where} ORDER BY wake_at ASC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [self._row_to_timer(r) for r in rows]


class WorkflowEngine:
    """Durable workflow runner with retries, signal auto-resume, startup reconciliation, and DLQ."""

    def __init__(
        self,
        *,
        registry: WorkflowRegistry | None = None,
        state_store: WorkflowStateStore | None = None,
        execution_store: ExecutionStore | None = None,
        lock_adapter: Any = None,
        worker_id: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.registry = registry or WorkflowRegistry()
        self._state_store = state_store
        self._execution_store = execution_store
        self._lock_adapter = lock_adapter
        self._worker_id = worker_id or f"wf-worker-{uuid.uuid4().hex[:8]}"
        self._clock = clock
        self._resume_tasks: set[asyncio.Task[Any]] = set()
        self._lock = threading.Lock()
        self._active_lock = threading.Lock()
        self._active_tasks: dict[str, asyncio.Task[Any]] = {}
        self._cancel_flags: set[str] = set()

    def _stores(self) -> tuple[ExecutionStore, WorkflowStateStore]:
        if self._execution_store is None:
            from openprogram.runtime.execution import default_store

            self._execution_store = default_store()
        if self._state_store is None:
            state_path = self._execution_store.path.parent / "workflows.sqlite"
            if configured_relational_dialect() == "postgres":
                self._state_store = WorkflowStateStore(
                    relational=open_relational_store("workflow_state", state_path)
                )
            else:
                self._state_store = WorkflowStateStore(state_path)
        return self._execution_store, self._state_store

    def _ensure_execution_attempt(
        self,
        exec_store: ExecutionStore,
        *,
        execution_id: str,
        session_id: str,
        workflow_name: str,
    ) -> str:
        existing = exec_store.get_execution(execution_id)
        if existing is None:
            rev = exec_store.create_revision(manifest={"entrypoint": f"workflow:{workflow_name}"})
            existing = exec_store.create_execution(
                execution_id=execution_id,
                run_id=f"wfrun_{uuid.uuid4().hex[:12]}",
                session_id=session_id,
                revision_id=rev.revision_id,
                capabilities=CapabilitySet(pause=True),
            )
        if existing.current_attempt_id:
            return existing.current_attempt_id
        attempts = AttemptStore(exec_store)
        leased, reserved = attempts.lease(
            execution_id,
            expected_version=existing.status_version,
            owner_id=f"workflow:{workflow_name}",
            attempt_id=f"att_{uuid.uuid4().hex[:12]}",
        )
        attempts.activate(
            leased.attempt_id,
            generation=leased.generation,
            expected_execution_version=reserved.status_version,
        )
        return leased.attempt_id

    @staticmethod
    def _transition_execution_safe(
        exec_store: ExecutionStore,
        execution_id: str,
        target: ExecutionStatus,
    ) -> None:
        try:
            rec = exec_store.get_execution(execution_id)
            if rec is None:
                return
            exec_store.transition_execution(
                execution_id,
                expected_version=rec.status_version,
                target=target,
            )
        except Exception:
            _log.debug(
                "skipping canonical execution transition to %s for %s",
                target.value,
                execution_id,
                exc_info=True,
            )

    @staticmethod
    def _emit_workflow_event(event_type: str, rec: WorkflowRunRecord, *, dlq_id: str | None = None) -> None:
        try:
            from openprogram.state.event_sink import emit_ws_frame

            ws_key = str(rec.workspace_id or "default").strip() or "default"
            payload: dict[str, Any] = {
                "type": event_type,
                "execution_id": rec.execution_id,
                "session_id": rec.session_id,
                "workspace_id": ws_key,
                "workflow_name": rec.workflow_name,
                "status": rec.status,
                "retry_count": rec.retry_count,
            }
            if rec.suspended_signal is not None:
                payload["suspended_signal"] = rec.suspended_signal
            if dlq_id is not None:
                payload["dlq_id"] = dlq_id
            emit_ws_frame(payload)
            from openprogram.state.live_events import get_live_event_bus, workflow_channel

            get_live_event_bus().publish(
                workflow_channel(ws_key, rec.execution_id),
                event_type,
                payload,
                workspace_id=ws_key,
            )
        except Exception:
            _log.debug("failed emitting %s", event_type, exc_info=True)

    @classmethod
    async def _emit_workflow_event_async(
        cls,
        event_type: str,
        rec: WorkflowRunRecord,
        *,
        dlq_id: str | None = None,
    ) -> None:
        await asyncio.to_thread(cls._emit_workflow_event, event_type, rec, dlq_id=dlq_id)

    async def _notify_parent_if_terminal(self, rec: WorkflowRunRecord) -> None:
        if not rec.parent_execution_id or rec.status not in {"completed", "cancelled", "dead_lettered"}:
            return
        try:
            await self.notify_signal(
                rec.parent_execution_id,
                f"child:{rec.execution_id}",
                payload={"status": rec.status, "outputs": rec.outputs, "error": rec.last_error},
            )
        except Exception:
            _log.debug(
                "failed notifying parent %s on child %s completion",
                rec.parent_execution_id,
                rec.execution_id,
                exc_info=True,
            )

    async def _run_with_retries(
        self,
        run_rec: WorkflowRunRecord,
        definition: WorkflowDefinition,
        *,
        max_concurrency: int | None = None,
        enqueue_dlq_on_fail: bool = True,
        _depth: int = 0,
    ) -> WorkflowRunRecord:
        from openprogram.runtime.execution.workflows import MAX_CHILD_WORKFLOW_DEPTH

        exec_store, state_store = self._stores()
        effects = EffectStore(exec_store)
        conc = max(1, int(max_concurrency or definition.default_max_concurrency))
        cur = run_rec
        task_now = asyncio.current_task()
        if task_now is not None:
            with self._active_lock:
                self._active_tasks[cur.execution_id] = task_now

        async def _finish_cancelled(outputs: dict[str, Any] | None = None) -> WorkflowRunRecord:
            now = float(self._clock())
            changed, fresh = await asyncio.to_thread(
                state_store.mark_cancelled_if_active,
                cur.execution_id,
                reason=cur.last_error or "cancelled_by_user",
                updated_at=now,
                outputs=outputs,
            )
            cancelled = fresh or replace(
                cur,
                status="cancelled",
                outputs=dict(outputs or cur.outputs),
                suspended_signal=None,
                last_error=cur.last_error or "cancelled_by_user",
                updated_at=now,
            )
            if changed:
                await asyncio.to_thread(
                    self._transition_execution_safe, exec_store, cur.execution_id, ExecutionStatus.CANCELLED
                )
                await self._emit_workflow_event_async("workflow_cancelled", cancelled)
                await self._notify_parent_if_terminal(cancelled)
            return cancelled

        async def _run_child(
            child_wf_name: str,
            *,
            input_data: dict[str, Any] | None = None,
            parent_execution_id: str,
            child_execution_id: str,
            max_concurrency: int | None = None,
        ) -> WorkflowRunRecord:
            if _depth >= MAX_CHILD_WORKFLOW_DEPTH:
                raise ValueError(
                    f"child workflow depth limit exceeded (depth={_depth}, max={MAX_CHILD_WORKFLOW_DEPTH})"
                )
            existing_child = await asyncio.to_thread(state_store.get_run, child_execution_id)
            if existing_child is not None and existing_child.status in {
                "completed",
                "cancelled",
                "suspended",
                "dead_lettered",
            }:
                return existing_child
            return await self.start(
                child_wf_name,
                input_data=input_data,
                execution_id=child_execution_id,
                session_id=cur.session_id,
                workspace_id=cur.workspace_id,
                parent_execution_id=parent_execution_id,
                max_concurrency=max_concurrency,
                enqueue_dlq_on_fail=False,
                _depth=_depth + 1,
            )

        try:
            while True:
                if cur.execution_id in self._cancel_flags or await asyncio.to_thread(
                    state_store.is_cancelled, cur.execution_id
                ):
                    return await _finish_cancelled()

                rt = DurableWorkflowRuntime(
                    effects,
                    execution_id=cur.execution_id,
                    attempt_id=cur.attempt_id,
                    step_namespace=cur.step_namespace,
                    timer_scheduler=lambda sig, wake_at, pl, _eid=cur.execution_id: state_store.schedule_timer(
                        _eid, sig, wake_at, payload=pl, now=float(self._clock())
                    ),
                    clock=self._clock,
                    workflow_name=definition.name,
                    workspace_id=cur.workspace_id,
                    child_runner=_run_child,
                    cancel_check=lambda _eid=cur.execution_id: (
                        _eid in self._cancel_flags or state_store.is_cancelled(_eid)
                    ),
                    depth=_depth,
                )
                try:
                    with _enter_trace_stack(cur.traceparent):
                        params = list(inspect.signature(definition.steps_factory).parameters.values())
                        if len(params) >= 2:
                            raw_steps = list(definition.steps_factory(dict(cur.input_data), rt))
                        else:
                            raw_steps = list(definition.steps_factory(dict(cur.input_data)))
                        step_pairs = [
                            item if isinstance(item, tuple) and len(item) == 2 else (item, dict(cur.input_data))
                            for item in raw_steps
                        ]
                        if definition.mode == "dag":
                            result = await rt.run_dag(
                                raw_steps,
                                initial_input=dict(cur.input_data),
                                max_concurrency=conc,
                            )
                        elif definition.mode == "parallel":
                            result = await rt.run_parallel(step_pairs, max_concurrency=conc)
                        else:
                            result = await rt.run_sequence(step_pairs)
                except asyncio.CancelledError:
                    if cur.execution_id not in self._cancel_flags and not await asyncio.to_thread(
                        state_store.is_cancelled, cur.execution_id
                    ):
                        raise
                    return await _finish_cancelled()
                except Exception as exc:
                    now = time.time()
                    err_text = f"steps_factory/runtime error: {type(exc).__name__}: {exc}"
                    failed = replace(
                        cur,
                        status="dead_lettered",
                        suspended_signal=None,
                        last_error=err_text,
                        updated_at=now,
                    )
                    await asyncio.to_thread(state_store.upsert_run, failed)
                    fresh = await asyncio.to_thread(state_store.get_run, cur.execution_id)
                    if fresh is not None and fresh.status == "cancelled":
                        return fresh
                    dlq_rec = await asyncio.to_thread(
                        state_store.enqueue_dlq,
                        execution_id=failed.execution_id,
                        workflow_name=failed.workflow_name,
                        attempt_id=failed.attempt_id,
                        session_id=failed.session_id,
                        workspace_id=failed.workspace_id,
                        input_data=failed.input_data,
                        error=err_text,
                        traceparent=failed.traceparent,
                    )
                    await asyncio.to_thread(
                        self._transition_execution_safe, exec_store, cur.execution_id, ExecutionStatus.FAILED
                    )
                    await self._emit_workflow_event_async("workflow_dead_lettered", failed, dlq_id=dlq_rec.dlq_id)
                    await self._notify_parent_if_terminal(failed)
                    return failed
                now = time.time()
                if (
                    result.status == "cancelled"
                    or cur.execution_id in self._cancel_flags
                    or await asyncio.to_thread(state_store.is_cancelled, cur.execution_id)
                ):
                    return await _finish_cancelled(dict(result.outputs))

                if result.status == "completed":
                    updated = replace(
                        cur,
                        status="completed",
                        outputs=dict(result.outputs),
                        suspended_signal=None,
                        last_error=None,
                        updated_at=now,
                    )
                    await asyncio.to_thread(state_store.upsert_run, updated)
                    fresh = await asyncio.to_thread(state_store.get_run, cur.execution_id)
                    if fresh is not None and fresh.status == "cancelled":
                        return fresh
                    await asyncio.to_thread(
                        self._transition_execution_safe, exec_store, cur.execution_id, ExecutionStatus.COMPLETED
                    )
                    await self._emit_workflow_event_async("workflow_completed", updated)
                    await self._notify_parent_if_terminal(updated)
                    return updated

                if result.status == "suspended":
                    updated = replace(
                        cur,
                        status="suspended",
                        outputs=dict(result.outputs),
                        suspended_signal=result.suspended_signal,
                        last_error=None,
                        updated_at=now,
                    )
                    await asyncio.to_thread(state_store.upsert_run, updated)
                    fresh = await asyncio.to_thread(state_store.get_run, cur.execution_id)
                    if fresh is not None and fresh.status == "cancelled":
                        return fresh
                    await self._emit_workflow_event_async("workflow_suspended", updated)
                    return updated

                new_namespace = result.status == "compensated"
                err_text = result.error or f"workflow ended with status {result.status}"
                if cur.retry_count < cur.max_retries and await asyncio.to_thread(
                    rt.permits_retry, new_namespace=new_namespace,
                ):
                    cur = replace(
                        cur,
                        status="running",
                        outputs=dict(result.outputs),
                        suspended_signal=None,
                        retry_count=cur.retry_count + 1,
                        compensation_epoch=cur.compensation_epoch + int(new_namespace),
                        last_error=err_text,
                        updated_at=now,
                    )
                    await asyncio.to_thread(state_store.upsert_run, cur)
                    await asyncio.sleep(0)
                    continue

                dead = replace(
                    cur,
                    status="dead_lettered",
                    outputs=dict(result.outputs),
                    suspended_signal=None,
                    last_error=err_text,
                    updated_at=now,
                )
                await asyncio.to_thread(state_store.upsert_run, dead)
                fresh = await asyncio.to_thread(state_store.get_run, cur.execution_id)
                if fresh is not None and fresh.status == "cancelled":
                    return fresh
                dlq_id: str | None = None
                if enqueue_dlq_on_fail:
                    dlq_rec = await asyncio.to_thread(
                        state_store.enqueue_dlq,
                        execution_id=dead.execution_id,
                        workflow_name=dead.workflow_name,
                        attempt_id=dead.attempt_id,
                        session_id=dead.session_id,
                        workspace_id=dead.workspace_id,
                        input_data=dead.input_data,
                        error=err_text,
                        traceparent=dead.traceparent,
                    )
                    dlq_id = dlq_rec.dlq_id
                await asyncio.to_thread(
                    self._transition_execution_safe, exec_store, cur.execution_id, ExecutionStatus.FAILED
                )
                await self._emit_workflow_event_async("workflow_dead_lettered", dead, dlq_id=dlq_id)
                await self._notify_parent_if_terminal(dead)
                return dead
        finally:
            with self._active_lock:
                self._active_tasks.pop(cur.execution_id, None)
                self._cancel_flags.discard(cur.execution_id)

    async def _acquire_lease(self, execution_id: str) -> str | None:
        if self._lock_adapter is None:
            return None
        owner_token = f"{self._worker_id}:{uuid.uuid4().hex[:8]}"
        ok = await asyncio.to_thread(
            self._lock_adapter.acquire,
            f"workflow:{execution_id}",
            owner=owner_token,
            ttl_s=60.0,
        )
        if not ok:
            raise ExecutionConflict(
                "workflow_leased",
                f"workflow {execution_id} is already leased by another worker",
            )
        return owner_token

    async def _lease_heartbeat(self, execution_id: str, owner_token: str) -> None:
        if self._lock_adapter is None:
            return
        while True:
            await asyncio.sleep(20.0)
            try:
                await asyncio.to_thread(
                    self._lock_adapter.renew,
                    f"workflow:{execution_id}",
                    owner=owner_token,
                    ttl_s=60.0,
                )
            except Exception:
                _log.debug("workflow lease renew failed for %s", execution_id, exc_info=True)

    async def _release_lease(self, execution_id: str, owner_token: str | None) -> None:
        if self._lock_adapter is None or not owner_token:
            return
        try:
            await asyncio.to_thread(
                self._lock_adapter.release,
                f"workflow:{execution_id}",
                owner=owner_token,
            )
        except Exception:
            _log.debug("workflow lease release failed for %s", execution_id, exc_info=True)

    async def start(
        self,
        workflow_name: str,
        input_data: dict[str, Any] | None = None,
        *,
        execution_id: str | None = None,
        session_id: str = "workflow",
        workspace_id: str = "default",
        parent_execution_id: str | None = None,
        max_concurrency: int | None = None,
        enqueue_dlq_on_fail: bool = True,
        _depth: int = 0,
    ) -> WorkflowRunRecord:
        from openprogram.runtime.execution.workflows import MAX_CHILD_WORKFLOW_DEPTH

        if _depth > MAX_CHILD_WORKFLOW_DEPTH:
            raise ValueError(
                f"child workflow depth limit exceeded (depth={_depth}, max={MAX_CHILD_WORKFLOW_DEPTH})"
            )
        definition = self.registry.get(workflow_name)
        if definition is None:
            raise KeyError(f"unknown workflow: {workflow_name}")
        exec_store, state_store = self._stores()
        eid = execution_id or f"wf_{uuid.uuid4().hex[:16]}"
        owner_token = await self._acquire_lease(eid)
        hb_task = (
            asyncio.create_task(self._lease_heartbeat(eid, owner_token))
            if owner_token is not None
            else None
        )
        try:
            attempt_id = await asyncio.to_thread(
                self._ensure_execution_attempt,
                exec_store,
                execution_id=eid,
                session_id=session_id,
                workflow_name=workflow_name,
            )
            now = time.time()
            ws_clean = str(workspace_id or "default").strip() or "default"
            try:
                from openprogram.runtime.security.taint import inherit_session_taint
                from openprogram.state.facts.execution import current_session_id
                from openprogram.state.safeguards.taint_ledger import get_taint_ledger

                caller_sid = current_session_id()
                if caller_sid and caller_sid != session_id:
                    def _maybe_inherit_taint() -> None:
                        should_inherit = True
                        try:
                            should_inherit = bool(
                                get_taint_ledger().get_policy(workspace_id=ws_clean).inherit_to_workflows
                            )
                        except Exception:
                            should_inherit = True
                        if should_inherit:
                            inherit_session_taint(caller_sid, session_id, workspace_id=ws_clean)

                    await asyncio.to_thread(_maybe_inherit_taint)
            except Exception:
                _log.debug("skipped workflow taint inheritance", exc_info=True)
            initial = WorkflowRunRecord(
                execution_id=eid,
                attempt_id=attempt_id,
                workflow_name=workflow_name,
                session_id=session_id,
                status="running",
                input_data=dict(input_data or {}),
                outputs={},
                suspended_signal=None,
                retry_count=0,
                max_retries=definition.max_retries,
                last_error=None,
                created_at=now,
                updated_at=now,
                workspace_id=ws_clean,
                parent_execution_id=parent_execution_id,
                traceparent=current_traceparent(),
            )
            await asyncio.to_thread(state_store.upsert_run, initial)
            await self._emit_workflow_event_async("workflow_started", initial)
            return await self._run_with_retries(
                initial,
                definition,
                max_concurrency=max_concurrency,
                enqueue_dlq_on_fail=enqueue_dlq_on_fail,
                _depth=_depth,
            )
        finally:
            if hb_task is not None:
                hb_task.cancel()
                try:
                    await hb_task
                except asyncio.CancelledError:
                    pass
            await self._release_lease(eid, owner_token)

    async def resume_from_signal(
        self,
        execution_id: str,
        signal_key: str,
        *,
        payload: Any = None,
        _preclaimed: WorkflowRunRecord | None = None,
        _owner_token: str | None = None,
    ) -> WorkflowRunRecord:
        exec_store, state_store = self._stores()
        owner_token = _owner_token if _owner_token is not None else await self._acquire_lease(execution_id)
        hb_task = (
            asyncio.create_task(self._lease_heartbeat(execution_id, owner_token))
            if owner_token is not None
            else None
        )
        try:
            rec = _preclaimed
            if rec is None:
                claimed = await asyncio.to_thread(
                    state_store.claim_run_for_resume,
                    execution_id,
                    expected_signal=signal_key,
                )
                if claimed is None:
                    existing = await asyncio.to_thread(state_store.get_run, execution_id)
                    if existing is None:
                        raise KeyError(f"unknown workflow execution: {execution_id}")
                    raise ValueError(
                        f"workflow {execution_id} cannot resume from status {existing.status!r} with signal {signal_key!r}"
                    )
                rec = claimed
            definition = self.registry.get(rec.workflow_name)
            if definition is None:
                restored = replace(
                    rec,
                    status="suspended",
                    suspended_signal=signal_key,
                    updated_at=time.time(),
                )
                await asyncio.to_thread(state_store.upsert_run, restored)
                raise KeyError(f"unknown workflow: {rec.workflow_name}")
            if payload is not None:
                rt = DurableWorkflowRuntime(
                    EffectStore(exec_store),
                    execution_id=rec.execution_id,
                    attempt_id=rec.attempt_id,
                    step_namespace=rec.step_namespace,
                )
                await asyncio.to_thread(rt.deliver_signal, signal_key, payload=payload)
            return await self._run_with_retries(rec, definition)
        finally:
            if hb_task is not None:
                hb_task.cancel()
                try:
                    await hb_task
                except asyncio.CancelledError:
                    pass
            await self._release_lease(execution_id, owner_token)

    def notify_signal(
        self,
        execution_id: str,
        signal_key: str,
        *,
        payload: Any = None,
        queue_adapter: Any = None,
    ) -> str | None:
        """Schedule auto-resume if a suspended workflow is waiting on ``signal_key``."""
        _, state_store = self._stores()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            rec = state_store.get_run(execution_id)
            if rec is None or rec.status != "suspended":
                return None
            if rec.suspended_signal is not None and rec.suspended_signal != signal_key:
                return None
            try:
                adapter = self._queue_adapter(queue_adapter)
                job_payload = json.dumps(
                    {
                        "kind": "resume",
                        "execution_id": execution_id,
                        "signal_key": signal_key,
                        "payload": payload,
                        "traceparent": current_traceparent(),
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                    default=str,
                ).encode("utf-8")
                adapter.enqueue(
                    "workflows",
                    job_payload,
                    dedupe_key=f"resume:{execution_id}:{signal_key}",
                )
                return "queued"
            except Exception:
                _log.debug("failed enqueuing offline signal resume for %s", execution_id, exc_info=True)
                return "deferred"

        async def _claim_and_resume() -> None:
            owner_token = await self._acquire_lease(execution_id)
            claimed = None
            try:
                claimed = await asyncio.to_thread(
                    state_store.claim_run_for_resume,
                    execution_id,
                    expected_signal=signal_key,
                )
            except Exception:
                await self._release_lease(execution_id, owner_token)
                raise
            if claimed is None:
                await self._release_lease(execution_id, owner_token)
                return
            await self.resume_from_signal(
                execution_id,
                signal_key,
                payload=payload,
                _preclaimed=claimed,
                _owner_token=owner_token,
            )

        task = loop.create_task(
            _claim_and_resume(),
            name=f"workflow-resume-{execution_id}",
        )
        with self._lock:
            self._resume_tasks.add(task)

        def _done(done_task: asyncio.Task[Any]) -> None:
            with self._lock:
                self._resume_tasks.discard(done_task)
            try:
                done_task.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                _log.exception("workflow signal auto-resume failed for %s", execution_id)

        task.add_done_callback(_done)
        return "scheduled"

    async def drain_resumes(self) -> None:
        """Await any background signal-triggered workflow resume tasks."""
        while True:
            with self._lock:
                pending = list(self._resume_tasks)
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)

    def reconcile_startup(self, *, worker_id: str | None = None) -> int:
        """Dead-letter interrupted in-flight workflows lacking an active distributed lease."""
        exec_store, state_store = self._stores()
        interrupted = state_store.list_runs(status="running", limit=500)
        reconciled = 0
        probe_owner = f"reconcile:{worker_id or self._worker_id}"
        for rec in interrupted:
            if self._lock_adapter is not None:
                lock_key = f"workflow:{rec.execution_id}"
                is_locked_fn = getattr(self._lock_adapter, "is_locked", None)
                if callable(is_locked_fn):
                    try:
                        if is_locked_fn(lock_key):
                            continue
                    except Exception:
                        _log.debug("lease probe failed for %s", rec.execution_id, exc_info=True)
                else:
                    try:
                        if not self._lock_adapter.acquire(lock_key, owner=probe_owner, ttl_s=5.0):
                            continue
                        self._lock_adapter.release(lock_key, owner=probe_owner)
                    except Exception:
                        _log.debug("lease acquire probe failed for %s", rec.execution_id, exc_info=True)
            err = "interrupted_by_worker_restart"
            now = time.time()
            dead = replace(
                rec,
                status="dead_lettered",
                suspended_signal=None,
                last_error=err,
                updated_at=now,
            )
            state_store.upsert_run(dead)
            state_store.enqueue_dlq(
                execution_id=dead.execution_id,
                workflow_name=dead.workflow_name,
                attempt_id=dead.attempt_id,
                session_id=dead.session_id,
                workspace_id=dead.workspace_id,
                input_data=dead.input_data,
                error=err,
            )
            self._transition_execution_safe(exec_store, dead.execution_id, ExecutionStatus.INTERRUPTED)
            reconciled += 1
        return reconciled

    def list_runs(
        self,
        *,
        status: str | None = None,
        workflow_name: str | None = None,
        session_id: str | None = None,
        workspace_id: str | None = None,
        limit: int = 100,
    ) -> list[WorkflowRunRecord]:
        _, state_store = self._stores()
        return state_store.list_runs(
            status=status,
            workflow_name=workflow_name,
            session_id=session_id,
            workspace_id=workspace_id,
            limit=limit,
        )

    def get_run(self, execution_id: str) -> WorkflowRunRecord | None:
        _, state_store = self._stores()
        return state_store.get_run(execution_id)

    def list_dlq(
        self,
        *,
        status: str | None = None,
        session_id: str | None = None,
        workspace_id: str | None = None,
        limit: int = 100,
    ) -> list[WorkflowDLQRecord]:
        _, state_store = self._stores()
        return state_store.list_dlq(
            status=status, session_id=session_id, workspace_id=workspace_id, limit=limit
        )

    async def replay_dlq(
        self,
        dlq_id: str,
        *,
        override_input: dict[str, Any] | None = None,
    ) -> WorkflowRunRecord:
        _, state_store = self._stores()
        claimed = await asyncio.to_thread(state_store.claim_dlq_for_replay, dlq_id)
        if claimed is None:
            existing = await asyncio.to_thread(state_store.get_dlq, dlq_id)
            if existing is None:
                raise KeyError(f"unknown DLQ item: {dlq_id}")
            raise ValueError(f"DLQ item {dlq_id} already {existing.status!r}")
        merged = dict(claimed.input_data)
        if override_input:
            merged.update(override_input)
        try:
            tp_fallback = claimed.traceparent if current_traceparent() is None else None
            with _enter_trace_stack(tp_fallback):
                new_run = await self.start(
                    claimed.workflow_name,
                    merged,
                    session_id=claimed.session_id,
                    workspace_id=claimed.workspace_id,
                )
        except Exception:
            await asyncio.to_thread(state_store.release_dlq_claim, dlq_id)
            raise
        await asyncio.to_thread(state_store.mark_dlq_replayed, dlq_id, new_run.execution_id)
        return new_run

    def _inspect_definition_steps(
        self,
        definition: WorkflowDefinition,
        input_data: dict[str, Any],
        *,
        source_execution_id: str | None = None,
    ) -> list[StepDefinition]:
        params = list(inspect.signature(definition.steps_factory).parameters.values())
        if len(params) >= 2:
            exec_store, state_store = self._stores()
            source = state_store.get_run(source_execution_id) if source_execution_id else None
            dummy_rt = DurableWorkflowRuntime(
                EffectStore(exec_store),
                execution_id=source_execution_id or "__inspect__",
                attempt_id="__inspect__",
                step_namespace=source.step_namespace if source else "",
                clock=self._clock,
                inspect_mode=True,
            )
            raw_steps = list(definition.steps_factory(dict(input_data), dummy_rt))
        else:
            raw_steps = list(definition.steps_factory(dict(input_data)))
        out: list[StepDefinition] = []
        for item in raw_steps:
            step = item[0] if isinstance(item, tuple) and len(item) == 2 else item
            if isinstance(step, StepDefinition):
                out.append(step)
        return out

    async def fork_from_step(
        self,
        source_execution_id: str,
        *,
        from_step: str,
        override_input: dict[str, Any] | None = None,
        new_execution_id: str | None = None,
        workspace_id: str | None = None,
        max_concurrency: int | None = None,
    ) -> WorkflowRunRecord:
        """Clone committed checkpoint steps prior to ``from_step`` into a new run and resume from there."""
        exec_store, state_store = self._stores()
        source_rec = await asyncio.to_thread(state_store.get_run, source_execution_id)
        if source_rec is None:
            raise KeyError(f"unknown workflow execution: {source_execution_id}")
        definition = self.registry.get(source_rec.workflow_name)
        if definition is None:
            raise KeyError(f"unknown workflow: {source_rec.workflow_name}")

        target_step = str(from_step or "").strip()
        if not target_step:
            raise ValueError("from_step must be a non-empty step name")

        merged_input = dict(source_rec.input_data)
        if override_input:
            merged_input.update(override_input)
        step_defs = await asyncio.to_thread(
            self._inspect_definition_steps,
            definition,
            merged_input,
            source_execution_id=source_execution_id,
        )
        step_names = [s.name for s in step_defs]
        if target_step not in step_names:
            raise ValueError(f"step {target_step!r} not found in workflow {definition.name!r}")
        cut_idx = step_names.index(target_step)
        if definition.mode == "parallel" and cut_idx > 0:
            raise ValueError("cannot fork a parallel workflow from a mid-step index")
        required_ancestors: set[str]
        if definition.mode == "dag":
            deps_map = {s.name: tuple(s.depends_on) for s in step_defs}
            dependents_map: dict[str, list[str]] = {n: [] for n in step_names}
            for s in step_defs:
                for dep in s.depends_on:
                    dependents_map.setdefault(dep, []).append(s.name)
            ancestors: set[str] = set()
            stack = list(deps_map.get(target_step, ()))
            while stack:
                dep = stack.pop()
                if dep in ancestors:
                    continue
                ancestors.add(dep)
                stack.extend(deps_map.get(dep, ()))
            descendants: set[str] = set()
            dstack = [target_step]
            while dstack:
                cur_n = dstack.pop()
                if cur_n in descendants:
                    continue
                descendants.add(cur_n)
                dstack.extend(dependents_map.get(cur_n, ()))
            required_ancestors = ancestors
            prior_ordered = [n for n in step_names if n not in descendants]
        else:
            prior_ordered = step_names[:cut_idx]
            required_ancestors = set(prior_ordered)
        prior_names = set(prior_ordered)

        if new_execution_id is not None:
            cand_eid = str(new_execution_id).strip()
            if not cand_eid or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", cand_eid):
                raise ValueError("execution_id must match ^[A-Za-z0-9._:-]{1,128}$")
            if cand_eid == source_execution_id:
                raise FileExistsError("new execution_id cannot match source execution_id")
            new_eid = cand_eid
        else:
            new_eid = f"wffork_{uuid.uuid4().hex[:14]}"

        def _check_new_eid_absent() -> bool:
            return (
                state_store.get_run(new_eid) is None
                and exec_store.get_execution(new_eid) is None
            )

        if not await asyncio.to_thread(_check_new_eid_absent):
            raise FileExistsError(f"workflow execution {new_eid!r} already exists")

        eff_ws = str(workspace_id or source_rec.workspace_id or "default").strip() or "default"
        owner_token = await self._acquire_lease(new_eid)
        hb_task = (
            asyncio.create_task(self._lease_heartbeat(new_eid, owner_token))
            if owner_token is not None
            else None
        )
        try:
            def _verify_and_read_prior() -> tuple[dict[str, Any], list[Any]]:
                effects = EffectStore(exec_store)
                committed = effects.list_committed_for_execution(source_execution_id)
                latest_by_step: dict[str, Any] = {}
                patch_effects: list[Any] = []
                for rec in committed:
                    if rec.action_id.startswith("patch:"):
                        patch_effects.append(rec)
                        continue
                    step_name = str(
                        rec.metadata.get("step")
                        or rec.receipt.get("step")
                        or (rec.action_id[5:] if rec.action_id.startswith("step:") else "")
                    ).strip()
                    if step_name in prior_names:
                        latest_by_step[step_name] = rec
                for step_name in prior_ordered:
                    if step_name in required_ancestors and step_name not in latest_by_step:
                        raise ValueError(
                            f"cannot fork from {target_step!r}: prior step {step_name!r} has not committed"
                        )
                return latest_by_step, patch_effects

            latest_by_step, patch_effects = await asyncio.to_thread(_verify_and_read_prior)
            if not await asyncio.to_thread(_check_new_eid_absent):
                raise FileExistsError(f"workflow execution {new_eid!r} already exists")
            attempt_id = await asyncio.to_thread(
                self._ensure_execution_attempt,
                exec_store,
                execution_id=new_eid,
                session_id=source_rec.session_id,
                workflow_name=definition.name,
            )

            def _seed_checkpoints() -> dict[str, Any]:
                effects = EffectStore(exec_store)
                cloned_outputs: dict[str, Any] = {}
                for src_eff in patch_effects:
                    cid = str(src_eff.metadata.get("change_id") or src_eff.action_id[6:] or "").strip()
                    key = f"patch:{cid}" if cid else src_eff.action_id
                    idem_key = f"wf:{new_eid}:{key}"
                    eff_id = f"wf_{hashlib.sha256(idem_key.encode('utf-8')).hexdigest()[:16]}_{uuid.uuid4().hex[:8]}"
                    effects.register(
                        effect_id=eff_id,
                        execution_id=new_eid,
                        attempt_id=attempt_id,
                        action_id=src_eff.action_id,
                        classification=src_eff.classification,
                        idempotency_key=idem_key,
                        metadata={**dict(src_eff.metadata), "forked_from": source_execution_id},
                    )
                    effects.mark_dispatched(eff_id, expected_status=EffectStatus.PLANNED)
                    effects.resolve(
                        eff_id,
                        expected_status=EffectStatus.DISPATCHED,
                        outcome=EffectStatus.COMMITTED,
                        receipt=dict(src_eff.receipt),
                    )
                for step_name in prior_ordered:
                    src_eff = latest_by_step.get(step_name)
                    if src_eff is None:
                        continue
                    key = str(src_eff.metadata.get("key") or step_name)
                    idem_key = f"wf:{new_eid}:{key}"
                    eff_id = f"wf_{hashlib.sha256(idem_key.encode('utf-8')).hexdigest()[:16]}_{uuid.uuid4().hex[:8]}"
                    effects.register(
                        effect_id=eff_id,
                        execution_id=new_eid,
                        attempt_id=attempt_id,
                        action_id=src_eff.action_id,
                        classification=src_eff.classification,
                        idempotency_key=idem_key,
                        metadata={**dict(src_eff.metadata), "forked_from": source_execution_id},
                    )
                    effects.mark_dispatched(eff_id, expected_status=EffectStatus.PLANNED)
                    effects.resolve(
                        eff_id,
                        expected_status=EffectStatus.DISPATCHED,
                        outcome=EffectStatus.COMMITTED,
                        receipt=dict(src_eff.receipt),
                    )
                    if "output" in src_eff.receipt:
                        cloned_outputs[step_name] = src_eff.receipt["output"]
                return cloned_outputs

            cloned_outputs = await asyncio.to_thread(_seed_checkpoints)
            now = float(self._clock())
            fork_rec = WorkflowRunRecord(
                execution_id=new_eid,
                attempt_id=attempt_id,
                workflow_name=definition.name,
                session_id=source_rec.session_id,
                status="running",
                input_data=merged_input,
                outputs=cloned_outputs,
                suspended_signal=None,
                retry_count=0,
                max_retries=definition.max_retries,
                last_error=None,
                created_at=now,
                updated_at=now,
                workspace_id=eff_ws,
                traceparent=current_traceparent() or source_rec.traceparent,
            )
            created = await asyncio.to_thread(state_store.create_run_if_absent, fork_rec)
            if not created:
                raise FileExistsError(f"workflow execution {new_eid!r} already exists")
            await self._emit_workflow_event_async("workflow_forked", fork_rec)
            return await self._run_with_retries(
                fork_rec,
                definition,
                max_concurrency=max_concurrency,
                enqueue_dlq_on_fail=True,
            )
        finally:
            if hb_task is not None:
                hb_task.cancel()
                try:
                    await hb_task
                except asyncio.CancelledError:
                    pass
            await self._release_lease(new_eid, owner_token)

    def export_diagram(
        self,
        workflow_name: str,
        *,
        input_data: dict[str, Any] | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Export a deterministic DAG + Mermaid ``flowchart TD`` representation of ``workflow_name``."""
        definition = self.registry.get(workflow_name)
        if definition is None:
            raise KeyError(f"unknown workflow: {workflow_name}")

        try:
            step_defs = self._inspect_definition_steps(
                definition,
                dict(input_data or {}),
                source_execution_id=run_id,
            )
        except Exception as exc:
            raise ValueError(f"failed to inspect workflow {workflow_name!r}: {exc}") from exc
        step_statuses: dict[str, str] = {}
        if run_id:
            exec_store, _ = self._stores()
            effects = EffectStore(exec_store)
            for rec in effects.list_committed_for_execution(run_id):
                sname = str(rec.metadata.get("step") or rec.receipt.get("step") or "").strip()
                if sname:
                    step_statuses[sname] = "skipped" if rec.receipt.get("skipped") else "committed"

        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, str]] = []
        mermaid_lines = ["flowchart TD"]
        node_ids = [f"n{idx}" for idx in range(len(step_defs))]
        name_to_id = {step.name: node_ids[idx] for idx, step in enumerate(step_defs)}
        is_dag_mode = definition.mode == "dag" or any(bool(s.depends_on) for s in step_defs)

        for idx, step in enumerate(step_defs):
            nid = node_ids[idx]
            st = step_statuses.get(step.name, "defined")
            safe_label = re.sub(r'[\r\n\[\]";<>{}`]+', " ", step.name).strip() or f"step_{idx}"
            nodes.append({
                "id": nid,
                "name": step.name,
                "mode": definition.mode,
                "status": st,
                "classification": step.classification.value,
                "depends_on": list(step.depends_on),
                "conditional": step.when is not None,
            })
            mermaid_lines.append(f'    {nid}["{safe_label} ({st})"]')

        if is_dag_mode and node_ids:
            mermaid_lines.insert(1, '    start(["start"])')
            mermaid_lines.append('    done(["done"])')
            dependents_count: dict[str, int] = {s.name: 0 for s in step_defs}
            for step in step_defs:
                dst_id = name_to_id[step.name]
                if not step.depends_on:
                    edges.append({"from": "start", "to": dst_id})
                    if step.when is not None:
                        mermaid_lines.append(f"    start -->|when| {dst_id}")
                    else:
                        mermaid_lines.append(f"    start --> {dst_id}")
                for dep in step.depends_on:
                    src_id = name_to_id.get(dep)
                    if src_id is None:
                        continue
                    dependents_count[dep] = dependents_count.get(dep, 0) + 1
                    edges.append({"from": src_id, "to": dst_id})
                    if step.when is not None:
                        mermaid_lines.append(f"    {src_id} -->|when| {dst_id}")
                    else:
                        mermaid_lines.append(f"    {src_id} --> {dst_id}")
            for step in step_defs:
                if dependents_count.get(step.name, 0) == 0:
                    src_id = name_to_id[step.name]
                    edges.append({"from": src_id, "to": "done"})
                    mermaid_lines.append(f"    {src_id} --> done")
        elif definition.mode == "parallel" and len(node_ids) > 1:
            mermaid_lines.insert(1, '    start(["start"])')
            mermaid_lines.append('    done(["done"])')
            for nid in node_ids:
                edges.append({"from": "start", "to": nid})
                edges.append({"from": nid, "to": "done"})
                mermaid_lines.append(f"    start --> {nid}")
                mermaid_lines.append(f"    {nid} --> done")
        else:
            for idx in range(len(node_ids) - 1):
                src_n, dst_n = node_ids[idx], node_ids[idx + 1]
                edges.append({"from": src_n, "to": dst_n})
                mermaid_lines.append(f"    {src_n} --> {dst_n}")

        return {
            "workflow_name": definition.name,
            "mode": definition.mode,
            "run_id": run_id,
            "nodes": nodes,
            "edges": edges,
            "mermaid": "\n".join(mermaid_lines),
        }

    async def cancel_run(
        self,
        execution_id: str,
        *,
        reason: str = "cancelled_by_user",
        _visited: set[str] | None = None,
    ) -> WorkflowRunRecord:
        """Cooperatively and durably cancel ``execution_id``, its timers, and any child runs."""
        exec_store, state_store = self._stores()
        seen = _visited if _visited is not None else set()
        if execution_id in seen:
            existing = await asyncio.to_thread(state_store.get_run, execution_id)
            if existing is None:
                raise KeyError(f"unknown workflow execution: {execution_id}")
            return existing
        seen.add(execution_id)

        rec = await asyncio.to_thread(state_store.get_run, execution_id)
        if rec is None:
            raise KeyError(f"unknown workflow execution: {execution_id}")

        with self._active_lock:
            self._cancel_flags.add(execution_id)
            active_task = self._active_tasks.get(execution_id)
        if active_task is not None and not active_task.done() and active_task is not asyncio.current_task():
            active_task.cancel()

        await asyncio.to_thread(state_store.cancel_timers_for_execution, execution_id)
        now = float(self._clock())
        changed, updated_rec = await asyncio.to_thread(
            state_store.mark_cancelled_if_active,
            execution_id,
            reason=str(reason or "cancelled_by_user"),
            updated_at=now,
        )
        if updated_rec is not None:
            rec = updated_rec
        if changed:
            await asyncio.to_thread(
                self._transition_execution_safe, exec_store, execution_id, ExecutionStatus.CANCELLED
            )
            await self._emit_workflow_event_async("workflow_cancelled", rec)
            await self._notify_parent_if_terminal(rec)

        children = await asyncio.to_thread(state_store.list_child_runs, execution_id)
        for child in children:
            if child.status not in {"completed", "dead_lettered", "cancelled"}:
                await self.cancel_run(
                    child.execution_id,
                    reason=f"parent_cancelled:{execution_id}",
                    _visited=seen,
                )
        return rec

    def query_run(
        self,
        execution_id: str,
        query_name: str,
        args: dict[str, Any] | None = None,
    ) -> Any:
        """Execute a read-only built-in or registered workflow query handler."""
        _, state_store = self._stores()
        rec = state_store.get_run(execution_id)
        if rec is None:
            raise KeyError(f"unknown workflow execution: {execution_id}")
        qname = str(query_name or "").strip()
        if qname == "status":
            return {
                "execution_id": rec.execution_id,
                "workflow_name": rec.workflow_name,
                "status": rec.status,
                "suspended_signal": rec.suspended_signal,
                "retry_count": rec.retry_count,
                "parent_execution_id": rec.parent_execution_id,
            }
        if qname == "outputs":
            return dict(rec.outputs)
        if qname == "children":
            kids = state_store.list_child_runs(execution_id)
            return [
                {
                    "execution_id": k.execution_id,
                    "workflow_name": k.workflow_name,
                    "status": k.status,
                }
                for k in kids
            ]
        definition = self.registry.get(rec.workflow_name)
        handler = definition.query_handlers.get(qname) if definition is not None else None
        if handler is None:
            raise KeyError(f"unknown query {qname!r} for workflow {rec.workflow_name!r}")
        return handler(rec, dict(args or {}))

    async def process_due_timers(
        self,
        *,
        now: float | None = None,
        limit: int = 50,
        worker_id: str = "local",
    ) -> list[dict[str, Any]]:
        """Claim due persisted workflow timers, resume workflows, and finalize or release leases."""
        _, state_store = self._stores()
        eff_now = float(self._clock()) if now is None else float(now)
        due = await asyncio.to_thread(
            state_store.claim_due_timers,
            now=eff_now,
            limit=limit,
            worker_id=worker_id,
        )
        outcomes: list[dict[str, Any]] = []
        for timer in due:
            tid = str(timer["timer_id"])
            eid = str(timer["execution_id"])
            sig = str(timer["signal_key"])
            merged_payload = {
                **dict(timer.get("payload") or {}),
                "timer_id": tid,
                "wake_at": timer["wake_at"],
                "fired_at": eff_now,
            }
            try:
                rec = await self.resume_from_signal(eid, sig, payload=merged_payload)
                await asyncio.to_thread(state_store.complete_timer, tid, fired_at=eff_now)
                outcomes.append({
                    "timer_id": tid,
                    "execution_id": eid,
                    "signal_key": sig,
                    "status": rec.status,
                })
            except (KeyError, ValueError) as exc:
                await asyncio.to_thread(state_store.complete_timer, tid, fired_at=eff_now)
                outcomes.append({
                    "timer_id": tid,
                    "execution_id": eid,
                    "signal_key": sig,
                    "status": "skipped",
                    "error": str(exc),
                })
            except Exception as exc:
                _log.warning("timer wakeup failed for workflow %s (%s): %s", eid, sig, exc, exc_info=True)
                await asyncio.to_thread(state_store.release_timer, tid, retry_at=eff_now + 5.0)
                outcomes.append({
                    "timer_id": tid,
                    "execution_id": eid,
                    "signal_key": sig,
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                })
        return outcomes

    def next_timer_due(self) -> float | None:
        """When :meth:`process_due_timers` has something to do next."""
        return self._stores()[1].next_due()

    def _queue_adapter(self, queue_adapter: Any = None) -> Any:
        return queue_adapter if queue_adapter is not None else get_state_backend_adapter()

    def enqueue_workflow(
        self,
        workflow_name: str,
        input_data: dict[str, Any] | None = None,
        *,
        session_id: str = "workflow",
        priority: int = 0,
        delay_s: float = 0.0,
        dedupe_key: str | None = None,
        max_concurrency: int | None = None,
        queue_adapter: Any = None,
    ) -> str:
        """Enqueue a declarative workflow job onto the configured ``DistributedQueueAdapter``."""
        if self.registry.get(workflow_name) is None:
            raise KeyError(f"unknown workflow: {workflow_name}")
        adapter = self._queue_adapter(queue_adapter)
        payload = json.dumps(
            {
                "workflow_name": workflow_name,
                "input_data": dict(input_data or {}),
                "session_id": session_id,
                "max_concurrency": max_concurrency,
                "traceparent": current_traceparent(),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return str(
            adapter.enqueue(
                "workflows",
                payload,
                priority=priority,
                delay_s=delay_s,
                dedupe_key=dedupe_key,
            )
        )

    async def process_next_queued_workflow(
        self,
        *,
        consumer: str | None = None,
        visibility_timeout_s: float = 60.0,
        max_attempts: int = 3,
        retry_delay_s: float = 5.0,
        queue_adapter: Any = None,
    ) -> dict[str, Any] | None:
        """Lease and execute one queued workflow job, retrying or dead-lettering on failure."""
        adapter = self._queue_adapter(queue_adapter)
        eff_consumer = consumer or self._worker_id
        job = await asyncio.to_thread(
            adapter.lease_next,
            "workflows",
            consumer=eff_consumer,
            visibility_timeout_s=visibility_timeout_s,
        )
        if job is None:
            return None
        try:
            spec = json.loads(job.payload.decode("utf-8"))
        except Exception as exc:
            await asyncio.to_thread(adapter.ack, "workflows", job.job_id, consumer=eff_consumer)
            return {"job_id": job.job_id, "status": "invalid_payload", "error": str(exc), "acked": True}

        if str(spec.get("kind") or "") == "resume":
            eid = str(spec.get("execution_id") or "")
            sig = str(spec.get("signal_key") or "")
            sig_payload = spec.get("payload")
            eff_max_attempts = max(1, int(max_attempts))
            is_final_attempt = int(job.attempts) >= eff_max_attempts
            try:
                queued_tp = spec.get("traceparent") if isinstance(spec.get("traceparent"), str) else None
                with _enter_trace_stack(queued_tp if current_traceparent() is None else None):
                    rec = await self.resume_from_signal(eid, sig, payload=sig_payload)
                await asyncio.to_thread(adapter.ack, "workflows", job.job_id, consumer=eff_consumer)
                return {
                    "job_id": job.job_id,
                    "execution_id": rec.execution_id,
                    "status": rec.status,
                    "acked": True,
                }
            except (KeyError, ValueError) as exc:
                await asyncio.to_thread(adapter.ack, "workflows", job.job_id, consumer=eff_consumer)
                return {
                    "job_id": job.job_id,
                    "execution_id": eid,
                    "status": "dead_lettered",
                    "error": str(exc),
                    "attempts": job.attempts,
                    "acked": True,
                }
            except Exception as exc:
                if not is_final_attempt:
                    delay = max(0.0, float(retry_delay_s)) * (2 ** max(0, int(job.attempts) - 1))
                    await asyncio.to_thread(
                        adapter.nack, "workflows", job.job_id, consumer=eff_consumer, delay_s=delay
                    )
                    return {
                        "job_id": job.job_id,
                        "execution_id": eid,
                        "status": "retry_scheduled",
                        "error": str(exc),
                        "attempts": job.attempts,
                        "acked": False,
                    }
                await asyncio.to_thread(adapter.ack, "workflows", job.job_id, consumer=eff_consumer)
                return {
                    "job_id": job.job_id,
                    "execution_id": eid,
                    "status": "dead_lettered",
                    "error": str(exc),
                    "attempts": job.attempts,
                    "acked": True,
                }

        wf_name = str(spec.get("workflow_name") or "")
        in_data = spec.get("input_data") if isinstance(spec.get("input_data"), dict) else {}
        sess_id = str(spec.get("session_id") or "workflow")
        max_conc = spec.get("max_concurrency")

        if self.registry.get(wf_name) is None:
            await asyncio.to_thread(adapter.ack, "workflows", job.job_id, consumer=eff_consumer)
            return {
                "job_id": job.job_id,
                "status": "dead_lettered",
                "error": f"unknown workflow: {wf_name}",
                "attempts": job.attempts,
                "acked": True,
            }

        eff_max_attempts = max(1, int(max_attempts))
        is_final_attempt = int(job.attempts) >= eff_max_attempts
        try:
            queued_tp = spec.get("traceparent") if isinstance(spec.get("traceparent"), str) else None
            with _enter_trace_stack(queued_tp if current_traceparent() is None else None):
                rec = await self.start(
                    wf_name,
                    in_data,
                    session_id=sess_id,
                    max_concurrency=int(max_conc) if isinstance(max_conc, int) else None,
                    enqueue_dlq_on_fail=is_final_attempt,
                )
        except KeyError as exc:
            await asyncio.to_thread(adapter.ack, "workflows", job.job_id, consumer=eff_consumer)
            return {
                "job_id": job.job_id,
                "status": "dead_lettered",
                "error": str(exc),
                "attempts": job.attempts,
                "acked": True,
            }
        except Exception as exc:
            if not is_final_attempt:
                delay = max(0.0, float(retry_delay_s)) * (2 ** max(0, int(job.attempts) - 1))
                await asyncio.to_thread(
                    adapter.nack,
                    "workflows",
                    job.job_id,
                    consumer=eff_consumer,
                    delay_s=delay,
                )
                return {
                    "job_id": job.job_id,
                    "status": "retry_scheduled",
                    "error": str(exc),
                    "attempts": job.attempts,
                    "acked": False,
                }
            await asyncio.to_thread(adapter.ack, "workflows", job.job_id, consumer=eff_consumer)
            return {
                "job_id": job.job_id,
                "status": "dead_lettered",
                "error": str(exc),
                "attempts": job.attempts,
                "acked": True,
            }

        if rec.status in {"completed", "suspended"}:
            await asyncio.to_thread(adapter.ack, "workflows", job.job_id, consumer=eff_consumer)
            return {
                "job_id": job.job_id,
                "execution_id": rec.execution_id,
                "status": rec.status,
                "acked": True,
            }

        if job.attempts < max(1, int(max_attempts)):
            delay = max(0.0, float(retry_delay_s)) * (2 ** max(0, int(job.attempts) - 1))
            await asyncio.to_thread(
                adapter.nack,
                "workflows",
                job.job_id,
                consumer=eff_consumer,
                delay_s=delay,
            )
            return {
                "job_id": job.job_id,
                "execution_id": rec.execution_id,
                "status": "retry_scheduled",
                "attempts": job.attempts,
                "acked": False,
            }
        await asyncio.to_thread(adapter.ack, "workflows", job.job_id, consumer=eff_consumer)
        return {
            "job_id": job.job_id,
            "execution_id": rec.execution_id,
            "status": "dead_lettered",
            "attempts": job.attempts,
            "acked": True,
        }

    def queue_depth(self, *, queue_adapter: Any = None) -> dict[str, int]:
        """Return ready/leased/total counts for queued workflows."""
        return dict(self._queue_adapter(queue_adapter).queue_depth("workflows"))

    def close(self) -> None:
        if self._state_store is not None:
            self._state_store.close()
            self._state_store = None


_ENGINE_LOCK = threading.Lock()
_ENGINE: WorkflowEngine | None = None


def get_workflow_engine() -> WorkflowEngine:
    """Return the process-wide :class:`WorkflowEngine` singleton."""
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None:
            _ENGINE = WorkflowEngine()
        return _ENGINE


def reset_workflow_engine() -> None:
    """Close and clear the cached workflow engine singleton (for tests and shutdown)."""
    global _ENGINE
    with _ENGINE_LOCK:
        eng = _ENGINE
        _ENGINE = None
    if eng is not None:
        eng.close()


__all__ = [
    "WorkflowDLQRecord",
    "WorkflowDefinition",
    "WorkflowEngine",
    "WorkflowRegistry",
    "WorkflowRunRecord",
    "WorkflowStateStore",
    "get_workflow_engine",
    "reset_workflow_engine",
]
