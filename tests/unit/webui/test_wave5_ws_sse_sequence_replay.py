"""Unit tests for Wave 5D WS/SSE sequence replay buffer & session-scoped filtering."""
from __future__ import annotations

import asyncio
import json

from openprogram.interfaces.server import server as state
from openprogram.interfaces.server.replay_buffer import (
    FrameReplayBuffer,
    extract_session_id,
    format_sse_event,
    get_replay_buffer,
    parse_last_event_id,
    reset_replay_buffer,
)
from openprogram.interfaces.server.server_runtime import broadcasts
from openprogram.interfaces.server.ws_delivery import QueuedWebSocket


def test_frame_replay_buffer_sequences_eviction_and_filtering():
    buf = FrameReplayBuffer(max_frames=3, max_bytes=200)
    s1 = buf.record(json.dumps({"type": "chat", "data": {"session_id": "s1", "n": 1}}))
    s2 = buf.record(json.dumps({"type": "chat", "data": {"session_id": "s2", "n": 2}}))
    s3 = buf.record(json.dumps({"type": "global"}))
    s4 = buf.record(json.dumps({"type": "chat", "data": {"session_id": "s1", "n": 4}}), principal_id="p1")

    assert (s1, s2, s3, s4) == (1, 2, 3, 4)

    # Frame 1 was evicted because max_frames == 3; oldest kept is seq 2.
    res_truncated = buf.replay_since(after_seq=0, include_all_principals=True)
    assert res_truncated.truncated is True
    assert res_truncated.oldest_seq == 2
    assert res_truncated.latest_seq == 4
    assert [e.seq for e in res_truncated.entries] == [2, 3, 4]

    # Exact continuation (after_seq=1, oldest=2) is not truncated.
    res_exact = buf.replay_since(after_seq=1, include_all_principals=True)
    assert res_exact.truncated is False
    assert [e.seq for e in res_exact.entries] == [2, 3, 4]

    # Filter by session_ids + principal_id keeps only that session's frames: a session-filtered
    # stream fails closed on frames that name no session (the global frame 3).
    res_s1 = buf.replay_since(after_seq=1, session_ids={"s1"}, principal_id="p1")
    assert [e.seq for e in res_s1.entries] == [4]

    # Default principal_id=None fails closed against principal-scoped frames
    res_unscoped = buf.replay_since(after_seq=1)
    assert [e.seq for e in res_unscoped.entries] == [2, 3]

    # Filter by principal_id rejects other principals while keeping matching/unscoped.
    res_p2 = buf.replay_since(after_seq=1, principal_id="p2")
    assert [e.seq for e in res_p2.entries] == [2, 3]
    res_p1 = buf.replay_since(after_seq=1, principal_id="p1")
    assert [e.seq for e in res_p1.entries] == [2, 3, 4]

    # Epoch reset (client cursor ahead of latest_seq) marks truncated=True
    assert buf.replay_since(after_seq=999).truncated is True


def test_byte_budget_eviction_and_extract_session_id():
    buf = FrameReplayBuffer(max_frames=100, max_bytes=120)
    buf.record('{"session_id": "s1", "pad": "' + "a" * 40 + '"}')
    buf.record('{"session_id": "s2", "pad": "' + "b" * 40 + '"}')
    sliced = buf.replay_since(after_seq=0)
    assert sliced.truncated is True
    assert len(sliced.entries) == 1
    assert sliced.entries[0].session_id == "s2"

    assert extract_session_id('{"execution": {"session_id": "exec-s"}}') == "exec-s"
    assert extract_session_id('{"type": "ping"}') is None


def test_sse_formatting_and_last_event_id():
    assert parse_last_event_id(None) == 0
    assert parse_last_event_id("abc") == 0
    assert parse_last_event_id("-5") == 0
    assert parse_last_event_id(" 42 ") == 42

    sse = format_sse_event(7, "line1\nline2", event="turn.delta")
    assert sse == "id: 7\nevent: turn.delta\ndata: line1\ndata: line2\n\n"


def test_queued_websocket_session_subscription_filtering():
    loop = asyncio.new_event_loop()
    try:
        qws = QueuedWebSocket(object(), loop)
        # Default wildcard receives everything.
        assert qws.accepts_session("s1") is True
        assert qws.accepts_session(None) is True

        qws.subscribe_sessions(["s1"])
        assert qws.accepts_session("s1") is True
        assert qws.accepts_session("s2") is False
        assert qws.accepts_session(None) is True

        qws.add_session_subscription("s2")
        assert qws.accepts_session("s2") is True
        qws.remove_session_subscription("s1")
        assert qws.accepts_session("s1") is False

        qws.subscribe_sessions(None)
        assert qws.accepts_session("s1") is True
        # add_session_subscription while wildcard preserves wildcard
        qws.add_session_subscription("s1")
        assert qws.accepts_session("s2") is True
    finally:
        loop.close()


def test_broadcast_records_replay_buffer_and_filters_subscribed_sockets(monkeypatch):
    reset_replay_buffer()
    loop = asyncio.new_event_loop()
    try:
        s1_ws = QueuedWebSocket(object(), loop)
        s1_ws.subscribe_sessions(["s1"])
        all_ws = QueuedWebSocket(object(), loop)

        class _LegacyFakeWS:
            pass

        legacy_ws = _LegacyFakeWS()
        sent: list[tuple[object, str]] = []

        monkeypatch.setattr(state, "_ws_connections", [s1_ws, all_ws, legacy_ws])
        monkeypatch.setattr(state, "_loop", loop)

        import openprogram.interfaces.server.ws_delivery as wsd

        def _fake_send(ws, prepared, _loop):
            sent.append((ws, prepared.payload))

        monkeypatch.setattr(wsd, "send_to_connection", _fake_send)

        msg_s1 = json.dumps({"type": "chat_response", "data": {"session_id": "s1", "text": "hi"}})
        msg_s2 = json.dumps({"type": "chat_response", "data": {"session_id": "s2", "text": "yo"}})
        broadcasts._broadcast(msg_s1)
        broadcasts._broadcast(msg_s2)

        assert [w for w, _ in sent if w is s1_ws] == [s1_ws]
        assert len([w for w, _ in sent if w is all_ws]) == 2
        assert len([w for w, _ in sent if w is legacy_ws]) == 2

        replay = get_replay_buffer().replay_since(after_seq=0, session_ids={"s2"})
        assert [e.session_id for e in replay.entries] == ["s2"]
    finally:
        reset_replay_buffer()
        loop.close()
