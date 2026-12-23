"""Parking and transcript frames in one socket's queue."""
from __future__ import annotations

import asyncio
import json

from openprogram.interfaces.server.ws_delivery import MAX_PARKED_FRAMES, NORMAL_QUEUE_FRAMES, QueuedWebSocket


class Raw:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_text(self, payload: str) -> None:
        self.sent.append(json.loads(payload))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        pass


def _text(session: str, text: str, offset: int) -> str:
    return json.dumps({"type": "chat_response", "data": {
        "type": "stream_event", "session_id": session, "msg_id": "m", "row_id": "m_reply", "item_id": "text:0", "offset": offset,
        "event": {"type": "text", "text": text},
    }})


def _update(session: str, revision: int) -> str:
    return json.dumps({"type": "transcript_update", "data": {"session_id": session, "view": session, "previous": revision - 1, "revision": revision, "changes": []}})


async def _drive(script) -> list[dict]:
    raw = Raw()
    ws = QueuedWebSocket(raw, asyncio.get_running_loop())
    ws.start()
    await script(ws)
    await asyncio.sleep(0)
    for _ in range(50):
        if not ws._queue and ws._inflight is None:
            break
        await asyncio.sleep(0.001)
    await ws.stop()
    return raw.sent


def _types(sent: list[dict]) -> list[str]:
    return [frame["type"] for frame in sent]


def test_parked_contiguous_text_merges_and_nested_reads_flush_at_zero() -> None:
    async def script(ws) -> None:
        outer = ws.park_read("s")
        inner = ws.park_read("s")
        ws._enqueue(_text("s", "ab", 0))
        ws._enqueue(_text("s", "cd", 2))
        inner()
        assert ws._queue == []
        outer()

    sent = asyncio.run(_drive(script))
    assert len(sent) == 1 and sent[0]["data"]["event"]["text"] == "abcd"


def test_too_many_parked_frames_become_one_gap_after_the_read() -> None:
    async def script(ws) -> None:
        end = ws.park_read("s")
        for number in range(MAX_PARKED_FRAMES + 5):
            ws._enqueue(_update("s", number + 2))
        end()

    sent = asyncio.run(_drive(script))
    assert _types(sent) == ["transcript_gap"]


def test_an_update_never_replaces_another() -> None:
    async def script(ws) -> None:
        ws._enqueue(_update("s", 2))
        ws._enqueue(_update("s", 3))

    assert [frame["data"]["revision"] for frame in asyncio.run(_drive(script))] == [2, 3]


def test_overflow_collapses_a_sessions_updates_into_exactly_one_gap() -> None:
    async def script(ws) -> None:
        ws._sender_task.cancel()
        for number in range(NORMAL_QUEUE_FRAMES + 40):
            ws._enqueue(_update("s", number + 2))
        queued = [json.loads(frame.payload)["type"] for frame in ws._queue]
        assert queued.count("transcript_gap") == 1
        assert "s" in ws._transcript_gaps
        ws._queue.clear()
        ws._queue_bytes = 0

    asyncio.run(_drive(script))


def test_read_parking_limits_merged_bytes_and_releases_capacity_across_sessions() -> None:
    from openprogram.interfaces.server.ws_delivery import NORMAL_QUEUE_BYTES

    async def script(ws) -> None:
        half = "x" * (NORMAL_QUEUE_BYTES // 2 + 1)
        first = ws.park_read("s")
        await ws.send_text(_text("s", half, 0))
        await ws.send_text(_text("s", half, len(half)))
        first()
        second, sibling = ws.park_read("other"), ws.park_read("sibling")
        await ws.send_text(_text("other", half, 0))
        await ws.send_text(_text("sibling", half, 0))
        sibling()
        second()
        await ws.send_text('{"type":"end"}')

    sent = asyncio.run(_drive(script))
    assert _types(sent) == ["transcript_gap", "transcript_gap", "chat_response", "end"]
    assert [frame["data"]["session_id"] for frame in sent[:-1]] == ["s", "sibling", "other"]


def test_read_parking_merges_in_bounded_chunks_without_losing_offsets_or_text() -> None:
    chunks = [chr(65 + index % 26) * 512 for index in range(1536)]

    async def script(ws) -> None:
        ws._history_protocol = 3
        end = ws.park_read("s")
        for index, text in enumerate(chunks):
            await ws.send_text(_text("s", text, index * 512))
        end()
        await ws.send_text('{"type":"end"}')

    sent = asyncio.run(_drive(script))
    assert sent[-1]["type"] == "end"
    assert 1 < len(sent) - 1 < len(chunks)
    collected = ""
    for frame in sent[:-1]:
        data = frame["data"]
        assert data["offset"] == len(collected)
        assert len(data["event"]["text"].encode()) <= 32 * 1024
        collected += data["event"]["text"]
    assert collected == "".join(chunks)


def test_flushing_a_large_parked_burst_recovers_v3_text_instead_of_dropping_the_tail() -> None:
    async def script(ws) -> None:
        ws._history_protocol = 3
        end = ws.park_read("s")
        for index in range(NORMAL_QUEUE_FRAMES + 8):
            await ws.send_text(_text("s", "x", index * 2))
        end()
        await ws.send_text(_text("sibling", "ok", 0))
        await ws.send_text('{"type":"end"}')

    sent = asyncio.run(_drive(script))
    assert _types(sent) == ["transcript_gap", "chat_response", "end"]
    assert [frame["data"]["session_id"] for frame in sent[:-1]] == ["s", "sibling"]


def test_parked_gap_suppresses_only_the_affected_conversation_until_it_leaves_the_queue() -> None:
    async def script(ws) -> None:
        ws._history_protocol = 3
        end = ws.park_read("s")
        for index in range(MAX_PARKED_FRAMES + 1):
            await ws.send_text(_update("s", index + 2))
        end()
        await ws.send_text(_text("s", "stale", 0))
        await ws.send_text(_update("s", 400))
        await ws.send_text(_text("sibling", "ok", 0))
        await ws.send_text(_text("s", "fresh", 0))

    sent = asyncio.run(_drive(script))
    assert _types(sent) == ["transcript_gap", "chat_response", "chat_response"]
    assert [frame["data"]["event"]["text"] for frame in sent[1:]] == ["ok", "fresh"]


def _thinking(session: str, text: str) -> str:
    return _text(session, text, 0).replace('"type": "text"', '"type": "thinking"')


def _state(session: str) -> str:
    return json.dumps({"type": "execution.updated", "data": {"session_id": session, "execution_id": "e", "status": "running"}})


def test_a_window_gets_the_text_of_the_conversations_it_names_and_everything_else_of_all() -> None:
    async def script(ws) -> None:
        ws.take_text_of(["shown"])
        for session in ("shown", "hidden"):
            ws._enqueue(_text(session, "words", 0))
            ws._enqueue(_thinking(session, "why"))
            ws._enqueue(_update(session, 2))
            ws._enqueue(_state(session))

    sent = asyncio.run(_drive(script))
    kinds = {session: [frame["type"] for frame in sent if frame["data"]["session_id"] == session] for session in ("shown", "hidden")}
    assert kinds == {
        "shown": ["chat_response", "chat_response", "transcript_update", "execution.updated"],
        "hidden": ["transcript_update", "execution.updated"],
    }


def test_a_client_that_names_nothing_gets_the_text_of_every_conversation() -> None:
    async def script(ws) -> None:
        for session in ("one", "two"):
            ws._enqueue(_text(session, "words", 0))

    assert [frame["data"]["session_id"] for frame in asyncio.run(_drive(script))] == ["one", "two"]


def test_naming_a_conversation_says_once_that_it_had_text_in_between() -> None:
    async def script(ws) -> None:
        ws.take_text_of([])
        ws._enqueue(_text("had", "words", 0))
        ws.take_text_of(["had", "quiet"])
        ws.take_text_of(["had"])
        await ws.send_text(_text("had", "more", 5))
        ws.take_text_of([])
        ws._enqueue(_text("other", "words", 0))
        ws.take_text_of(None)

    sent = asyncio.run(_drive(script))
    assert [(frame["type"], frame["data"]["session_id"]) for frame in sent] == [
        ("transcript_gap", "had"), ("chat_response", "had"), ("transcript_gap", "other"),
    ]
