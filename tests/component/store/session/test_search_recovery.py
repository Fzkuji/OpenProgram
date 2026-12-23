"""The session store, CLI and history search share one index that is made again from the records."""
from __future__ import annotations

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event, Thread

import pytest

from openprogram.runtime.context.session_database import SessionDB
from openprogram.state.store.record import close_all
from openprogram.state.store.session.reading import index_refresh


@pytest.fixture
def db(tmp_path):
    return SessionDB(tmp_path / "chats")


def _append(db, sid, mid, text, *, ts=1, pred=None, **fields):
    db.append_message(sid, {
        "id": mid, "role": "user", "content": text, "timestamp": ts,
        "predecessor": pred, **fields,
    })


def _ids(rows):
    return [(row["session_id"], row["id"]) for row in rows]


@pytest.fixture
def check_surfaces(db, monkeypatch):
    from openprogram.interfaces.cli.commands.conversations import sessions
    from openprogram.interfaces.server.websocket_actions.session import listing, search as handlers

    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(listing, "_project_names", lambda: lambda sid: "Test")
    payloads = []
    monkeypatch.setattr(sessions, "emit_json", payloads.append)

    class Socket:
        async def send_text(self, text):
            payloads.append(json.loads(text)["data"])

    def check(query, ids, *, global_ids=None):
        assert sessions._cmd_session_search(query, session_id="s", as_json=True) == 0
        assert _ids(payloads.pop()["message_matches"]) == [("s", mid) for mid in ids]
        expected = ids if global_ids is None else global_ids
        asyncio.run(handlers.handle_search_messages(Socket(), {"query": query, "limit": max(1, len(expected))}))
        data = payloads.pop()
        assert [row["message_id"] for row in data["results"]] == expected
        assert not data["has_more"]

    return check


def test_streamed_and_replaced_output_is_searchable_in_both_surfaces(db, check_surfaces):
    db.create_session("s", "main")
    _append(db, "s", "r", "旧内容", role="assistant")
    check_surfaces("旧内容", ["r"])
    db.update_node("s", "r", output="转录", metadata={"status": "running", "extra": json.dumps({
        "blocks": [{"type": "text", "text": "转录"}], "stream_seq": 1,
    })})
    db.update_stream_progress("s", "r", change={"text": [0, "核验"], "output_tail": "核验", "stream_seq": 2}, quiet=True)
    db.update_node("s", "r", metadata={"status": "completed"})
    assert db.get_messages("s")[0]["content"] == "转录核验"
    check_surfaces("转录核验", ["r"])
    check_surfaces("旧内容", [])


def test_a_search_answers_at_once_while_the_index_is_locked_and_is_current_after_it(db, check_surfaces):
    for sid in ("s", "drop"):
        db.create_session(sid, "main")
    _append(db, "s", "old", "needle removed", ts=3)
    _append(db, "drop", "m", "needle")
    assert _ids(db.search_messages("needle")) == [("s", "old"), ("drop", "m")]
    held, release = Event(), Event()

    def hold():
        with db.get_search_index().write(False):
            held.set()
            assert release.wait(60)

    writer = Thread(target=hold)
    writer.start()
    try:
        assert held.wait(10)
        db.delete_nodes("s", ["old"])
        db.delete_session("drop")
        _append(db, "s", "new", "needle current", ts=2)
        _append(db, "s", "hidden", "needle internal", pred="new", display="runtime")
        started = time.monotonic()
        db.search_messages("needle")
        assert time.monotonic() - started < 5
    finally:
        release.set()
        writer.join(10)
    check_surfaces("needle", ["new"])
    assert db.search_messages("removed") == [] and db.search_messages("needle", session_id="drop") == []


@pytest.mark.parametrize("size", [12, 120])
def test_paginated_history_during_backfill(db, size):
    expected = [(f"s{i:03d}", "same") for i in range(size)]
    for sid, mid in reversed(expected):
        db.create_session(sid, "main")
        _append(db, sid, mid, "共同词 needle")
    reader = SessionDB(db.root_path)
    # Every message has the same time, so only the ids decide the order.
    page = 11
    assert _ids(reader.search_messages(r"共同. needle", limit=size)) == expected
    actual = []
    for offset in range(0, size, page):
        actual.extend(_ids(reader.search_messages("共同词", limit=page, offset=offset)))
    assert actual == expected
    assert _ids(reader.search_messages("共同词", session_id=expected[-1][0])) == expected[-1:]


def test_agent_filter_applies_before_result_limit(db):
    db.create_session("target", "target-agent")
    _append(db, "target", "old", "needle")
    db.create_session("noise", "other-agent")
    for i in range(251):
        _append(db, "noise", f"n{i}", "needle", ts=i+2, pred=f"n{i-1}" if i else None)
    assert _ids(db.search_messages("needle", agent_id="target-agent", limit=1)) == [("target", "old")]


def test_a_search_of_an_agent_finds_its_conversations_only(db):
    for sid, agent in (("other", "outside"), ("a", "wanted"), ("b", "wanted")):
        db.create_session(sid, agent)
        _append(db, sid, "hit", "needle")
    assert _ids(db.search_messages("needle", session_id="other")) == [("other", "hit")]
    assert _ids(db.search_messages("needle", agent_id="wanted")) == [("a", "hit"), ("b", "hit")]
    assert db.search_messages("needle", agent_id="absent") == []


def test_simultaneous_backfill_and_search_keep_both_sessions_across_reopen(db):
    for sid in ("a", "b"):
        db.create_session(sid, "main")
        _append(db, sid, "m", "needle")
    expected = [("a", "m"), ("b", "m")]

    def read_and_backfill(pool):
        barrier = Barrier(2, timeout=10)

        def read():
            barrier.wait()
            return _ids(db.search_messages("needle"))

        def backfill():
            barrier.wait()
            return index_refresh.refresh(db, ["a", "b"], seconds=0)

        query = pool.submit(read)
        maintenance = pool.submit(backfill)
        assert query.result(timeout=10) == expected
        assert maintenance.result(timeout=10)["unread"] == {}

    with ThreadPoolExecutor(max_workers=2) as pool:
        read_and_backfill(pool)
    close_all()
    assert _ids(SessionDB(db.root_path).search_messages("needle")) == expected


@pytest.mark.parametrize("lost", ["the file", "damaged"])
def test_a_lost_index_is_made_again_from_the_records(db, lost):
    db.create_session("s", "main")
    _append(db, "s", "m", "needle")
    assert _ids(db.search_messages("needle")) == [("s", "m")]
    file = Path(db.get_search_index().path)
    close_all()
    if lost == "the file":
        for path in file.parent.glob("search.sqlite*"):
            path.unlink()
    else:
        file.write_bytes(b"\0" * 8192)
    again = SessionDB(db.root_path)
    assert _ids(again.search_messages("needle")) == [("s", "m")]


@pytest.mark.parametrize("prefixes", ["except_oldest", "only_oldest", "none"])
def test_prefix_priority_and_offsets_are_stable_during_backfill(db, monkeypatch, prefixes):
    from openprogram.interfaces.server.websocket_actions.session import listing, search as handlers

    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(listing, "_project_names", lambda: lambda sid: "Test")
    ids = [f"s{i:03d}" for i in range(41)]
    exact = ids[1:] if prefixes == "except_oldest" else ids[:1] if prefixes == "only_oldest" else []
    for sid in ids:
        db.create_session(sid, "main")
        _append(db, sid, sid, "needle" if sid in exact else "hayneedle")
    pages = []

    class Socket:
        async def send_text(self, text):
            pages.append([r["session_id"] for r in json.loads(text)["data"]["results"]])

    offsets = [0, 1, 2, 0]
    for offset in offsets:
        asyncio.run(handlers.handle_search_messages(Socket(), {"query": "needle", "limit": 1, "offset": offset}))
    matches = exact or ids
    assert pages == [matches[offset:offset+1] for offset in offsets]
