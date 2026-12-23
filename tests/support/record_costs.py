"""The counted work of a record, for ``test_costs.py`` and ``test_long.py``."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from openprogram.state.store.record import Record
from tests.support.conversation_record import call, reply, result, user

LAST_SCREEN = "last screen in a reply of 1,200 calls"

#: Operation: steps, statements.
LIMITS = {
    LAST_SCREEN: (2500, 8),
    "one node with its bodies": (150, 10),
    "user message": (350, 14),
    "call start": (300, 12),
    "call end": (250, 10),
    "streamed delta": (100, 5),
    "changes, one node changed": (60, 5),
}


class Counted(Record):
    """Counts what every connection of it does."""

    steps = statements = 0

    def _connect(self, mode: str) -> Any:
        connection = super()._connect(mode)

        def step() -> int:
            self.steps += 1
            return 0

        def statement(_text: str) -> None:
            self.statements += 1
        connection.set_progress_handler(step, 1)
        connection.set_trace_callback(statement)
        return connection

    def count(self, use: Callable[[], Any]) -> tuple[int, int]:
        self.steps = self.statements = 0
        use()
        return self.steps, self.statements


def costs_of(folder: Path) -> dict[str, tuple[int, int]]:
    record = Counted(folder)
    record.screen()
    record.structure()
    with record.write(False):
        pass                    # the first use opens the connections
    costs = {LAST_SCREEN: record.count(record.screen)}
    costs["one node with its bodies"] = record.count(lambda: record.node("c0.600"))
    costs["user message"] = record.count(lambda: user(record, "u", "x"))
    node = reply(record, "a")
    with record.write(False) as w:
        idx = w.open_part(node, "text")
    made: list[int] = []
    costs["streamed delta"] = record.count(lambda: delta(record, node, idx, 0))
    costs["call start"] = record.count(lambda: made.append(call(record, node, "c", {"command": "ls"})))
    costs["call end"] = record.count(lambda: result(record, made[0], "x"))
    stamp = record.changes(0).stamp
    with record.write(False) as w:
        w.set(node, status="done")
    costs["changes, one node changed"] = record.count(lambda: record.changes(stamp))
    record.rest()
    return costs


def delta(record: Record, node: int, idx: int, frame: int, text: str = "x") -> None:
    with record.write(False) as w:
        w.add_text(node, idx, text, frame)
