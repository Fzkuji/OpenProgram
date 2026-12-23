"""Rows of runs written into a conversation's record as another process would write them."""
from __future__ import annotations

from openprogram.runtime.execution._schema import TABLES
from openprogram.state.store.record import open_record
from openprogram.state.store.record.run_rows import row_key


def write_run_rows(sessions, session_id, rows) -> None:
    """``rows`` are pairs of a table and the columns of its row."""
    after = []
    with sessions.writing_run_rows(session_id, after, wait=5) as write:
        for table, values in rows:
            write.put(table, row_key(values[column] for column in TABLES[table].key), values)
    for step in after:
        step()


def read_run_rows(sessions, session_id, table) -> list[dict]:
    """The rows of ``table`` in the record, without the columns that hold their default."""
    found = sessions.read_run_rows(session_id, (table,))
    return [] if found is None else [value for _table, _key, value in found[1]]


def read_at_a_start(records, session_id) -> bool:
    """Whether a start would read the runs of a conversation that has been left alone for a while.

    The catalog hears that nothing is left to do when the record is closed, and
    that a killed process is gone when the Worker looks at what it had open; a
    start before that reads the conversation once for nothing.
    """
    records.sessions.reconcile_index()
    open_record(session_id, root=records.sessions.conversations_path).rest()
    return session_id in records.left_open()
