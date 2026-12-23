"""Text that streams faster than it is read goes on in one piece per interval (``text_batch``)."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from openprogram.models.providers.types import (
    AssistantMessage, EventDone, EventStart, EventTextDelta, EventTextEnd, EventTextStart,
    EventThinkingDelta, EventThinkingEnd, EventThinkingStart, Model, TextContent, ThinkingContent, Usage,
)
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.context.session_database import SessionDB
from openprogram.runtime.conversation import turn_runtime
from openprogram.runtime.conversation.turn_runtime import text_batch
from openprogram.runtime.conversation.turn_runtime.text_batch import TextBatch
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.state.store.session.conversation import Conversation
from openprogram.state.store.session.session_store import SessionStore


def _frame(kind: str, text: str | None = None, **event) -> dict:
    if text is not None:
        event["text"] = text
    return {"type": "chat_response", "data": {
        "type": "stream_event", "session_id": "s", "msg_id": "u", "event": {"type": kind, **event}}}


def _shown(frames: list[dict]) -> list[tuple]:
    return [(frame["data"]["event"]["type"], frame["data"]["event"].get("text")) for frame in frames]


def test_the_first_piece_goes_at_once_and_the_rest_together_before_the_next_frame():
    sent: list[dict] = []

    async def turn():
        batch = TextBatch(sent.append)
        for piece in ("a", "b", "c", "d"):
            batch(_frame("text", piece))
        assert _shown(sent) == [("text", "a")]
        batch(_frame("tool_use", tool_call_id="t"))

    asyncio.run(turn())
    assert _shown(sent) == [("text", "a"), ("text", "bcd"), ("tool_use", None)]


def test_text_held_back_is_sent_when_nothing_follows_it():
    sent: list[tuple[float, dict]] = []

    async def turn():
        batch = TextBatch(lambda env: sent.append((time.monotonic(), env)))
        batch(_frame("text", "a"))
        batch(_frame("text", "b"))
        batch(_frame("text", "c"))
        for _ in range(200):
            if len(sent) == 2:
                return
            await asyncio.sleep(0.01)

    asyncio.run(turn())
    assert _shown([env for _at, env in sent]) == [("text", "a"), ("text", "bc")]


def test_text_that_comes_slowly_is_never_held_back(monkeypatch):
    monkeypatch.setattr(text_batch, "TEXT_BATCH_SECONDS", 0.005)
    sent: list[dict] = []

    async def turn():
        batch = TextBatch(sent.append)
        for index in range(4):
            batch(_frame("text", str(index)))
            assert len(sent) == index + 1
            await asyncio.sleep(0.02)

    asyncio.run(turn())


def test_only_text_of_one_kind_and_one_attempt_is_joined():
    sent: list[dict] = []

    async def turn():
        batch = TextBatch(sent.append)
        for env in (_frame("thinking", "h"), _frame("thinking", "m"), _frame("text", "a", output_attempt=1),
                    _frame("text", "b", output_attempt=1), _frame("text", "c", output_attempt=2)):
            batch(env)
        batch.flush()
        batch.flush()

    asyncio.run(turn())
    assert _shown(sent) == [("thinking", "h"), ("thinking", "m"), ("text", "ab"), ("text", "c")]
    assert sent[-1]["data"]["event"]["output_attempt"] == 2


def test_what_sending_raised_later_ends_the_turn_at_its_next_frame():
    def send(env: dict) -> None:
        if env["data"]["event"]["text"] != "a":
            raise RuntimeError("the reader is gone")

    async def turn():
        batch = TextBatch(send)
        batch(_frame("text", "a"))
        batch(_frame("text", "b"))
        await asyncio.sleep(text_batch.TEXT_BATCH_SECONDS * 3)
        with pytest.raises(RuntimeError, match="the reader is gone"):
            batch(_frame("text", "c"))

    asyncio.run(turn())


# A whole turn


def _message(content) -> AssistantMessage:
    return AssistantMessage(content=content, api="completion", provider="openai", model="stub",
                            stop_reason="stop", usage=Usage(input=5, output=2), timestamp=int(time.time() * 1000))


PIECES = 200


async def _stream(_model, _context, _options):
    yield EventStart(partial=_message([]))
    yield EventThinkingStart(content_index=0, partial=_message([]))
    thought = said = ""
    for index in range(PIECES):
        thought += f"t{index} "
        yield EventThinkingDelta(content_index=0, delta=f"t{index} ", partial=_message([ThinkingContent(thinking=thought)]))
    thinking = ThinkingContent(thinking=thought)
    yield EventThinkingEnd(content_index=0, content=thought, partial=_message([thinking]))
    yield EventTextStart(content_index=1, partial=_message([thinking]))
    for index in range(PIECES):
        said += f"w{index} "
        yield EventTextDelta(content_index=1, delta=f"w{index} ", partial=_message([thinking, TextContent(text=said)]))
    whole = _message([thinking, TextContent(text=said)])
    yield EventTextEnd(content_index=1, content=said, partial=whole)
    yield EventDone(reason="stop", message=whole)


def _with_model(root: Path, monkeypatch, stream) -> SessionDB:
    """A store with the conversation ``s``, whose turns are answered by ``stream``."""
    store = SessionDB(root)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: store)
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: store)
    monkeypatch.setattr(turn_runtime, "_resolve_model", lambda profile, override=None: Model(
        id="stub", name="stub", api="completion", provider="openai", base_url="https://api.openai.com/v1"))
    monkeypatch.setattr(turn_runtime, "_load_agent_profile", lambda agent_id: {"id": agent_id, "system_prompt": "x"})
    run_loop = turn_runtime._run_loop_blocking
    monkeypatch.setattr(turn_runtime, "_run_loop_blocking", lambda **given: run_loop(**given, stream_fn=stream))
    store.create_session("s", "main")
    return store


def _turn(on_event=None):
    return turn_runtime.process_user_turn(TurnRequest(
        session_id="s", user_text="go", agent_id="main", source="web", permission_mode="bypass",
        **local_owner_authority()), on_event=on_event or (lambda _env: None))


def test_a_fast_reply_makes_few_writes_and_never_shows_text_the_record_lacks(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(text_batch, "TEXT_BATCH_SECONDS", 0.25)  # A loaded machine still joins several.
    _with_model(tmp_path / "sessions", monkeypatch, _stream)
    writes: list[int] = []
    writing = Conversation.writing
    monkeypatch.setattr(Conversation, "writing", lambda self, *a, **k: writes.append(1) or writing(self, *a, **k))
    frames: list[dict] = []

    def on_event(env: dict) -> None:
        data = env.get("data") or {}
        if data.get("type") != "stream_event" or data["event"]["type"] not in ("text", "thinking"):
            return
        frames.append(data)
        # What a Worker killed now would come back with.
        stored = SessionStore(tmp_path / "sessions").get_node("s", data["row_id"])
        blocks = json.loads(stored.metadata["extra"])["blocks"]
        assert blocks[data["item_index"]]["text"][data["offset"]:] == data["event"]["text"]

    result = _turn(on_event)

    assert not result.failed, result.error
    said = "".join(f"w{index} " for index in range(PIECES))
    assert "".join(f["event"]["text"] for f in frames if f["event"]["type"] == "text") == said
    assert "".join(f["event"]["text"] for f in frames if f["event"]["type"] == "thinking") == said.replace("w", "t")
    assert [f["seq"] for f in frames] == list(range(1, len(frames) + 1))
    assert len(frames) < PIECES / 2
    assert len(writes) < len(frames) + 40        # What a turn writes besides its text does not grow with it.


# A kill while text arrives

#: Text older than this when the process is killed is in the record.
LOST_SECONDS = 0.25


def _reply_without_end(root: str, sent: str) -> None:
    """In the process that is killed: a reply that gets a word every 2 ms, each noted with its time."""
    log = os.open(sent, os.O_WRONLY | os.O_CREAT | os.O_APPEND)

    async def words(_model, _context, _options):
        yield EventStart(partial=_message([]))
        yield EventTextStart(content_index=0, partial=_message([]))
        said = ""
        for index in range(100_000):
            said += f"w{index} "
            os.write(log, f"{time.monotonic()}\n".encode())
            yield EventTextDelta(content_index=0, delta=f"w{index} ", partial=_message([TextContent(text=said)]))
            await asyncio.sleep(0.002)

    _with_model(Path(root), pytest.MonkeyPatch(), words)
    _turn()


def test_a_kill_loses_no_text_older_than_a_quarter_of_a_second(tmp_path: Path):
    root, sent = tmp_path / "sessions", tmp_path / "sent"
    process = subprocess.Popen([sys.executable, "-c", f"import {__name__} as t; t._reply_without_end({str(root)!r}, {str(sent)!r})"],
                               cwd=Path(__file__).resolve().parents[4])

    def words_sent() -> list[float]:
        return [float(line) for line in sent.read_text().split("\n")[:-1]] if sent.exists() else []

    def nothing_old_is_missing(said: list[float]) -> None:
        [reply] = [node for node in SessionStore(root).get_nodes("s") if node.is_llm()]
        blocks = json.loads(reply.metadata.get("extra") or "{}").get("blocks")  # none before the first text is committed
        kept = blocks[0]["text"].split() if blocks else []
        assert kept == [f"w{index}" for index in range(len(kept))]
        assert len(kept) >= sum(at <= said[-1] - LOST_SECONDS for at in said)

    try:
        until = time.monotonic() + 60
        while not (said := words_sent()) or said[-1] - said[0] < 2:
            assert process.poll() is None and time.monotonic() < until
            if said:                            # What is committed now is what a kill would leave now.
                nothing_old_is_missing(said)
            time.sleep(0.02)
    finally:
        process.kill()
        process.wait()
    nothing_old_is_missing(words_sent())
