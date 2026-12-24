"""A read mark reads up to a moment: what arrived later stays unread.

The marks go to a real store; the turn ends as a live one ends.
"""
from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from openprogram.interfaces.server.websocket_actions import session as actions
from openprogram.interfaces.server.websocket_actions.session import lifecycle
from openprogram.runtime.context.session_database import SessionDB
from openprogram.runtime.conversation.always_on import pending
from openprogram.runtime.conversation.turn_runtime.turn_writer import mark_session_finished, mark_session_unread
from openprogram.state.store.session import read_marks


@pytest.fixture
def store(tmp_path, monkeypatch):
    from openprogram.interfaces.server import server

    db = SessionDB(tmp_path / "projects")
    frames: list[dict] = []
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(server, "_ws_connections", [])
    monkeypatch.setattr(server, "_broadcast", lambda frame, **_kwargs: frames.append(json.loads(frame)))
    monkeypatch.setattr(pending.store, "load_reports", lambda _sid, _limit: [])
    for sid in ("s1", "s2"):
        db.create_session(sid, "main")
        db.append_message(sid, {"id": f"u-{sid}", "role": "user", "content": "hi", "timestamp": 0, "predecessor": None})
    return SimpleNamespace(db=db, frames=frames, connections=server._ws_connections)


def phone() -> SimpleNamespace:
    return SimpleNamespace(_focused_session_id=None)


def replied(store, sid: str = "s1") -> float:
    """A turn ends with nobody looking; the moment a client is told."""
    mark_session_finished(store.db, sid)
    data = store.frames[-1]["data"]
    assert data["unread"] is True
    return data["unread_at"]


def opened(client, sid, **fields) -> None:
    asyncio.run(actions.handle_mark_session_read(client, {"session_id": sid, **fields}))


def row(sid: str = "s1") -> dict:
    return next(item for item in actions.build_sessions_list() if item["id"] == sid)


def test_a_reply_after_the_given_time_stays_unread(store):
    first = replied(store)
    assert row()["unread_at"] == first
    second = replied(store)
    client = phone()
    told = len(store.frames)

    opened(client, "s1", read_up_to=first)
    assert (row()["unread"], row()["unread_at"]) == (True, second)
    assert client._focused_session_id == "s1" and len(store.frames) == told

    opened(client, "s1", read_up_to=second)
    assert row()["unread"] is False and "unread_at" not in row()
    assert store.frames[-1] == {"type": "session_updated", "data": {"id": "s1", "unread": False}}


def test_a_client_that_names_no_time_reads_everything_as_before(store):
    replied(store)
    opened(phone(), "s1")
    assert row()["unread"] is False


def test_a_conversation_marked_before_times_were_kept_is_cleared_by_any(store):
    store.db.update_session("s1", unread=True)
    opened(phone(), "s1", read_up_to=1.0)
    assert row()["unread"] is False


@pytest.mark.parametrize("value", [True, "1", float("nan"), {}])
def test_a_time_that_is_none_reads_nothing(store, value):
    replied(store)
    opened(phone(), "s1", read_up_to=value)
    assert row()["unread"] is True


def test_marks_that_waited_are_delivered_with_a_time_each_and_open_nothing(store):
    first, other = replied(store), replied(store, "s2")
    later = replied(store)
    client = phone()
    asyncio.run(actions.handle_mark_sessions_read(
        client, {"session_ids": ["s1", "s2"], "read_up_to": {"s1": first, "s2": other}}))
    assert (row()["unread_at"], row("s2")["unread"]) == (later, False)
    assert client._focused_session_id is None


def test_a_conversation_the_client_left_is_not_on_screen(store):
    client = phone()
    store.connections.append(client)
    opened(client, "s1")
    mark_session_finished(store.db, "s1")
    assert row()["unread"] is False
    opened(client, None)
    replied(store)
    assert row()["unread"] is True


def test_a_reply_that_ends_during_the_mark_is_not_lost(store, monkeypatch):
    """The comparison and the clearing are one step for the end of a turn."""
    first = replied(store)
    ending = threading.Thread(target=mark_session_finished, args=(store.db, "s1"))

    def compare(fields, up_to):
        ending.start()
        ending.join(0.2)
        assert ending.is_alive(), "the turn's end waits for the mark"
        return read_marks.read_by(fields, up_to)

    monkeypatch.setattr(lifecycle, "read_by", compare)
    opened(phone(), "s1", read_up_to=first)
    ending.join(10)
    assert row()["unread"] is True and row()["unread_at"] > first


def test_a_conversation_already_read_costs_no_write(store, monkeypatch):
    first = replied(store)
    opened(phone(), "s1", read_up_to=first)
    told = len(store.frames)
    monkeypatch.setattr(store.db, "clear_session_field", lambda *_args, **_kwargs: pytest.fail("opened the store"))
    for _ in range(3):
        opened(phone(), "s1", read_up_to=first)
    assert len(store.frames) == told


def test_news_after_the_time_stays_in_the_inbox(store, monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(pending.store, "load_reports", lambda _sid, _limit: [
        {"id": "old", "at": 10.0}, {"id": "new", "at": 30.0}])
    monkeypatch.setattr(pending.store, "update_report", lambda _sid, report, **_fields: seen.append(report))
    mark_session_unread(store.db, "s1")
    opened(phone(), "s1", read_up_to=20.0)
    assert seen == ["old"]


def test_marks_have_moments_of_their_own_when_the_clock_is_set_back(monkeypatch):
    monkeypatch.setattr(read_marks.time, "time", lambda: 5.0)
    moments = [read_marks.unread_fields()["unread_at"] for _ in range(3)]
    assert moments == sorted(set(moments))


def test_a_person_who_marks_a_conversation_unread_does_it_now(store):
    from openprogram.interfaces.server.websocket_actions.session.batch import batch_update_sessions

    first = replied(store)
    opened(phone(), "s1", read_up_to=first)
    asyncio.run(batch_update_sessions(["s1"], fields={"unread": True}))
    assert store.frames[-1]["data"]["patch"]["unread_at"] > first
    opened(phone(), "s1", read_up_to=first)
    assert row()["unread"] is True
