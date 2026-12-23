"""Opening a conversation reads its stored context count; it never counts the conversation.

The writer (a turn ending, the graph moving) counts and stores the count for
the head it counted at; a read at that head counts nothing, and a read whose
head continued the same chain counts only what was added since.
"""
from __future__ import annotations

import pytest

from openprogram.runtime.context.token_accounting import context_record, session_stats, tokens
from openprogram.state.store.session.session_store import SessionStore

SESSION = "counted"


@pytest.fixture
def store(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    store.create_session(SESSION, "main")
    previous = None
    for index in range(100):
        store.append_message(SESSION, {"id": f"u{index}", "role": "user",
                                       "content": f"question {index}", "predecessor": previous})
        store.append_message(SESSION, {"id": f"a{index}", "role": "assistant",
                                       "content": f"answer {index} " * 20, "predecessor": f"u{index}"})
        previous = f"a{index}"
    yield store
    store.close()


def _breakdown(used=5_000):
    return {"messages": used - 1_000, "system_prompt": 1_000, "input_used": used,
            "context_window": 200_000, "input_used_pct": used / 200_000,
            "messages_detail": {"groups": [], "top": []}}


@pytest.fixture
def counting(monkeypatch):
    """Every count of the conversation, by message; a whole-branch count fails the test."""
    counted = []
    real = tokens.estimate_message_tokens

    def count(message):
        counted.append(message.get("id"))
        return real(message)

    def whole(*_args, **_kwargs):
        raise AssertionError("the whole conversation was counted on a read")

    monkeypatch.setattr(tokens, "estimate_message_tokens", count)
    monkeypatch.setattr(session_stats, "compute_breakdown", whole)
    monkeypatch.setattr(session_stats, "_compute_breakdown", whole)
    return counted


def test_a_read_at_the_stored_head_counts_nothing(store, counting):
    context_record.write(SESSION, "a99", _breakdown(), db=store)
    found = context_record.at_head(SESSION, "a99", db=store)
    assert found["input_used"] == 5_000 and found["head_id"] == "a99"
    assert counting == []


def test_a_read_after_new_messages_counts_only_those(store, counting):
    context_record.write(SESSION, "a97", _breakdown(), db=store)
    found = context_record.at_head(SESSION, "a99", db=store)
    assert counting == ["u98", "a98", "u99", "a99"]
    assert found["counted_since"] == 4
    assert found["input_used"] > 5_000
    assert found["messages"] - 4_000 == found["input_used"] - 5_000


def test_a_long_gap_or_another_chain_is_not_counted_on_a_read(store, counting):
    context_record.write(SESSION, "a0", _breakdown(), db=store)
    assert context_record.at_head(SESSION, "a99", db=store) is None
    context_record.write(SESSION, "elsewhere", _breakdown(), db=store)
    assert context_record.at_head(SESSION, "a99", db=store) is None
    assert len(counting) <= context_record.SINCE_LIMIT


def test_the_walk_stops_at_its_limit(store):
    assert store.get_branch_since(SESSION, "a0", "a99", limit=10) is None
    assert [m["id"] for m in store.get_branch_since(SESSION, "a98", "a99")] == ["u99", "a99"]
    assert store.get_branch_since(SESSION, "a99", "a99") == []


def test_opening_a_conversation_with_a_stored_count_reads_it(store, counting):
    from openprogram.interfaces.server import server as srv
    from openprogram.interfaces.server.websocket_actions.session.load import _context_stats_for_load

    context_record.write(SESSION, "a99", _breakdown(), db=store)
    conv = {"id": SESSION, "head_id": "a99"}
    srv._sessions[SESSION] = conv
    try:
        stats, refresh = _context_stats_for_load(conv, "a99")
    finally:
        srv._sessions.pop(SESSION, None)
    assert refresh is False
    assert stats["total_used"] == 5_000
    assert "breakdown" not in stats and conv["_last_context_breakdown"]["input_used"] == 5_000
    assert counting == []


def test_opening_one_without_a_stored_count_counts_after_the_load(store, counting):
    from openprogram.interfaces.server import server as _server  # noqa: F401 - imported before its actions
    from openprogram.interfaces.server.websocket_actions.session.load import _context_stats_for_load

    _stats, refresh = _context_stats_for_load({"id": SESSION, "head_id": "a99"}, "a99")
    assert refresh is True


def test_the_writer_stores_the_count_for_the_head_it_counted(store, monkeypatch):
    from openprogram.interfaces.server import server as _server  # noqa: F401 - imported before its parts
    from openprogram.interfaces.server.server_runtime import context_stats

    seen = []

    def build_stats(session_id, *, head_id=None, **_kwargs):
        seen.append(head_id)
        return {"window": 200_000, "total_used": 5_000, "basis": "estimated", "estimated": 5_000,
                "_breakdown": _breakdown()}

    monkeypatch.setattr(session_stats, "build_stats", build_stats)
    context_stats._build_context_occupancy(SESSION, {"id": SESSION}, window=200_000)
    assert context_record.read(SESSION, db=store) is None  # a read does not store
    context_stats._build_context_occupancy(SESSION, {"id": SESSION}, window=200_000, store=True)
    record = context_record.read(SESSION, db=store)
    assert seen[-1] == "a99"
    assert record["context_head_id"] == "a99"
    assert record["context_tokens"] == record["breakdown"]["input_used"]


def test_a_backfill_counts_once(store, monkeypatch):
    calls = []
    monkeypatch.setattr(session_stats, "compute_breakdown",
                        lambda session_id, head_id=None, **_k: calls.append(head_id) or _breakdown())
    assert context_record.backfill(SESSION) is True
    assert context_record.backfill(SESSION) is False
    assert calls == ["a99"]


def test_the_role_split_advances_with_a_cached_head(store, counting):
    breakdown = _breakdown()
    breakdown["history_by_role"] = {"user": 10, "assistant": 90, "tool_result": 3900, "other": 0}
    breakdown["history_by_turn"] = {"previous": 0, **breakdown["history_by_role"]}
    context_record.write(SESSION, "a97", breakdown, db=store)
    found = context_record.at_head(SESSION, "a99", db=store)
    assert counting == ["u98", "a98", "u99", "a99"]
    split = found["history_by_role"]
    assert split["user"] > 10 and split["assistant"] > 90
    assert split["tool_result"] == 3900 and split["other"] == 0
    assert sum(split.values()) == found["messages"]
    current = found["history_by_turn"]
    assert current["previous"] > 4000
    assert current["user"] > 0 and current["assistant"] > 0 and current["tool_result"] == 0
    assert sum(current.values()) == found["messages"]
    assert context_record.at_head(SESSION, "a97", db=store)["history_by_role"] == breakdown["history_by_role"]
