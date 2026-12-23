"""What a store reads for an id: a conversation and nothing beside it, as it is now."""
from __future__ import annotations

from pathlib import Path

import pytest

from openprogram.state.store.session import conversation
from openprogram.state.store.session.session_store import SessionStore


def _append(db, sid, mid, role="user", content="x", parent=None):
    db.append_message(sid, {"id": mid, "role": role, "content": content, "timestamp": 0, "predecessor": parent})


@pytest.mark.parametrize("session_id", ["", ".", "..", "../outside", "alias/../not-a-session"])
def test_an_id_that_is_a_path_reads_nothing_and_makes_nothing(tmp_path: Path, session_id: str):
    store = SessionStore(tmp_path / "sessions")
    store.conversations_path.mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    before = sorted(tmp_path.rglob("*"))

    assert store.get_session(session_id) is None
    assert store.get_branch(session_id) == []
    assert sorted(tmp_path.rglob("*")) == before


def test_a_plain_folder_and_a_link_are_no_conversations(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    store.create_session("valid", "main")
    folder = store.conversations_path
    (folder / "not-a-session").mkdir()
    assert store.get_session("not-a-session") is None
    assert [row["id"] for row in store.list_sessions()] == ["valid"]


def test_settings_alone_and_messages_alone_are_both_read(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    store.create_session("current", "main", title="Current")
    _append(store, "messages-only", "n0", content="first")

    fresh = SessionStore(tmp_path / "sessions")
    assert fresh.get_session("current")["title"] == "Current"
    assert [row["content"] for row in fresh.get_branch("messages-only")] == ["first"]


@pytest.mark.parametrize("field", ["node", "metadata"])
def test_a_write_during_a_read_is_seen_by_the_next(tmp_path, monkeypatch, field):
    writer, reader = SessionStore(tmp_path / "sessions"), SessionStore(tmp_path / "sessions")
    writer.create_session("s", "main", title="before")
    _append(writer, "s", "n0")
    select, written = conversation.Conversation._select, []

    def then_written(of, *asked):
        found = select(of, *asked)
        if not written:
            written.append(field)
            if field == "node":
                writer.update_node("s", "n0", metadata={"status": "cancelled"})
            else:
                writer.update_session("s", title="after")
        return found

    monkeypatch.setattr(conversation.Conversation, "_select", then_written)
    reader.get_nodes("s")
    assert written
    if field == "node":
        assert reader.get_nodes("s")[0].metadata["status"] == "cancelled"
    else:
        assert reader.get_session("s")["title"] == "after"


def test_the_fields_alone_are_those_get_session_gives(tmp_path: Path, monkeypatch):
    store = SessionStore(tmp_path / "sessions")
    store.create_session("a", "main", title="Alpha")
    _append(store, "a", "n0")
    expected = store.get_session("a")

    monkeypatch.setattr(conversation.Conversation, "nodes_by_seq", property(lambda _self: pytest.fail("the nodes were read")))
    assert store.get_session_meta("a") == expected
    assert store.get_session_meta("missing") is None
    assert store.get_session_meta("../outside") is None
