"""Resource governance: the run tables its rows live in.

A Job's admission, finalization and reservations are lines of its session's
log; budget scopes are in the global log, which is read whenever the tables
are. The session of every Job is therefore always known, and a scan across
sessions can bring in each of them first.
"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from openprogram.models.usage.ledger import MOVED_TABLES, use_run_tables
from openprogram.runtime.execution._schema import TABLES
from openprogram.runtime.execution.store.ownership import owns_store_schema
from openprogram.runtime.execution.store.run_tables import (
    RunTables,
    TableHandle,
    log_for_path,
    tables_for,
)
from openprogram.runtime.jobs.resource_governance.usage import _budget_owners

_log = logging.getLogger(__name__)

_LIMIT_COLUMNS = (
    "max_total_tokens", "max_cost_microusd", "max_runtime_seconds", "idle_timeout_seconds",
)


def _tables_beside(usage_path: Path) -> RunTables:
    from openprogram.state.paths import get_run_state_path

    return tables_for(log_for_path(Path(usage_path).with_name(get_run_state_path().name)))


use_run_tables(_tables_beside)


def load_job_sessions(tables: RunTables) -> None:
    """Bring every session that has held a Job into memory."""
    sessions = {row["session_id"] for row in tables.handle.rows("budget_scopes", scope_kind="job")}
    for session_id in sessions:
        tables.ensure_session(session_id)
        # The lock is not fair: without a pause this loop takes it again
        # before a waiting request does, for every session in turn.
        time.sleep(0.0005)


def _with_recoverable_barrier(row: dict) -> dict:
    """A blocked admission written before barriers had a phase can still be lifted."""
    if not row.get("terminal_blocked") or row.get("terminal_block_phase") is not None:
        return row
    prior = row.get("terminal_block_prior_dispatch_ready")
    return {
        **row,
        "terminal_block_phase": "recovery",
        "terminal_block_expires_at": time.time() + 30.0,
        "terminal_block_prior_dispatch_ready": 0 if prior is None else prior,
    }


def rows_worth_keeping(stored: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """What an older usage file still means: limits set, and work not finished."""
    scopes = {row["budget_scope_id"]: row for row in stored.get("budget_scopes", ())}
    sessions = {row["session_id"]: row for row in scopes.values() if row["scope_kind"] == "session"}
    reservations = [
        {**row, "session_id": scopes[row["budget_scope_id"]]["session_id"]}
        for row in stored.get("usage_reservations", ())
        if row["state"] in ("reserved", "started") and row["budget_scope_id"] in scopes
    ]
    # A request already sent can remain billable after a Job is released.
    outstanding = {row["budget_scope_id"] for row in reservations}
    outstanding.update(
        row["budget_scope_id"] for row in stored.get("job_admissions", ()) if row["state"] != "released"
    )
    keep: set[str] = set()
    owners: set[str] = set()
    for scope_id in scopes:
        chain = _budget_owners(scope_id, scopes.get, sessions.get)
        if scope_id in outstanding:
            owners.update(item["budget_scope_id"] for item in chain)
        elif any(item[name] is not None for item in chain for name in _LIMIT_COLUMNS):
            keep.update(item["budget_scope_id"] for item in chain)
    keep.update(owners)
    admissions = [
        _with_recoverable_barrier(row)
        for row in stored.get("job_admissions", ())
        if row["state"] != "released" or row["budget_scope_id"] in owners
    ]
    return {
        "budget_scopes": [scopes[scope_id] for scope_id in scopes if scope_id in keep],
        "job_admissions": admissions,
        "job_finalizations": [row for row in stored.get("job_finalizations", ()) if row["state"] == "pending"],
        "usage_reservations": reservations,
    }


class TablesAccess:
    """How the governor reaches its rows."""

    ledger: Any
    #: Set for a Job runner's governor. Its first pass, seconds later, asks
    #: about every ended Job and every later pass asks again, so a session let
    #: go here was only read from its log a second time.
    keep_ended_sessions = False
    _opened_tables: RunTables | None = None
    _opening = threading.Lock()

    def _tables(self) -> RunTables:
        tables = self.ledger.run_tables()
        if self._opened_tables is not tables:
            with self._opening:
                if self._opened_tables is not tables:
                    self.ledger.open_accounting_reader()
                    try:
                        self._take_stored_rows(tables)
                    except Exception:
                        # The file keeps its tables, so the next start tries again.
                        _log.exception("job admission rows were not moved out of the usage file")
                    load_job_sessions(tables)
                    if not self.keep_ended_sessions:
                        self._forget_ended_sessions(tables)
                    self._opened_tables = tables
        return tables

    @staticmethod
    def _forget_ended_sessions(tables: RunTables) -> None:
        """Reading the sessions in settled what each still has unfinished; the
        ones with nothing unfinished leave memory at once instead of after an
        hour (they were 98 MB over 640 conversations)."""
        held = {row["session_id"] for row in tables.handle.rows(
            "job_admissions", where=lambda row: row["state"] != "released")}
        tables.forget_finished_sessions(0.0, now=time.time() + 1.0)
        # An ended execution can still hold an admission, when a crash came
        # between the two, and who releases it looks for it here.
        for session_id in held:
            tables.ensure_session(session_id)

    def _take_stored_rows(self, tables: RunTables) -> None:
        """Copy rows an older usage file still holds, then remove its tables."""
        if not owns_store_schema(self.ledger._path()):  # noqa: SLF001
            return
        stored = self.ledger.stored_run_table_rows()
        if stored is None:
            return
        keep = rows_worth_keeping(stored)
        with tables.transaction() as handle:
            for table in MOVED_TABLES:
                columns = set(TABLES[table].columns)
                for row in keep[table]:
                    handle.insert(
                        table, {name: value for name, value in row.items() if name in columns},
                        on_conflict="ignore",
                    )
        self.ledger.drop_stored_run_tables()
        _log.info("job admission rows moved out of %s", self.ledger._path())  # noqa: SLF001

    @contextmanager
    def _write(self) -> Iterator[TableHandle]:
        with self._tables().transaction() as handle:
            yield handle

    def _read(self) -> TableHandle:
        return self._tables().handle

    def _admission(self, tables: TableHandle, job_id: str, **equals: Any) -> dict | None:
        self.ledger.ensure_job_session(tables, job_id)
        return tables.first("job_admissions", job_id=job_id, **equals)

    def _pending_finalization(self, tables: TableHandle, job_id: str) -> bool:
        return tables.exists("job_finalizations", job_id=job_id, state="pending")
