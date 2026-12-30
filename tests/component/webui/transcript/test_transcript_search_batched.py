"""In-chat transcript search parity and O(1) SQLite query count tests."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from openprogram.interfaces.server.transcript import reader
from openprogram.interfaces.server.transcript.turn_index import (
    TranscriptView,
    TurnEntry,
    get_sub_agent_view,
    get_view,
)
from tests.support.transcript.live_server import live_chat
from tests.support.transcript.old_shapes import Rows


def _reference_search(db: Any, view: TranscriptView, query: str, limit: int | None = None) -> list[dict]:
    """The original per-turn ``get_messages_by_id`` + ``_turn_matches`` algorithm."""
    needle = query.casefold()
    if not needle:
        return []
    limit = reader.SEARCH_LIMIT if limit is None else limit
    if limit <= 0:
        return []
    matches: list[dict] = []
    with view.lock:
        for entry in view.turns:
            rows = db.get_messages_by_id(view.session_id, entry.raw_ids)
            matches.extend(reader._turn_matches(rows, entry, needle))
            if len(matches) >= limit:
                return matches[:limit]
    return matches


def _populate_turns(chat, count: int, *, with_tools: bool = True) -> None:
    head = "ROOT"
    batch: list[dict[str, Any]] = []
    for idx in range(count):
        user_id = f"u{idx}"
        reply_id = f"u{idx}_reply"
        marker = "QuasarNeedle" if idx % 5 == 0 else "ordinary"
        batch.append({
            "id": user_id,
            "role": "user",
            "content": f"Prompt {idx}: inspect {marker} module and verify {marker.lower()} behavior",
            "timestamp": 1000.0 + idx,
            "predecessor": head,
            "source": "web",
        })
        if with_tools and idx % 2 == 0:
            blocks = [
                {"type": "text", "text": f"First part {idx} checking {marker}."},
                {"type": "thinking", "text": "internal thought"},
                {"type": "tool", "tool": "read", "tool_call_id": f"tc_{idx}", "input": "{}", "result": "QuasarNeedle in tool"},
                {"type": "text", "text": f"Second part {idx} confirms {marker} works."},
            ]
            batch.append({
                "id": reply_id,
                "role": "assistant",
                "content": f"First part {idx} checking {marker}.\n\nSecond part {idx} confirms {marker} works.",
                "timestamp": 1000.5 + idx,
                "predecessor": user_id,
                "extra": {"blocks": blocks},
            })
            batch.append({
                "id": f"{reply_id}_t_tc_{idx}",
                "role": "tool",
                "content": "QuasarNeedle tool output must not match",
                "timestamp": 1000.6 + idx,
                "caller": reply_id,
                "function": "read",
                "extra": {"tool_use": {"name": "read", "arguments": {}, "tool_call_id": f"tc_{idx}"}},
            })
        else:
            batch.append({
                "id": reply_id,
                "role": "assistant",
                "content": f"Reply {idx}: status for {marker} 中文校验",
                "timestamp": 1000.5 + idx,
                "predecessor": user_id,
            })
        head = reply_id
    chat.sessions.append_messages(chat.session_id, batch)
    chat.sessions.set_head(chat.session_id, head)


def _count_record_sql(db: Any, session_id: str, fn) -> tuple[Any, list[str]]:
    """Trace every SQL statement executed on ``session_id``'s record during ``fn()``."""
    record = db.read_index(session_id, lambda conv: conv.record)
    assert record is not None
    statements: list[str] = []
    real_read = record.read

    def traced_read(callback, *args, **kwargs):
        def wrapped(conn):
            conn.set_trace_callback(statements.append)
            try:
                return callback(conn)
            finally:
                conn.set_trace_callback(None)

        return real_read(wrapped, *args, **kwargs)

    record.read = traced_read
    try:
        result = fn()
    finally:
        record.read = real_read
    return result, statements


def test_batched_search_matches_reference_parity_across_complex_branch(tmp_path: Path) -> None:
    """Exact parity on multi-turn branches, tool rows, runtime/status rows, sibling branches, CJK, and limits."""
    with live_chat(tmp_path) as chat:
        _populate_turns(chat, 60, with_tools=True)
        rows = Rows(chat)
        # Runtime and status rows must never match even when containing the needle.
        rows.add("rt-1", "user", "QuasarNeedle runtime prompt", predecessor="u2_reply", display="runtime")
        rows.add("st-1", "assistant", "QuasarNeedle status", predecessor="u3_reply", type="status")
        # A sibling branch off u10_reply that is NOT on active HEAD must not appear.
        rows.add("alt-u", "user", "QuasarNeedle sibling branch only", predecessor="u10_reply", chain=False)
        rows.add("alt-a", "assistant", "QuasarNeedle sibling answer", predecessor="alt-u", chain=False)
        # A deleted row on the chain must not appear.
        chat.sessions.delete_nodes(chat.session_id, ["u15_reply"])

        view = get_view(chat.sessions, chat.session_id)

        for query in ("quasarneedle", "QUASARNEEDLE", "中文校验", "First part 10", "tool output must not match", ""):
            expected = _reference_search(chat.sessions, view, query)
            actual = reader.search(chat.sessions, view, query)
            assert actual == expected, f"mismatch for query={query!r}"

        # Respect explicit limit identically.
        assert reader.search(chat.sessions, view, "quasarneedle", limit=5) == _reference_search(
            chat.sessions, view, "quasarneedle", limit=5
        )
        assert reader.search(chat.sessions, view, "quasarneedle", limit=0) == []
        # Verify sibling branch text never leaked into main branch search.
        assert reader.search(chat.sessions, view, "sibling branch only") == []
        # Verify deleted row is excluded.
        assert all(m["id"] != "u15_reply" for m in reader.search(chat.sessions, view, "u15"))


def test_batched_search_honors_attrs_caller_pointing_to_tool_row(tmp_path: Path) -> None:
    """Assistant row with NULL SQL ``caller`` column but ``attrs['caller']`` naming a tool row matches reference."""
    import json

    with live_chat(tmp_path) as chat:
        _populate_turns(chat, 2, with_tools=True)
        # Patch u0_reply so its SQL caller is NULL while attrs carries caller pointing to a tool row in the turn.
        record = chat.sessions.read_index(chat.session_id, lambda conv: conv.record)
        assert record is not None
        with record.write(durable=False) as w:
            row = w.sql("SELECT n, attrs FROM node WHERE id=?", ("u0_reply",)).fetchone()
            assert row is not None
            n_num, raw_attrs = row
            attrs = json.loads(raw_attrs) if isinstance(raw_attrs, str) else {}
            attrs["caller"] = "u0_reply_t_tc_0"
            w.sql("UPDATE node SET attrs=? WHERE n=?", (json.dumps(attrs), n_num))

        view = get_view(chat.sessions, chat.session_id)
        expected = _reference_search(chat.sessions, view, "First part 0")
        actual = reader.search(chat.sessions, view, "First part 0")
        assert actual == expected
        assert actual == []


def test_batched_search_uses_constant_o1_sqlite_queries_regardless_of_turn_count(tmp_path: Path) -> None:
    """SQLite query count stays strictly O(1) from 10 turns up to 120 turns (no N+1)."""
    counts: dict[int, int] = {}
    for turn_count in (10, 60, 120):
        sub = tmp_path / f"turns_{turn_count}"
        sub.mkdir()
        with live_chat(sub) as chat:
            _populate_turns(chat, turn_count, with_tools=True)
            view = get_view(chat.sessions, chat.session_id)
            expected = _reference_search(chat.sessions, view, "QuasarNeedle")
            actual, sql_log = _count_record_sql(
                chat.sessions,
                chat.session_id,
                lambda: reader.search(chat.sessions, view, "QuasarNeedle"),
            )
            assert actual == expected
            assert len(actual) > 0
            # Filter out transaction bookkeeping (BEGIN/COMMIT/ROLLBACK) if SQLite traces them.
            selects = [s for s in sql_log if s.lstrip().upper().startswith("SELECT")]
            counts[turn_count] = len(selects)

    assert counts[10] == counts[60] == counts[120], f"SQL query count grew with turn count: {counts}"
    assert counts[120] <= 6, f"expected O(1) <= 6 SELECTs for 120 turns, got {counts[120]}"


def test_batched_search_handles_open_streaming_reply_and_sub_agent_branch(tmp_path: Path) -> None:
    """Open streaming replies and sub-agent branch views match reference semantics."""
    with live_chat(tmp_path) as chat:
        _populate_turns(chat, 6, with_tools=False)
        # Write a live streaming (open) assistant reply on the main branch.
        chat.sessions.append_message(chat.session_id, {
            "id": "u_live",
            "role": "user",
            "content": "stream something",
            "timestamp": 2000.0,
            "predecessor": "u5_reply",
            "source": "web",
        })
        chat.sessions.append_message(chat.session_id, {
            "id": "a_live",
            "role": "assistant",
            "content": "",
            "timestamp": 2000.5,
            "predecessor": "u_live",
            "status": "streaming",
            "extra": {"blocks": []},
        })
        chat.sessions.update_stream_progress(
            chat.session_id,
            "a_live",
            change={"from": 0, "blocks": [{"type": "text", "text": "StreamingLive"}], "stream_seq": 1},
            quiet=False,
        )
        chat.sessions.update_stream_progress(
            chat.session_id,
            "a_live",
            change={"text": [0, "Token arrives now"], "stream_seq": 2},
            quiet=False,
        )
        chat.sessions.set_head(chat.session_id, "a_live")

        view = get_view(chat.sessions, chat.session_id)
        expected = _reference_search(chat.sessions, view, "streaminglivetoken")
        actual = reader.search(chat.sessions, view, "streaminglivetoken")
        assert actual == expected
        assert [m["id"] for m in actual] == ["a_live"]

        # Sub-agent branch scoped search only sees its own branch.
        chat.sessions.append_messages(chat.session_id, [
            {
                "id": "sub_u",
                "role": "user",
                "content": "SubAgentOnlyToken prompt",
                "timestamp": 2010.0,
                "predecessor": "u2_reply",
                "source": "agent_spawn",
            },
            {
                "id": "sub_a",
                "role": "assistant",
                "content": "SubAgentOnlyToken reply",
                "timestamp": 2011.0,
                "predecessor": "sub_u",
            },
        ])
        sub_view = get_sub_agent_view(chat.sessions, chat.session_id, "sub_a", "sub_a")
        sub_expected = _reference_search(chat.sessions, sub_view, "subagentonlytoken")
        sub_actual = reader.search(chat.sessions, sub_view, "subagentonlytoken")
        assert sub_actual == sub_expected
        assert [m["id"] for m in sub_actual] == ["sub_u", "sub_a"]


def test_batched_search_fallback_batches_mock_store_into_single_call() -> None:
    """Fallback path for non-record / test-double stores also batches into one ``get_messages_by_id`` call."""
    calls: list[list[str]] = []

    class FakeDB:
        def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
            self._rows = rows

        def get_messages_by_id(self, _sid: str, ids) -> list[dict[str, Any]]:
            id_list = list(ids)
            calls.append(id_list)
            return [self._rows[i] for i in id_list if i in self._rows]

    rows: dict[str, dict[str, Any]] = {}
    turns: list[TurnEntry] = []
    for idx in range(50):
        u_id, a_id, t_id = f"u{idx}", f"a{idx}", f"t{idx}"
        rows[u_id] = {"id": u_id, "role": "user", "content": f"hello {idx} fallback_needle"}
        rows[a_id] = {"id": a_id, "role": "assistant", "content": f"reply {idx}"}
        rows[t_id] = {"id": t_id, "role": "tool", "content": "fallback_needle in tool", "caller": a_id}
        turns.append(TurnEntry(id=u_id, row_ids=(u_id, a_id), raw_ids=(u_id, a_id, t_id)))

    view = TranscriptView(
        session_id="fake",
        token="tok",
        stamp=1,
        revision=1,
        head_id="a49",
        turns=turns,
        positions={},
        navigation={},
        synthetic={},
        covered_by={},
        card_ids=frozenset(),
        goal_executions={},
        spawned_from={},
        spawned_branch=None,
        numbers={},
        shapes={},
    )
    matches = reader.search(FakeDB(rows), view, "fallback_needle")
    assert len(matches) == 50
    assert len(calls) == 1, f"expected 1 batched get_messages_by_id call, got {len(calls)}"
