"""What is removed from the rows of runs that are long over, for the upkeep of the records.

docs/reference/design/runtime/session/storage.html
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from openprogram.state.store.record import Record, visit
from openprogram.state.store.record.run_rows import ENDED, rows_after

from .._schema import TABLES
from .run_records import RunRecords
from .run_tables import GLOBAL_TABLES, RunTables

#: Of the rows of a run that ended longer ago only the execution itself stays.
THINNED_AFTER = 30 * 86_400.0
#: ``revisions.jsonl`` is written anew when it is longer than this and most of its lines are superseded.
GLOBAL_COMPACT_BYTES = 512 * 1024
#: The tables that go, with the column that names the execution.
_THINNED = {name: next(column for column in ("execution_id", "job_id") if column in table.columns)
            for name, table in TABLES.items()
            if name not in GLOBAL_TABLES | {"executions", "runs"} and {"execution_id", "job_id"} & set(table.columns)}


def _superfluous(db: sqlite3.Connection, before: float) -> list[tuple[str, str]]:
    old = {key for _table, key, row in rows_after(db, ["executions"], 0)
           if row["status"] in ENDED and row.get("ending_owed") is None
           and (row.get("terminal_at") or row.get("updated_at") or 0) < before}
    # Most conversations have no such run, and their other rows are not read.
    return [(table, key) for table, key, row in rows_after(db, _THINNED, 0) if row.get(_THINNED[table]) in old] if old else []


def thin(record: Record, now: float) -> int:
    """Remove the rows of runs that ended more than 30 days before ``now``, except the executions. How many went."""
    before = now - THINNED_AFTER
    if not visit(record, lambda db: _superfluous(db, before)):
        return 0
    with record.write() as w:
        gone = _superfluous(w._db, before)  # noqa: SLF001
        for table, key in gone:
            w.put(f"run.{table}", key, None)
    return len(gone)


def compact(state: Path) -> int:
    """Write ``revisions.jsonl`` of a profile anew when most of it is superseded. How many lines went."""
    if os.environ.get("OPENPROGRAM_TRIAL", "").strip() == "1":
        return 0    # the trial of an update demands that every line of before is still there
    records = RunRecords(state, of_profile=True)
    found = records.global_content()
    return RunTables(records).compact_global() if found is not None and found[1] > GLOBAL_COMPACT_BYTES else 0


__all__ = ["GLOBAL_COMPACT_BYTES", "THINNED_AFTER", "compact", "thin"]
