"""Logical restore error handling with an in-memory store double."""
from __future__ import annotations

from contextlib import nullcontext
from unittest.mock import Mock

from openprogram.operations import backup


def test_serial_sequence_lookup_failure_logs_the_column_and_continues(caplog):
    store = Mock(dialect="postgres")
    store.transaction.return_value = nullcontext()
    lookup_error = OSError("sequence lookup unavailable")
    store.fetchone.side_effect = [lookup_error, None]
    payload = {"tables": {"items": {"columns": ["id", "label"], "rows": []}}}

    with caplog.at_level("DEBUG", logger=backup.__name__):
        restored = backup._restore_postgres_logical(payload, store)

    assert restored == ["postgres:items"]
    assert [call.args[1] for call in store.fetchone.call_args_list] == [("items", "id"), ("items", "label")]
    assert any(record.exc_info and record.exc_info[1] is lookup_error and "items.id" in record.getMessage()
               for record in caplog.records)
