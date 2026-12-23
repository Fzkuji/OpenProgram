"""Text that streams faster than it is read goes on in one piece per interval (``text_batch``)."""
from __future__ import annotations

import asyncio
import json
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


def test_a_fast_reply_writes_few_lines_and_never_shows_text_the_log_lacks(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(text_batch, "TEXT_BATCH_SECONDS", 0.25)  # A loaded machine still joins several.
    store = SessionDB(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: store)
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: store)
    monkeypatch.setattr(turn_runtime, "_resolve_model", lambda profile, override=None: Model(
        id="stub", name="stub", api="completion", provider="openai", base_url="https://api.openai.com/v1"))
    monkeypatch.setattr(turn_runtime, "_load_agent_profile", lambda agent_id: {"id": agent_id, "system_prompt": "x"})
    run_loop = turn_runtime._run_loop_blocking
    monkeypatch.setattr(turn_runtime, "_run_loop_blocking", lambda **given: run_loop(**given, stream_fn=_stream))
    store.create_session("s", "main")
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

    result = turn_runtime.process_user_turn(TurnRequest(
        session_id="s", user_text="go", agent_id="main", source="web", permission_mode="bypass",
        **local_owner_authority()), on_event=on_event)

    assert not result.failed, result.error
    said = "".join(f"w{index} " for index in range(PIECES))
    assert "".join(f["event"]["text"] for f in frames if f["event"]["type"] == "text") == said
    assert "".join(f["event"]["text"] for f in frames if f["event"]["type"] == "thinking") == said.replace("w", "t")
    assert [f["seq"] for f in frames] == list(range(1, len(frames) + 1))
    lines = sum(b'"type":"node.stream"' in path.read_bytes().split(b"\n")[at]
                for path in (tmp_path / "sessions").rglob("*.jsonl")
                for at in range(path.read_bytes().count(b"\n")))
    assert lines <= len(frames) < PIECES / 2
