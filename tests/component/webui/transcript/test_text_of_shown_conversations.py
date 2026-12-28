"""A window that shows another conversation in the middle of its reply misses no text."""
from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Coroutine

import pytest

from openprogram.interfaces.server import server  # noqa: F401 -- before the modules it loads
from openprogram.interfaces.server.server_runtime.websocket_dispatch import _note_shown
from openprogram.interfaces.server.ws_delivery import QueuedWebSocket
from openprogram.models.providers.types import (
    AssistantMessage, EventDone, EventStart, EventTextDelta, EventTextEnd, EventTextStart, TextContent,
)
from tests.support.transcript.live_server import RecordingSocket, ScriptedModel, live_chat, wait_until

WORDS = [f"word{number} " for number in range(400)]
WHOLE = "".join(WORDS)


class SlowReply:
    """One reply, a word at a time, that goes no further than it is let."""

    def __init__(self) -> None:
        self.written = 0
        self.until = 0

    def let(self, until: int) -> None:
        self.until = until
        wait_until(lambda: self.written >= until, what=f"{until} words")

    async def stream(self, _model_api: Any, model: Any, _context: Any, _options: Any = None):
        def message(text: str) -> AssistantMessage:
            return AssistantMessage(content=[TextContent(text=text)], api=model.api, provider=model.provider,
                                    model=model.id, stop_reason="stop", timestamp=0)

        text = ""
        yield EventStart(partial=message(text))
        yield EventTextStart(content_index=0, partial=message(text))
        for word in WORDS:
            while self.written >= self.until:
                await asyncio.sleep(0.001)
            text += word
            yield EventTextDelta(content_index=0, delta=word, partial=message(text))
            self.written += 1
            await asyncio.sleep(0)
        yield EventTextEnd(content_index=0, content=text, partial=message(text))
        yield EventDone(reason="stop", message=message(text))


class Window:
    """One window's socket, on a loop of its own."""

    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.ws = self.call(self._open())

    async def _open(self) -> QueuedWebSocket:
        ws = QueuedWebSocket(RecordingSocket(self.frames.append), asyncio.get_running_loop())
        ws.start()
        return ws

    def begin(self, work: Coroutine) -> Future:
        return asyncio.run_coroutine_threadsafe(work, self.loop)

    def call(self, work: Coroutine) -> Any:
        return self.begin(work).result(30)

    async def command(self, session: str, **command: Any) -> None:
        """A command as the receive loop takes it: what is shown first, then the read."""
        from openprogram.interfaces.server.websocket_actions.session import handle_load_session

        _note_shown(self.ws, command)
        assert "shown" not in command, "it goes no further than this connection"
        if command:
            await handle_load_session(self.ws, {"session_id": session, **command})

    def close(self) -> None:
        self.call(self.ws.stop())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()


def _texts(frames: list[dict]) -> list[dict]:
    return [frame["data"] for frame in frames if frame.get("type") == "chat_response"
            and frame["data"].get("type") == "stream_event" and frame["data"]["event"]["type"] == "text"]


def _held(read: dict) -> str:
    reply = [row for turn in read["data"]["turns"] for row in turn["rows"] if row["role"] == "assistant"][-1]
    return "".join(block.get("text") or "" for block in reply.get("blocks") or [])


def _follow(held: str, frames: list[dict]) -> str:
    """What the page draws: each frame by its offset, none past what is held."""
    for data in _texts(frames):
        text, offset = data["event"]["text"], data["offset"]
        assert offset <= len(held), "text is missing between what was read and this frame"
        assert held[offset:offset + len(text)] == text[:len(held) - offset], "text came twice, differently"
        held += text[len(held) - offset:]
    return held


def _after(frames: list[dict], frame_type: str) -> tuple[dict, list[dict]]:
    at = max(index for index, frame in enumerate(frames) if frame.get("type") == frame_type)
    return frames[at], frames[at + 1:]


def test_a_switch_in_the_middle_of_a_reply_joins_the_read_and_the_text(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reply = SlowReply()
    monkeypatch.setattr(ScriptedModel, "stream_simple", lambda model, *args, **_kwargs: reply.stream(model, *args))
    with live_chat(tmp_path) as chat, monkeypatch.context() as inner:
        window, everything = Window(), Window()
        try:
            to_recording = chat.broadcast

            def broadcast(value: Any, **options: Any) -> None:
                payload = value if isinstance(value, str) else json.dumps(value, default=str)
                to_recording(payload, **options)
                for one in (window, everything):
                    one.ws.enqueue_text_threadsafe(payload)

            inner.setattr(chat, "broadcast", broadcast)
            inner.setattr(chat.server, "_broadcast", broadcast)
            session = chat.session_id
            window.ws._history_protocol = everything.ws._history_protocol = 3

            window.call(window.command(session, shown=["another"]))
            chat.send("Say many words")
            reply.let(50)
            wait_until(lambda: _texts(everything.frames), what="text at the window that names nothing")
            assert not _texts(window.frames)
            assert any(frame.get("type") != "chat_response" and session in json.dumps(frame) for frame in window.frames), \
                "the states of a conversation it does not show still arrive"

            # The reply goes on while the window opens the conversation.
            reply.until = 150
            window.begin(window.command(session, shown=[session], history_version=3)).result(30)
            reply.let(150)
            wait_until(lambda: any(frame.get("type") == "session_loaded" for frame in window.frames), what="the read")

            def drawn(frame_type: str) -> str:
                read, later = _after(list(window.frames), frame_type)
                return _follow(_held(read), later)

            wait_until(lambda: drawn("session_loaded") == "".join(WORDS[:150]), what="150 words at the window")
            seen = len(_texts(window.frames))

            # It shows another one for a while, and this one again.
            window.call(window.command(session, shown=["another"]))
            reply.let(250)
            wait_until(lambda: sum(len(data["event"]["text"]) for data in _texts(everything.frames))
                       >= len("".join(WORDS[:250])), what="250 words at the window that names nothing")
            assert len(_texts(window.frames)) == seen
            reply.until = 400
            before = len(window.frames)
            window.call(window.command(session, shown=[session]))
            wait_until(lambda: any(frame.get("type") == "transcript_gap" for frame in window.frames[before:]), what="the gap")
            window.call(window.command(session, history_latest=True, history_version=3))
            reply.let(400)
            chat.wait_finished()
            wait_until(lambda: drawn("session_history_page") == WHOLE, what="the whole reply at the window")
            # Once for each time it named the conversation again after text it was not sent.
            assert [frame["type"] for frame in window.frames].count("transcript_gap") == 2
            assert _follow("", everything.frames) == WHOLE
        finally:
            window.close()
            everything.close()
