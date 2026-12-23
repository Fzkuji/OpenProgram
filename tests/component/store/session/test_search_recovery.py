"""The session store, CLI and history search share one index that is made again from the logs."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from openprogram.runtime.context.session_database import SessionDB
from openprogram.state.store.session.reading import index_refresh, search_index


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(search_index, "_WRITE_WAIT_SECONDS", 0.05)
    with closing(SessionDB(tmp_path / "chats")) as store, closing(store.get_search_index()):
        yield store


def _append(db, sid, mid, text, *, ts=1, pred=None, **fields):
    db.append_message(sid, {
        "id": mid, "role": "user", "content": text, "timestamp": ts,
        "predecessor": pred, **fields,
    })


def _ids(rows):
    return [(row["session_id"], row["id"]) for row in rows]


def test_initial_exclusive_lock_keeps_one_searchable_index_until_recovery(db, monkeypatch):
    index = db.get_search_index()
    db.create_session("a", "main")
    db.create_session("b", "main")
    _append(db, "a", "m", "转录匹配", ts=2)
    _append(db, "b", "m", "转录匹配")
    with closing(sqlite3.connect(index.db_path)) as writer:
        writer.execute("CREATE TABLE sentinel(value INTEGER)")
        writer.execute("BEGIN EXCLUSIVE")
        expected = [("a", "m"), ("b", "m")]
        assert _ids(db.search_messages("转录")) == expected
        assert index.db_path.is_file()
        # Repeated reads under the same lock must not rebuild all sessions.
        with monkeypatch.context() as patch:
            patch.setattr(db, "get_messages", lambda *a, **kw: pytest.fail("reloaded warm history"))
            assert _ids(db.search_messages("转录", limit=1, offset=1)) == expected[1:]
        db.delete_session("a")
        _append(db, "b", "new", "转录匹配", ts=3, pred="m")
        expected = [("b", "new"), ("b", "m")]
        assert _ids(db.search_messages("转录")) == expected
        writer.rollback()
    assert _ids(db.search_messages("转录")) == expected
    index.close()
    db.close()
    with closing(sqlite3.connect(index.db_path)) as reader:
        assert reader.execute("SELECT * FROM sentinel").fetchall() == []
        assert reader.execute("SELECT session_id,message_id FROM messages_meta ORDER BY timestamp DESC").fetchall() == expected
        assert reader.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    with closing(SessionDB(db.root_path)) as restarted, closing(restarted.get_search_index()):
        assert _ids(restarted.search_messages("转录")) == expected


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
    from openprogram.state.store.session.files.session_log import SessionLog

    db.create_session("s", "main")
    _append(db, "s", "r", "旧内容", role="assistant")
    check_surfaces("旧内容", ["r"])
    log = SessionLog(db._session_dir("s"))
    log.patch_node("r", {"output": "转录"}, {"extra": json.dumps({
        "blocks": [{"type": "text", "text": "转录"}], "stream_seq": 1,
    })})
    log.stream_node("r", {"text": [0, "核验"], "output_tail": "核验", "stream_seq": 2}, quiet=True)
    assert db.get_messages("s")[0]["content"] == "转录核验"
    check_surfaces("转录核验", ["r"])
    check_surfaces("旧内容", [])


def test_updates_made_while_the_index_was_locked_replace_stale_hits_after_it(db, check_surfaces):
    db.create_session("s", "main")
    _append(db, "s", "old", "needle removed", ts=3)
    assert _ids(db.search_messages("needle")) == [("s", "old")]
    index = db.get_search_index()
    index._connect().execute("PRAGMA busy_timeout=1")
    with closing(sqlite3.connect(index.db_path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        db.delete_nodes("s", ["old"])
        _append(db, "s", "new", "needle current", ts=2)
        _append(db, "s", "hidden", "needle internal", pred="new", display="runtime")
        check_surfaces("needle", ["old"])  # As it was indexed, and at once.
        writer.rollback()
    check_surfaces("needle", ["new"])
    assert db.search_messages("removed") == []
    with closing(sqlite3.connect(index.db_path)) as reader:
        assert reader.execute("SELECT message_id FROM messages_meta").fetchall() == [("new",)]


def test_busy_delete_does_not_mask_other_sessions_or_survive_recovery(db):
    for sid in ("keep", "drop"):
        db.create_session(sid, "main")
        _append(db, sid, "m", "needle")
    assert len(db.search_messages("needle")) == 2
    index = db.get_search_index()
    index._connect().execute("PRAGMA busy_timeout=1")
    with closing(sqlite3.connect(index.db_path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        db.delete_session("drop")
        assert _ids(db.search_messages("needle")) == [("keep", "m")]
        assert db.search_messages("needle", session_id="drop") == []
        writer.rollback()
    assert _ids(db.search_messages("needle")) == [("keep", "m")]
    with closing(sqlite3.connect(index.db_path)) as reader:
        assert reader.execute("SELECT session_id FROM indexed_sessions").fetchall() == [("keep",)]


@pytest.mark.parametrize("size", [12, 120])
def test_paginated_history_during_backfill_and_targeted_warm_reads(db, monkeypatch, size):
    expected = [(f"s{i:03d}", "same") for i in range(size)]
    for sid, mid in reversed(expected):
        db.create_session(sid, "main")
        _append(db, sid, mid, "共同词 needle")
    db.close()
    with closing(SessionDB(db.root_path)) as reader, closing(reader.get_search_index()):
        # Every message has the same time, so only the ids decide the order.
        page = 11
        assert _ids(reader.search_messages(r"共同. needle", limit=size)) == expected
        assert not reader._sessions
        actual = []
        for offset in range(0, size, page):
            actual.extend(_ids(reader.search_messages("共同词", limit=page, offset=offset)))
        assert actual == expected
        assert not reader._sessions
        monkeypatch.setattr(reader, "get_messages", lambda *a, **kw: pytest.fail("reloaded history"))
        assert _ids(reader.search_messages("共同词", session_id=expected[-1][0])) == expected[-1:]


def test_agent_filter_applies_before_result_limit(db):
    db.create_session("target", "target-agent")
    _append(db, "target", "old", "needle")
    db.create_session("noise", "other-agent")
    for i in range(251):
        _append(db, "noise", f"n{i}", "needle", ts=i+2, pred=f"n{i-1}" if i else None)
    assert _ids(db.search_messages("needle", agent_id="target-agent", limit=1)) == [("target", "old")]


def test_one_conversation_searched_reads_no_other(db, monkeypatch):
    for sid, agent in (("other", "outside"), ("a", "wanted"), ("b", "wanted")):
        db.create_session(sid, agent)
        _append(db, sid, "hit", "needle")
    loaded = []
    get_messages = db.get_messages

    def tracked(sid, **options):
        loaded.append(sid)
        return get_messages(sid, **options)

    monkeypatch.setattr(db, "get_messages", tracked)
    assert _ids(db.search_messages("needle", session_id="other")) == [("other", "hit")]
    assert loaded == ["other"]
    assert _ids(db.search_messages("needle", agent_id="wanted")) == [("a", "hit"), ("b", "hit")]
    assert db.search_messages("needle", agent_id="absent") == []


def test_ready_wal_reader_opens_while_another_connection_is_writing(db, monkeypatch):
    db.create_session("s", "main")
    _append(db, "s", "m", "needle")
    assert _ids(db.search_messages("needle")) == [("s", "m")]
    db.close()
    with closing(sqlite3.connect(db.get_search_index().db_path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with closing(SessionDB(db.root_path)) as reader, closing(reader.get_search_index()):
            monkeypatch.setattr(reader, "get_messages", lambda *a, **kw: pytest.fail("rebuilt ready WAL"))
            assert _ids(reader.search_messages("needle")) == [("s", "m")]
        writer.rollback()


def test_simultaneous_backfill_and_search_keep_both_sessions_across_reopen(db):
    for sid in ("a", "b"):
        db.create_session(sid, "main")
        _append(db, sid, "m", "needle")
    index = db.get_search_index()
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
        with closing(sqlite3.connect(index.db_path)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            read_and_backfill(pool)
            writer.rollback()
        read_and_backfill(pool)
    index.close()
    assert _ids(db.search_messages("needle")) == expected
    with closing(sqlite3.connect(index.db_path)) as reader:
        assert reader.execute("SELECT COUNT(*) FROM messages_meta").fetchone() == (2,)


def test_incomplete_derived_tables_rebuild_from_logs(db):
    db.create_session("s", "main")
    _append(db, "s", "m", "needle")
    assert _ids(db.search_messages("needle")) == [("s", "m")]
    index = db.get_search_index()
    index.close()
    with closing(sqlite3.connect(index.db_path)) as writer:
        writer.execute("DROP TABLE messages_meta")
        writer.execute("DROP TABLE messages_fts")
        writer.commit()
    assert _ids(db.search_messages("needle")) == [("s", "m")]
    assert _ids(db.search_messages("needle")) == [("s", "m")]


def test_two_initializers_cannot_discard_each_others_completed_work(db, monkeypatch):
    for sid in ("a", "b"):
        db.create_session(sid, "main")
        _append(db, sid, "m", "needle")
    db.close()
    path = db.get_search_index().db_path
    connect = sqlite3.connect
    peer_hits = []

    with closing(SessionDB(db.root_path)) as peer, closing(peer.get_search_index()):
        # Let the other process finish after our first schema check and
        # immediately before our writer transaction obtains the database lock.
        def complete_peer(sql):
            if sql.strip().startswith("BEGIN IMMEDIATE") and not peer_hits:
                peer_hits.extend(_ids(peer.search_messages("needle", session_id="a")))

        def observe_open(name, *args, **kwargs):
            connection = connect(name, *args, **kwargs)
            if str(name) == str(path):
                monkeypatch.setattr(sqlite3, "connect", connect)
                connection.set_trace_callback(complete_peer)
            return connection

        monkeypatch.setattr(sqlite3, "connect", observe_open)
        assert _ids(db.search_messages("needle", session_id="b")) == [("b", "m")]
        assert peer_hits == [("a", "m")]
    with closing(connect(path)) as reader:
        assert reader.execute("SELECT session_id FROM messages_meta ORDER BY session_id").fetchall() == [("a",), ("b",)]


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
