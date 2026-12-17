"""A writer changes its own fields of a conversation and keeps what others wrote meanwhile.

Two stores on one folder stand for two processes, and for a turn of this one
that still holds the index it opened before the cache was dropped.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from openprogram.state.store.session.session_store import SessionStore

SID = "s1"


def _message(node_id: str, predecessor: str | None) -> dict:
    return {"id": node_id, "role": "user", "content": node_id, "predecessor": predecessor}


@pytest.fixture
def stores(tmp_path: Path) -> tuple[SessionStore, SessionStore]:
    mine = SessionStore(tmp_path)
    mine.create_session(SID, "main")
    mine.append_message(SID, _message("u1", None))
    mine.append_message(SID, _message("u2", "u1"))
    mine.update_session(SID, goal={"version": 1, "status": "active"})
    other = SessionStore(tmp_path)
    other.get_session(SID)
    return mine, other


WRITES = {
    "append": lambda store: store.append_message(SID, _message("u3", "u2")),
    "append beside the head": lambda store: store.append_message(SID, _message("side", "u1"), advance_head=False),
    "drop a message": lambda store: store.drop_message(SID, "u2"),
    "delete a message": lambda store: store.delete_nodes(SID, ["u2"]),
    "merge": lambda store: store.mark_merged(SID, ["u1"]),
    "head": lambda store: store.set_head(SID, "u1"),
    "setting": lambda store: store.update_session(SID, title="mine"),
}


@pytest.mark.parametrize("write", WRITES.values(), ids=WRITES)
def test_a_write_that_waited_keeps_what_the_other_wrote(stores, monkeypatch, write):
    mine, other = stores
    mine.get_session(SID)
    opened = mine._open

    def opened_then_overtaken(session_id, **kwargs):
        pair = opened(session_id, **kwargs)
        monkeypatch.setattr(mine, "_open", opened)
        assert other.compare_and_set_session_dict(SID, "goal", version=1, value={"version": 2, "status": "paused"})
        other.update_session(SID, model="theirs")
        return pair

    monkeypatch.setattr(mine, "_open", opened_then_overtaken)
    write(mine)
    if mine._open is not opened:  # this write does not open the index
        opened_then_overtaken(SID)
    for store in (mine, other, SessionStore(mine.root_path)):
        row = store.get_session(SID)
        assert (row["extra_meta"]["goal"], row["model"]) == ({"version": 2, "status": "paused"}, "theirs")


def test_a_message_added_under_an_old_tip_leaves_the_head_where_the_other_moved_it(stores, monkeypatch):
    mine, other = stores
    opened = mine._open

    def opened_then_overtaken(session_id, **kwargs):
        pair = opened(session_id, **kwargs)
        monkeypatch.setattr(mine, "_open", opened)
        other.append_message(SID, _message("theirs", "u2"))
        return pair

    monkeypatch.setattr(mine, "_open", opened_then_overtaken)
    mine.append_message(SID, _message("late", "u2"))
    for store in (mine, other):
        assert store.get_session(SID)["head_id"] == "theirs"
        assert {"theirs", "late"} <= set(store._open(SID)[1].nodes_by_id)
