"""WAL SQLite storage for eval suites and evaluation run reports."""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import threading
import time
from typing import Any
import uuid

from openprogram.runtime.evals.models import (
    EvalAssertion,
    EvalAssertionResult,
    EvalCase,
    EvalCaseResult,
    EvalRunReport,
    EvalSuite,
)
from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store

_EVAL_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create eval_suites, eval_suite_versions, eval_runs tables",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS eval_suites ("
            "suite_id TEXT PRIMARY KEY, "
            "name TEXT NOT NULL, "
            "description TEXT NOT NULL DEFAULT '', "
            "cases_json TEXT NOT NULL, "
            "created_at REAL NOT NULL, "
            "version INTEGER NOT NULL DEFAULT 1, "
            "parent_version INTEGER);"
            "CREATE TABLE IF NOT EXISTS eval_suite_versions ("
            "suite_id TEXT NOT NULL, "
            "version INTEGER NOT NULL, "
            "name TEXT NOT NULL, "
            "description TEXT NOT NULL DEFAULT '', "
            "cases_json TEXT NOT NULL, "
            "created_at REAL NOT NULL, "
            "parent_version INTEGER, "
            "PRIMARY KEY (suite_id, version));"
            "CREATE TABLE IF NOT EXISTS eval_runs ("
            "run_id TEXT PRIMARY KEY, "
            "suite_id TEXT NOT NULL, "
            "total_cases INTEGER NOT NULL, "
            "passed_cases INTEGER NOT NULL, "
            "pass_rate REAL NOT NULL, "
            "mean_score REAL NOT NULL, "
            "report_json TEXT NOT NULL, "
            "created_at REAL NOT NULL);"
            "CREATE INDEX IF NOT EXISTS idx_eval_runs_suite ON eval_runs(suite_id, created_at DESC);"
        ),
    ),
    SchemaMigration(
        version=2,
        description="add workspace_id tenant isolation column to eval_suites",
        sql_sqlite="ALTER TABLE eval_suites ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default';",
        sql_postgres="ALTER TABLE eval_suites ADD COLUMN IF NOT EXISTS workspace_id TEXT NOT NULL DEFAULT 'default';",
    ),
)


class EvalStore:
    """Thread-safe WAL SQLite / PostgreSQL persistence for eval suites and run reports."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self.path = Path(db_path)
        self._lock = threading.Lock()
        self._store = store or open_relational_store("evals", self.path)
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._store.apply_migrations("evals", _EVAL_MIGRATIONS)
            if self._store.dialect == "sqlite":
                cols = {
                    str(r["name"])
                    for r in self._store.fetchall("PRAGMA table_info(eval_suites)")
                }
                if "version" not in cols:
                    self._store.execute("ALTER TABLE eval_suites ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
                if "parent_version" not in cols:
                    self._store.execute("ALTER TABLE eval_suites ADD COLUMN parent_version INTEGER")

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _serialize_cases(cases: list[EvalCase] | tuple[EvalCase, ...]) -> str:
        raw_cases = [asdict(c) for c in cases]
        return json.dumps(raw_cases, ensure_ascii=False, default=str)

    @staticmethod
    def _suite_from_row(row: Any) -> EvalSuite:
        raw_cases = json.loads(row["cases_json"] or "[]")
        cases: list[EvalCase] = []
        for c in raw_cases:
            assertions = tuple(
                EvalAssertion(
                    kind=str(a["kind"]),
                    value=a.get("value"),
                    weight=float(a.get("weight", 1.0)),
                )
                for a in (c.get("assertions") or ())
            )
            cases.append(EvalCase(
                case_id=str(c["case_id"]),
                execution_id=str(c["execution_id"]),
                assertions=assertions,
                counterfactual=c.get("counterfactual"),
                description=str(c.get("description") or ""),
            ))
        keys = set(row.keys())
        version = int(row["version"]) if "version" in keys and row["version"] is not None else 1
        parent_raw = row["parent_version"] if "parent_version" in keys else None
        parent_version = int(parent_raw) if parent_raw is not None else None
        workspace_id = str(row["workspace_id"]) if "workspace_id" in keys and row["workspace_id"] else "default"
        return EvalSuite(
            suite_id=str(row["suite_id"]),
            name=str(row["name"]),
            cases=tuple(cases),
            description=str(row["description"]),
            created_at=float(row["created_at"]),
            version=version,
            parent_version=parent_version,
            workspace_id=workspace_id,
        )

    def create_suite(
        self,
        name: str,
        cases: list[EvalCase] | tuple[EvalCase, ...],
        *,
        description: str = "",
        suite_id: str | None = None,
        workspace_id: str = "default",
    ) -> EvalSuite:
        if not name or not name.strip():
            raise ValueError("suite name must be non-empty")
        sid = suite_id or f"suite_{uuid.uuid4().hex[:12]}"
        clean_ws = str(workspace_id or "default").strip() or "default"
        now = time.time()
        suite = EvalSuite(
            suite_id=sid,
            name=name.strip(),
            cases=tuple(cases),
            description=description,
            created_at=now,
            version=1,
            parent_version=None,
            workspace_id=clean_ws,
        )
        cases_json = self._serialize_cases(suite.cases)
        with self._lock:
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO eval_suites (suite_id, name, description, cases_json, created_at, version, parent_version, workspace_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sid, suite.name, suite.description, cases_json, now, 1, None, clean_ws),
                )
                self._store.execute(
                    """
                    INSERT INTO eval_suite_versions (suite_id, version, name, description, cases_json, created_at, parent_version)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sid, 1, suite.name, suite.description, cases_json, now, None),
                )
        return suite

    def update_suite(
        self,
        suite_id: str,
        cases: list[EvalCase] | tuple[EvalCase, ...] | None = None,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> EvalSuite:
        """Create a new versioned snapshot for an existing eval suite."""
        now = time.time()
        with self._lock:
            with self._store.transaction():
                row = self._store.fetchone("SELECT * FROM eval_suites WHERE suite_id = ?", (suite_id,))
                if row is None:
                    raise KeyError(f"unknown eval suite: {suite_id}")
                current = self._suite_from_row(row)
                if name is not None and not name.strip():
                    raise ValueError("suite name must be non-empty")
                next_name = name.strip() if name is not None and name.strip() else current.name
                next_description = description if description is not None else current.description
                next_cases = tuple(cases) if cases is not None else current.cases
                next_version = current.version + 1
                cases_json = self._serialize_cases(next_cases)
                self._store.execute(
                    """
                    UPDATE eval_suites
                       SET name = ?, description = ?, cases_json = ?, created_at = ?,
                           version = ?, parent_version = ?
                     WHERE suite_id = ?
                    """,
                    (next_name, next_description, cases_json, now, next_version, current.version, suite_id),
                )
                self._store.execute(
                    """
                    INSERT INTO eval_suite_versions (suite_id, version, name, description, cases_json, created_at, parent_version)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (suite_id, next_version, next_name, next_description, cases_json, now, current.version),
                )
        return EvalSuite(
            suite_id=suite_id,
            name=next_name,
            cases=next_cases,
            description=next_description,
            created_at=now,
            version=next_version,
            parent_version=current.version,
            workspace_id=current.workspace_id,
        )

    def get_suite(self, suite_id: str) -> EvalSuite | None:
        with self._lock:
            row = self._store.fetchone("SELECT * FROM eval_suites WHERE suite_id = ?", (suite_id,))
            return self._suite_from_row(row) if row is not None else None

    def get_suite_version(self, suite_id: str, version: int) -> EvalSuite | None:
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM eval_suite_versions WHERE suite_id = ? AND version = ?",
                (suite_id, int(version)),
            )
            if row is not None:
                return self._suite_from_row(row)
            current = self._store.fetchone(
                "SELECT * FROM eval_suites WHERE suite_id = ? AND version = ?",
                (suite_id, int(version)),
            )
            return self._suite_from_row(current) if current is not None else None

    def list_suites(self, *, limit: int = 100) -> list[EvalSuite]:
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM eval_suites ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            )
            return [self._suite_from_row(r) for r in rows]

    def save_run(self, report: EvalRunReport) -> EvalRunReport:
        payload = asdict(report)
        with self._lock:
            self._store.execute(
                """
                INSERT INTO eval_runs (
                    run_id, suite_id, total_cases, passed_cases, pass_rate,
                    mean_score, report_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report.run_id,
                    report.suite_id,
                    report.total_cases,
                    report.passed_cases,
                    report.pass_rate,
                    report.mean_score,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    report.created_at,
                ),
            )
        return report

    @staticmethod
    def _report_from_row(row: Any) -> EvalRunReport:
        raw = json.loads(row["report_json"])
        cases = tuple(
            EvalCaseResult(
                case_id=str(c["case_id"]),
                execution_id=str(c["execution_id"]),
                passed=bool(c["passed"]),
                score=float(c["score"]),
                assertions=tuple(
                    EvalAssertionResult(
                        kind=str(a["kind"]),
                        passed=bool(a["passed"]),
                        score=float(a["score"]),
                        detail=str(a.get("detail") or ""),
                    )
                    for a in (c.get("assertions") or ())
                ),
                counterfactual_diff=c.get("counterfactual_diff"),
            )
            for c in (raw.get("cases") or ())
        )
        return EvalRunReport(
            run_id=str(raw["run_id"]),
            suite_id=str(raw["suite_id"]),
            total_cases=int(raw["total_cases"]),
            passed_cases=int(raw["passed_cases"]),
            pass_rate=float(raw["pass_rate"]),
            mean_score=float(raw["mean_score"]),
            cases=cases,
            created_at=float(raw["created_at"]),
            metadata=dict(raw.get("metadata") or {}),
        )

    def get_run(self, run_id: str) -> EvalRunReport | None:
        with self._lock:
            row = self._store.fetchone("SELECT * FROM eval_runs WHERE run_id = ?", (run_id,))
            if row is None:
                return None
            return self._report_from_row(row)

    def list_runs(self, suite_id: str | None = None, *, limit: int = 50) -> list[EvalRunReport]:
        cap = max(1, min(int(limit), 500))
        with self._lock:
            if suite_id is not None:
                rows = self._store.fetchall(
                    "SELECT * FROM eval_runs WHERE suite_id = ? ORDER BY created_at DESC LIMIT ?",
                    (str(suite_id), cap),
                )
            else:
                rows = self._store.fetchall(
                    "SELECT * FROM eval_runs ORDER BY created_at DESC LIMIT ?",
                    (cap,),
                )
            return [self._report_from_row(r) for r in rows]


_EVAL_LOCK = threading.Lock()
_DEFAULT_EVAL_STORE: EvalStore | None = None


def get_eval_store() -> EvalStore:
    from openprogram.state.paths import get_state_dir

    global _DEFAULT_EVAL_STORE
    with _EVAL_LOCK:
        if _DEFAULT_EVAL_STORE is None:
            _DEFAULT_EVAL_STORE = EvalStore(get_state_dir() / "evals" / "evals.sqlite")
        return _DEFAULT_EVAL_STORE


def reset_eval_store() -> None:
    global _DEFAULT_EVAL_STORE
    with _EVAL_LOCK:
        st = _DEFAULT_EVAL_STORE
        _DEFAULT_EVAL_STORE = None
    if st is not None:
        st.close()
