"""The logical restore of Postgres tables."""
from __future__ import annotations

from contextlib import nullcontext

from openprogram.operations.backup import _restore_postgres_logical


class _Postgres:
    """A store whose tables have no sequence to reset."""

    dialect = "postgres"

    def __init__(self) -> None:
        self.statements: list[str] = []

    def transaction(self):
        return nullcontext()

    def execute(self, statement, _values=()):
        self.statements.append(statement)

    def fetchone(self, _statement, _values=()):
        raise RuntimeError("no such sequence")


def test_a_sequence_that_cannot_be_reset_does_not_end_the_restore():
    store = _Postgres()
    tables = {"notes": {"columns": ["id"], "rows": [{"id": 1}]}}
    assert _restore_postgres_logical({"tables": tables}, store) == ["postgres:notes"]
    assert any(statement.startswith("INSERT INTO") for statement in store.statements)
