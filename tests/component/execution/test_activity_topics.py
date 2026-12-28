"""Sorting a conversation's messages into topics, and the chart's short steps."""
from __future__ import annotations

import json
import logging
import shutil
import threading
from types import SimpleNamespace

from openprogram.runtime.conversation import topics
from openprogram.runtime.conversation.topics import Ask, annotate_runs, read_book, sort_asks


def ask(number, text):
    return Ask(f"u{number}", text)


def answering(monkeypatch, *replies):
    """The model's answers in order; each call is recorded."""
    calls = []
    answers = list(replies)

    def model(book, previous, asks):
        calls.append((previous, [item.message_id for item in asks]))
        return answers.pop(0) if answers else None

    monkeypatch.setattr(topics, "_ask_model", model)
    return calls


def test_a_turn_leaves_a_large_history_for_the_chart_without_reading_its_text(tmp_path, monkeypatch):
    from openprogram.runtime.context import session_database
    from openprogram.runtime.execution.projections import activity_runs

    # The first turn in an older conversation must not start a backfill.
    sid = "old-history"
    ids = [f"u{i}" for i in range(topics._BATCH + 1)]
    reads, notices = [], []

    def read(message_id):
        reads.append(message_id)
        return SimpleNamespace(id=message_id, output=f"publish the release for {message_id}")

    index = SimpleNamespace(head_id="last", get=read)
    store = SimpleNamespace(read_index=lambda _sid, reader: reader(index), _session_dir=lambda _sid: tmp_path)
    monkeypatch.setattr(session_database, "default_db", lambda: store)
    monkeypatch.setattr(activity_runs, "branch_view", lambda *_: SimpleNamespace(asks=lambda: ids))
    monkeypatch.setattr(topics, "_runs_changed", notices.append)
    monkeypatch.setattr(topics, "_running", set())
    monkeypatch.setattr(topics, "_waiting_charts", set())
    monkeypatch.setattr(topics, "_retry_at", {})
    calls = answering(monkeypatch, ["Deploy"] * topics._BATCH, ["Review"], ["Fix"])

    def finish_turn():
        started = []

        def thread(target, args, **_):
            return SimpleNamespace(start=lambda: started.append(lambda: target(*args)))

        with monkeypatch.context() as patch:
            patch.setattr(topics, "threading", SimpleNamespace(Thread=thread))
            topics.sort_after_turn(sid)
        assert len(started) == 1
        started[0]()

    finish_turn()
    assert reads == [] and calls == []
    assert sid not in topics._running and sid not in topics._retry_at
    assert notices == []  # nothing changed and no chart was waiting
    assert not (tmp_path / topics.TOPICS_FILE).exists()

    # A chart opened while the automatic pass is checking the branch must
    # learn that it can now request the backfill.
    def open_during_check(session_id, reader):
        assert annotate_runs(session_id, tmp_path, [], ids)
        return reader(index)

    with monkeypatch.context() as patch:
        patch.setattr(store, "read_index", open_during_check)
        finish_turn()
    assert notices == [sid]
    assert sid not in topics._waiting_charts
    assert reads == [] and calls == []

    # Opening the chart starts the whole backfill immediately, in order.
    with monkeypatch.context() as patch:
        patch.setattr(topics, "_start", topics._running.add)
        assert annotate_runs(sid, tmp_path, [], ids)
    topics._sort_session(sid)
    assert reads == ids
    assert calls == [(None, ids[:-1]), ("Deploy", ids[-1:])]
    assert not annotate_runs(sid, tmp_path, [], ids)

    # Once caught up, only the new text is needed, with the previous topic.
    reads.clear()
    ids.append("new")
    finish_turn()
    assert reads == ["new"]
    assert calls[-1] == ("Review", ["new"])
    assert set(read_book(tmp_path).messages) == set(ids)


def test_a_topic_that_returns_keeps_its_identity(tmp_path, monkeypatch):
    asks = [ask(1, "deploy the service"), ask(2, "make the figure bigger"), ask(3, "deploy it again")]
    answering(monkeypatch, ["Deployment", "Figures", "deployment"])
    assert sort_asks(tmp_path, asks) is True
    book = read_book(tmp_path)
    assert [topic["title"] for topic in book.topics] == ["Deployment", "Figures"]
    assert book.messages["u1"] == book.messages["u3"] != book.messages["u2"]


def test_a_short_reply_stays_with_the_message_before_it_and_costs_no_call(tmp_path, monkeypatch):
    calls = answering(monkeypatch, ["Deployment"])
    assert sort_asks(tmp_path, [ask(1, "deploy the service")]) is True
    assert sort_asks(tmp_path, [ask(1, "deploy the service"), ask(2, "好的")]) is True
    assert len(calls) == 1
    book = read_book(tmp_path)
    assert book.messages["u2"] == book.messages["u1"]


def test_a_chat_that_opens_with_small_talk_still_gets_a_topic(tmp_path, monkeypatch):
    calls = answering(monkeypatch, ["Greeting"])
    assert sort_asks(tmp_path, [ask(1, "hi")]) is True
    assert calls == [(None, ["u1"])]


def test_a_failed_call_leaves_messages_unsorted_for_the_next_pass(tmp_path, monkeypatch):
    answering(monkeypatch, None)
    assert sort_asks(tmp_path, [ask(1, "deploy the service")]) is False
    assert read_book(tmp_path).messages == {}
    calls = answering(monkeypatch, ["Deployment"])
    assert sort_asks(tmp_path, [ask(1, "deploy the service")]) is True
    assert len(calls) == 1


def test_a_backfill_goes_in_batches_and_passes_the_topic_before_each(tmp_path, monkeypatch):
    asks = [ask(number, f"message number {number}") for number in range(45)]
    calls = answering(monkeypatch, ["One"] * 40, ["Two"] * 5)
    assert sort_asks(tmp_path, asks) is True
    assert [len(batch) for _, batch in calls] == [40, 5]
    assert calls[1][0] == "One"


def test_a_damaged_file_reads_as_nothing_sorted(tmp_path):
    (tmp_path / topics.TOPICS_FILE).write_text("{not json", encoding="utf-8")
    assert read_book(tmp_path).messages == {}


def test_runs_get_their_topic_and_order_and_unsorted_ones_none(tmp_path):
    (tmp_path / topics.TOPICS_FILE).write_text(json.dumps({
        "topics": [{"id": "t1", "title": "A"}, {"id": "t2", "title": "B"}], "messages": {"u1": "t2"},
    }), encoding="utf-8")
    runs = [{"user_message_id": "u1"}, {"user_message_id": "other"}, {"user_message_id": None}]
    assert annotate_runs("done", tmp_path, runs, ["u1"]) is False
    assert (runs[0]["topic_id"], runs[0]["topic_title"], runs[0]["topic_order"]) == ("t2", "B", 1)
    assert runs[1]["topic_id"] is None and runs[2]["topic_title"] is None


def test_opening_a_chart_starts_one_backfill_and_a_failure_waits(tmp_path, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def stuck(session_id, after_turn):
        assert not after_turn
        started.set()
        release.wait(5)
        with topics._lock:
            topics._running.discard(session_id)
            topics._retry_at[session_id] = topics.time.monotonic() + 600

    monkeypatch.setattr(topics, "_sort_session", stuck)
    monkeypatch.setattr(topics, "_waiting_charts", set())
    asks = ["u1"]
    assert annotate_runs("backfill", tmp_path, [], asks) is True
    assert started.wait(5)
    assert annotate_runs("backfill", tmp_path, [], asks) is True
    release.set()
    for _ in range(500):
        with topics._lock:
            if "backfill" not in topics._running:
                break
        topics.time.sleep(0.01)
    assert annotate_runs("backfill", tmp_path, [], asks) is False
    topics._retry_at.pop("backfill", None)


def test_a_finished_pass_is_not_restarted_by_the_read_its_own_notice_causes(tmp_path, monkeypatch):
    """A pass that ends with a message it could not see must not start again on the
    chart read its change notice brings, or the two wake each other forever."""
    from openprogram.runtime.context import session_database

    class _NoIndex:
        def read_index(self, session_id, read):
            return None

        def _session_dir(self, session_id):
            return tmp_path

    monkeypatch.setattr(session_database, "default_db", lambda: _NoIndex())
    monkeypatch.setattr(topics, "_runs_changed", lambda session_id: None)
    with topics._lock:
        topics._running.add("unseen")
    topics._sort_session("unseen")
    try:
        assert annotate_runs("unseen", tmp_path, [], ["u1"]) is False
        with topics._lock:
            assert "unseen" not in topics._running
    finally:
        topics._retry_at.pop("unseen", None)


def test_missing_session_dir_before_sort_skips_model_and_leaves_no_state(tmp_path, monkeypatch, caplog):
    from openprogram.runtime.context import session_database

    sid = "self-update-check-missing"
    missing_dir = tmp_path / sid
    notices, index_reads = [], []
    store = SimpleNamespace(
        read_index=lambda _sid, _reader: index_reads.append(_sid),
        _session_dir=lambda _sid: missing_dir,
    )
    monkeypatch.setattr(session_database, "default_db", lambda: store)
    monkeypatch.setattr(topics, "_runs_changed", notices.append)
    monkeypatch.setattr(topics, "_running", {sid})
    monkeypatch.setattr(topics, "_waiting_charts", {sid})
    monkeypatch.setattr(topics, "_retry_at", {sid: topics.time.monotonic() + 600})
    cached_path = missing_dir / topics.TOPICS_FILE
    monkeypatch.setattr(topics, "_books", topics.OrderedDict([(cached_path, ((1, 1, 1), topics.TopicBook()))]))
    calls = answering(monkeypatch, ["Update check"])

    with caplog.at_level(logging.DEBUG, logger=topics._log.name):
        topics._sort_session(sid, after_turn=True)

    assert calls == []
    assert index_reads == []
    assert notices == []
    assert sid not in topics._running
    assert sid not in topics._waiting_charts
    assert sid not in topics._retry_at
    assert cached_path not in topics._books
    assert [r for r in caplog.records if r.levelno >= logging.INFO] == []
    assert any(r.levelno == logging.DEBUG for r in caplog.records)

    written = []
    assert sort_asks(missing_dir, [ask(1, "check updates")], on_written=lambda: written.append(1)) is False
    assert calls == []
    assert written == []


def test_session_deleted_mid_sort_while_model_runs_cleans_up_without_warning(tmp_path, monkeypatch, caplog):
    from openprogram.runtime.context import session_database
    from openprogram.runtime.execution.projections import activity_runs

    sid = "self-update-check-mid-sort"
    session_dir = tmp_path / sid
    session_dir.mkdir()
    (session_dir / topics.TOPICS_FILE).write_text(json.dumps({
        "topics": [{"id": "t1", "title": "Init"}], "messages": {"u0": "t1"},
    }), encoding="utf-8")
    monkeypatch.setattr(topics, "_books", topics.OrderedDict())
    assert topics._book_as_stored(session_dir).messages == {"u0": "t1"}
    cached_path = session_dir / topics.TOPICS_FILE
    assert cached_path in topics._books

    msgs = {"u0": "initial prompt", "u1": "check for updates now"}
    index = SimpleNamespace(
        head_id="last",
        get=lambda mid: SimpleNamespace(id=mid, output=msgs[mid]),
    )
    store = SimpleNamespace(
        read_index=lambda _sid, reader: reader(index),
        _session_dir=lambda _sid: session_dir,
    )
    notices = []
    monkeypatch.setattr(session_database, "default_db", lambda: store)
    monkeypatch.setattr(activity_runs, "branch_view", lambda *_: SimpleNamespace(asks=lambda: ["u0", "u1"]))
    monkeypatch.setattr(topics, "_runs_changed", notices.append)
    monkeypatch.setattr(topics, "_running", {sid})
    monkeypatch.setattr(topics, "_waiting_charts", {sid})
    monkeypatch.setattr(topics, "_retry_at", {})

    model_calls = []

    def delete_during_model(book, previous, asks):
        model_calls.append([item.message_id for item in asks])
        shutil.rmtree(session_dir)
        return ["Update check"] * len(asks)

    monkeypatch.setattr(topics, "_ask_model", delete_during_model)

    with caplog.at_level(logging.DEBUG, logger=topics._log.name):
        topics._sort_session(sid, after_turn=True)

    assert model_calls == [["u1"]]
    assert not session_dir.exists()
    assert notices == []
    assert sid not in topics._running
    assert sid not in topics._waiting_charts
    assert sid not in topics._retry_at
    assert cached_path not in topics._books
    assert [r for r in caplog.records if r.levelno >= logging.INFO] == []
    assert any(r.levelno == logging.DEBUG for r in caplog.records)


def test_session_deleted_during_write_book_replace_file_is_handled_cleanly(tmp_path, monkeypatch, caplog):
    from openprogram.runtime.context import session_database
    from openprogram.runtime.execution.projections import activity_runs

    sid = "self-update-check-mid-write"
    session_dir = tmp_path / sid
    session_dir.mkdir()
    (session_dir / topics.TOPICS_FILE).write_text(json.dumps({
        "topics": [{"id": "t1", "title": "Init"}], "messages": {"u0": "t1"},
    }), encoding="utf-8")
    monkeypatch.setattr(topics, "_books", topics.OrderedDict())
    assert topics._book_as_stored(session_dir).messages == {"u0": "t1"}
    cached_path = session_dir / topics.TOPICS_FILE

    index = SimpleNamespace(
        head_id="last",
        get=lambda mid: SimpleNamespace(id=mid, output="check updates"),
    )
    store = SimpleNamespace(
        read_index=lambda _sid, reader: reader(index),
        _session_dir=lambda _sid: session_dir,
    )
    notices = []
    monkeypatch.setattr(session_database, "default_db", lambda: store)
    monkeypatch.setattr(activity_runs, "branch_view", lambda *_: SimpleNamespace(asks=lambda: ["u0", "u1"]))
    monkeypatch.setattr(topics, "_runs_changed", notices.append)
    monkeypatch.setattr(topics, "_running", {sid})
    monkeypatch.setattr(topics, "_waiting_charts", set())
    monkeypatch.setattr(topics, "_retry_at", {})
    answering(monkeypatch, ["Update check"])

    real_replace = topics.replace_file

    def delete_before_replace(source, target):
        shutil.rmtree(session_dir)
        return real_replace(source, target)

    monkeypatch.setattr(topics, "replace_file", delete_before_replace)

    with caplog.at_level(logging.DEBUG, logger=topics._log.name):
        topics._sort_session(sid)

    assert not session_dir.exists()
    assert notices == []
    assert sid not in topics._running
    assert sid not in topics._retry_at
    assert cached_path not in topics._books
    assert [r for r in caplog.records if r.levelno >= logging.INFO] == []
    assert any(r.levelno == logging.DEBUG for r in caplog.records)


def test_expired_retry_deadlines_are_pruned_and_bounded(tmp_path, monkeypatch):
    from openprogram.runtime.context import session_database

    now = [1000.0]
    monkeypatch.setattr(topics.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(topics, "_running", set())
    monkeypatch.setattr(topics, "_waiting_charts", set())
    monkeypatch.setattr(topics, "_retry_at", {
        "expired-past": 900.0,
        "expired-now": 1000.0,
        "still-waiting": 1500.0,
    })

    # Checking a session under backoff still suppresses retry AND prunes expired entries.
    assert annotate_runs("still-waiting", tmp_path, [], ["u1"]) is False
    assert topics._retry_at == {"still-waiting": 1500.0}

    # Once time advances past the deadline, finishing another session prunes it.
    now[0] = 1500.0
    store = SimpleNamespace(read_index=lambda _sid, _reader: None, _session_dir=lambda _sid: tmp_path)
    monkeypatch.setattr(session_database, "default_db", lambda: store)
    monkeypatch.setattr(topics, "_runs_changed", lambda _sid: None)
    topics._running.add("active-1")
    topics._sort_session("active-1")
    assert topics._retry_at == {"active-1": 1500.0 + topics._RETRY_AFTER_SECONDS}

    # Even with many unexpired entries, the table stays bounded by dropping the soonest deadlines.
    monkeypatch.setattr(topics, "_RETRY_ENTRIES_KEPT", 3)
    topics._retry_at.update({"keep-a": 1600.0, "keep-b": 1700.0, "keep-c": 1800.0})
    now[0] = 1550.0
    topics._running.add("active-2")
    topics._sort_session("active-2")
    assert len(topics._retry_at) == 3
    assert set(topics._retry_at) == {"keep-c", "active-1", "active-2"}
