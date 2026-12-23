"""The counted work of a conversation through ``SessionStore``, for the tests of its limits.

Counted by SQLite itself (steps of its virtual machine, statements) and by the
reader (nodes made), so a limit does not depend on the machine or its load.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from openprogram.runtime.context.compaction.persistence import Persister
from openprogram.state.store import SessionNodeWriter, SessionStore
from openprogram.state.store.record import Record, close_all
from openprogram.state.store.record.database import Database
from openprogram.state.store.session.conversation import Conversation
from openprogram.state.store.session.nodes import Call
from tests.support.conversation_record import build

SID = "long"

SCREEN, TURN, APPEND, DELTA, CALL, LIST, STATE, NODE = (
    "last screen", "what one turn sends", "a message", "a streamed piece", "a call and its result", "the list",
    "a state document", "one message by its id")

#: Operation: steps, statements, nodes read. A message, a call and a list row each write the catalog too.
LIMITS = {
    SCREEN: (3_500, 45, 0),
    NODE: (110_000, 30, 1),         # a reply with 1,200 calls, whole
    TURN: (5_000, 250, 30),
    APPEND: (2_300, 90, 4),
    DELTA: (350, 18, 0),
    CALL: (2_100, 85, 4),
    LIST: (300, 15, 0),
    STATE: (350, 15, 0),
}


class Work:
    """What every database connection made since does, and the nodes read."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.steps = self.statements = self.nodes = 0
        connect, node = Database._connect, Conversation._node

        def counted(database: Database, mode: str) -> Any:
            connection = connect(database, mode)
            connection.set_progress_handler(self._step, 1)
            connection.set_trace_callback(self._statement)
            return connection

        def made(conversation: Conversation, row: Any) -> Call:
            self.nodes += 1
            return node(conversation, row)

        monkeypatch.setattr(Database, "_connect", counted)
        monkeypatch.setattr(Conversation, "_node", made)

    def _step(self) -> int:
        self.steps += 1
        return 0

    def _statement(self, _text: str) -> None:
        self.statements += 1

    def of(self, use: Callable[[], Any]) -> tuple[int, int, int]:
        self.steps = self.statements = self.nodes = 0
        use()
        return self.steps, self.statements, self.nodes


def long_conversation(root: Path, megabytes: float) -> Path:
    """A store with one conversation of this size, and the turns since its last summary."""
    store = SessionStore(root)
    store.create_session(SID, "main", title="long")
    folder = store._session_dir(SID)
    store.close()
    record = Record(folder)
    build(record, megabytes)
    record.rest()
    close_all()
    store = SessionStore(root)
    # A conversation this long was compacted: a summary stands for all but the end.
    chain = store.graph(SID).conversation.ask(lambda db: [
        {"id": id, "role": role, "predecessor": before} for id, role, before in db.execute(
            "SELECT n.id, n.role, p.id FROM node n LEFT JOIN node p ON p.n=n.predecessor WHERE n.role<>'code' ORDER BY n.n")])
    before = chain[-1]["id"]
    for turn in range(3):
        store.append_message(SID, {"id": f"q{turn}", "role": "user", "content": f"question {turn}", "predecessor": before})
        before = f"r{turn}"
        store.append_message(SID, {"id": before, "role": "assistant", "content": f"answer {turn}", "predecessor": f"q{turn}"})
    assert Persister().insert_summary_node(SID, summary_text="what was done before", cut_idx=len(chain),
                                           history=[*chain, {"id": "q0", "role": "user"}], db=store)
    store.reconcile_index()
    store.close()
    close_all()
    return root


def prepared(store: SessionStore) -> Any:
    """What one turn sends, as the engine makes it."""
    from openprogram.models.providers.types import Model
    from openprogram.runtime.context.engine import DefaultContextEngine

    model = Model(id="m", name="m", api="completion", provider="test", base_url="", context_window=200_000, max_tokens=8192)
    session = store.get_session(SID)
    history = store.history_in_effect(SID, session["head_id"])
    return DefaultContextEngine().prepare(
        agent=None, session=session, history=history, model=model, system_prompt="s", head_id=session["head_id"],
        exclude_live_prompt=False)


@contextmanager
def opened(root: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SessionStore]:
    """The store as the process's own, just opened."""
    store = SessionStore(root)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    try:
        yield store
    finally:
        store.close()
        close_all()


def costs_of(root: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, tuple[int, int, int]]:
    work = Work(monkeypatch)
    found: dict[str, tuple[int, int, int]] = {}
    with opened(root, monkeypatch) as store:
        head = store.get_session(SID)["head_id"]       # the first use opens the connections
        found[SCREEN] = work.of(lambda: store.screen(SID, items=60))
        found[NODE] = work.of(lambda: store.get_messages_by_id(SID, ["a0"]))
        found[TURN] = work.of(lambda: prepared(store))
        found[LIST] = work.of(store.list_sessions)
        store.append_message(SID, {"id": "q", "role": "user", "content": "q", "predecessor": head})
        found[APPEND] = work.of(lambda: store.append_message(
            SID, {"id": "r", "role": "assistant", "content": "", "predecessor": "q", "status": "running"}))
        store.update_stream_progress(SID, "r", change={"from": 0, "blocks": [{"type": "text", "text": "x"}], "stream_seq": 1})
        found[DELTA] = work.of(lambda: store.update_stream_progress(
            SID, "r", change={"text": (0, "and more"), "stream_seq": 2}))
        writer = SessionNodeWriter(store, SID)
        found[CALL] = work.of(lambda: writer.append(Call(
            id="c", role="code", name="bash", input={"command": "ls"}, output="x", caller="r")))
        document = store.state_file(SID, "todos.json")
        document.write_text("[]")
        found[STATE] = work.of(lambda: document.write_text("[1]"))
        assert store.screen(SID, items=2)[-1].text == "xand more"
    return found
