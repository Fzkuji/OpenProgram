"""Persistent flaky-test quarantine store backed by RelationalStore."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import logging
import math
from pathlib import Path
import threading
import time
from typing import Any

from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

_log = logging.getLogger(__name__)

_QUARANTINE_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create test_quarantine table",
        sql_sqlite="""
            CREATE TABLE IF NOT EXISTS test_quarantine (
                workspace_id TEXT NOT NULL,
                test_id TEXT NOT NULL,
                pass_count INTEGER NOT NULL DEFAULT 0,
                fail_count INTEGER NOT NULL DEFAULT 0,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                flaky_flips INTEGER NOT NULL DEFAULT 0,
                quarantined INTEGER NOT NULL DEFAULT 0,
                quarantine_reason TEXT,
                quarantined_at REAL,
                last_outcome TEXT,
                last_duration_ms REAL NOT NULL DEFAULT 0.0,
                updated_at REAL NOT NULL,
                PRIMARY KEY (workspace_id, test_id)
            );
            CREATE INDEX IF NOT EXISTS idx_test_quarantine_ws
                ON test_quarantine(workspace_id, quarantined, updated_at DESC);
        """,
    ),
)


@dataclass(frozen=True)
class TestHealthRecord:
    """Flaky-test history and quarantine state for one test identifier in a workspace."""

    test_id: str
    workspace_id: str
    pass_count: int
    fail_count: int
    consecutive_failures: int
    flaky_flips: int
    quarantined: bool
    quarantine_reason: str | None
    quarantined_at: float | None
    last_outcome: str | None
    last_duration_ms: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class FlakyTestQuarantineStore:
    """Tracks per-test pass/fail flip instability and manages automatic/manual quarantine."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        if store is not None:
            self._store = store
            self.db_path = db_path or self._default_path()
            self._store.apply_migrations("test_quarantine", _QUARANTINE_MIGRATIONS)
            return
        resolved = db_path or self._default_path()
        self.db_path = resolved
        resolved.parent.mkdir(parents=True, exist_ok=True)
        self._store = open_relational_store("test_quarantine", resolved)
        self._store.apply_migrations("test_quarantine", _QUARANTINE_MIGRATIONS)

    @staticmethod
    def _default_path() -> Path:
        from openprogram.state.paths import get_state_dir

        return get_state_dir() / "evals" / "test_quarantine.sqlite"

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _row_to_record(row: Any) -> TestHealthRecord:
        return TestHealthRecord(
            test_id=str(row["test_id"]),
            workspace_id=str(row["workspace_id"] or "default"),
            pass_count=int(row["pass_count"] or 0),
            fail_count=int(row["fail_count"] or 0),
            consecutive_failures=int(row["consecutive_failures"] or 0),
            flaky_flips=int(row["flaky_flips"] or 0),
            quarantined=bool(int(row["quarantined"] or 0)),
            quarantine_reason=str(row["quarantine_reason"]) if row["quarantine_reason"] else None,
            quarantined_at=float(row["quarantined_at"]) if row["quarantined_at"] is not None else None,
            last_outcome=str(row["last_outcome"]) if row["last_outcome"] else None,
            last_duration_ms=float(row["last_duration_ms"] or 0.0),
            updated_at=float(row["updated_at"] or 0.0),
        )

    def record_outcome(
        self,
        test_id: str,
        *,
        passed: bool,
        workspace_id: str = "default",
        duration_ms: float = 0.0,
        flake_flip_threshold: int = 2,
        consecutive_fail_threshold: int = 5,
    ) -> TestHealthRecord:
        tid = str(test_id or "").strip()
        if not tid or len(tid) > 512:
            raise ValueError("test_id must be a non-empty string (<=512 chars)")
        ws = str(workspace_id or "default").strip() or "default"
        flip_limit = max(1, int(flake_flip_threshold))
        consec_limit = max(1, int(consecutive_fail_threshold))
        outcome = "pass" if bool(passed) else "fail"
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, (int, float)):
            raise ValueError("duration_ms must be a finite non-negative number")
        dur = float(duration_ms)
        if not math.isfinite(dur) or dur < 0.0:
            raise ValueError("duration_ms must be a finite non-negative number")
        now = time.time()

        with self._lock:
            with self._store.transaction():
                select_sql = (
                    "SELECT * FROM test_quarantine WHERE workspace_id = ? AND test_id = ? FOR UPDATE"
                    if self._store.dialect == "postgres"
                    else "SELECT * FROM test_quarantine WHERE workspace_id = ? AND test_id = ?"
                )
                row = self._store.fetchone(select_sql, (ws, tid))
                if row is None:
                    p_cnt = 1 if bool(passed) else 0
                    f_cnt = 0 if bool(passed) else 1
                    consec = 0 if bool(passed) else 1
                    flips = 0
                    quar = False
                    q_reason = None
                    q_at = None
                else:
                    p_cnt = int(row["pass_count"] or 0) + (1 if bool(passed) else 0)
                    f_cnt = int(row["fail_count"] or 0) + (0 if bool(passed) else 1)
                    consec = 0 if bool(passed) else (int(row["consecutive_failures"] or 0) + 1)
                    prev_out = str(row["last_outcome"] or "")
                    flips = int(row["flaky_flips"] or 0) + (1 if prev_out and prev_out != outcome else 0)
                    quar = bool(int(row["quarantined"] or 0))
                    q_reason = str(row["quarantine_reason"]) if row["quarantine_reason"] else None
                    q_at = float(row["quarantined_at"]) if row["quarantined_at"] is not None else None

                if not quar:
                    if flips >= flip_limit:
                        quar = True
                        q_reason = "auto_flaky_flip_threshold"
                        q_at = now
                    elif consec >= consec_limit:
                        quar = True
                        q_reason = "auto_consecutive_failures"
                        q_at = now

                self._store.execute(
                    """
                    INSERT INTO test_quarantine (
                        workspace_id, test_id, pass_count, fail_count, consecutive_failures,
                        flaky_flips, quarantined, quarantine_reason, quarantined_at,
                        last_outcome, last_duration_ms, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(workspace_id, test_id) DO UPDATE SET
                        pass_count = excluded.pass_count,
                        fail_count = excluded.fail_count,
                        consecutive_failures = excluded.consecutive_failures,
                        flaky_flips = excluded.flaky_flips,
                        quarantined = excluded.quarantined,
                        quarantine_reason = excluded.quarantine_reason,
                        quarantined_at = excluded.quarantined_at,
                        last_outcome = excluded.last_outcome,
                        last_duration_ms = excluded.last_duration_ms,
                        updated_at = excluded.updated_at
                    """,
                    (
                        ws,
                        tid,
                        p_cnt,
                        f_cnt,
                        consec,
                        flips,
                        1 if quar else 0,
                        q_reason,
                        q_at,
                        outcome,
                        dur,
                        now,
                    ),
                )
            return TestHealthRecord(
                test_id=tid,
                workspace_id=ws,
                pass_count=p_cnt,
                fail_count=f_cnt,
                consecutive_failures=consec,
                flaky_flips=flips,
                quarantined=quar,
                quarantine_reason=q_reason,
                quarantined_at=q_at,
                last_outcome=outcome,
                last_duration_ms=dur,
                updated_at=now,
            )

    def set_quarantine(
        self,
        test_id: str,
        *,
        quarantined: bool,
        workspace_id: str = "default",
        reason: str | None = None,
    ) -> TestHealthRecord:
        tid = str(test_id or "").strip()
        if not tid or len(tid) > 512:
            raise ValueError("test_id must be a non-empty string (<=512 chars)")
        ws = str(workspace_id or "default").strip() or "default"
        now = time.time()
        flag = bool(quarantined)
        q_reason = (
            str(reason or ("manual_quarantine" if flag else "")).strip()[:240] or None
            if flag
            else None
        )
        q_at = now if flag else None

        with self._lock:
            with self._store.transaction():
                if not flag:
                    self._store.execute(
                        """
                        INSERT INTO test_quarantine (
                            workspace_id, test_id, pass_count, fail_count, consecutive_failures,
                            flaky_flips, quarantined, quarantine_reason, quarantined_at,
                            last_outcome, last_duration_ms, updated_at
                        ) VALUES (?, ?, 0, 0, 0, 0, 0, NULL, NULL, NULL, 0.0, ?)
                        ON CONFLICT(workspace_id, test_id) DO UPDATE SET
                            quarantined = 0,
                            quarantine_reason = NULL,
                            quarantined_at = NULL,
                            flaky_flips = 0,
                            consecutive_failures = 0,
                            updated_at = excluded.updated_at
                        """,
                        (ws, tid, now),
                    )
                else:
                    self._store.execute(
                        """
                        INSERT INTO test_quarantine (
                            workspace_id, test_id, pass_count, fail_count, consecutive_failures,
                            flaky_flips, quarantined, quarantine_reason, quarantined_at,
                            last_outcome, last_duration_ms, updated_at
                        ) VALUES (?, ?, 0, 0, 0, 0, 1, ?, ?, NULL, 0.0, ?)
                        ON CONFLICT(workspace_id, test_id) DO UPDATE SET
                            quarantined = 1,
                            quarantine_reason = excluded.quarantine_reason,
                            quarantined_at = excluded.quarantined_at,
                            updated_at = excluded.updated_at
                        """,
                        (ws, tid, q_reason, q_at, now),
                    )
                fresh = self._store.fetchone(
                    "SELECT * FROM test_quarantine WHERE workspace_id = ? AND test_id = ?",
                    (ws, tid),
                )
                assert fresh is not None
                return self._row_to_record(fresh)

    def is_quarantined(self, test_id: str, *, workspace_id: str = "default") -> bool:
        tid = str(test_id or "").strip()
        if not tid:
            return False
        ws = str(workspace_id or "default").strip() or "default"
        with self._lock:
            row = self._store.fetchone(
                "SELECT quarantined FROM test_quarantine WHERE workspace_id = ? AND test_id = ?",
                (ws, tid),
            )
            return bool(row is not None and int(row["quarantined"] or 0))

    def list_tests(
        self,
        *,
        workspace_id: str | None = None,
        quarantined_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(str(workspace_id))
        if quarantined_only:
            clauses.append("quarantined = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM test_quarantine {where} ORDER BY updated_at DESC, test_id ASC"
        with self._lock:
            rows = self._store.fetchall(sql, tuple(params))
        return [self._row_to_record(r).to_dict() for r in rows]

    def summary(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        items = self.list_tests(workspace_id=workspace_id)
        q_items = [x for x in items if x["quarantined"]]
        return {
            "workspace_id": workspace_id,
            "tracked_tests": len(items),
            "quarantined_count": len(q_items),
            "flaky_tests": [x["test_id"] for x in q_items],
        }


_QUAR_LOCK = threading.Lock()
_DEFAULT_QUAR_STORE: FlakyTestQuarantineStore | None = None


def get_flaky_test_quarantine_store() -> FlakyTestQuarantineStore:
    global _DEFAULT_QUAR_STORE
    with _QUAR_LOCK:
        if _DEFAULT_QUAR_STORE is None:
            _DEFAULT_QUAR_STORE = FlakyTestQuarantineStore()
        return _DEFAULT_QUAR_STORE


def reset_flaky_test_quarantine_store() -> None:
    global _DEFAULT_QUAR_STORE
    with _QUAR_LOCK:
        st = _DEFAULT_QUAR_STORE
        _DEFAULT_QUAR_STORE = None
    if st is not None:
        st.close()


__all__ = [
    "FlakyTestQuarantineStore",
    "TestHealthRecord",
    "get_flaky_test_quarantine_store",
    "reset_flaky_test_quarantine_store",
]
