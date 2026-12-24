"""A full turn through the SDK: streamed text, the result, usage, and the
listings a client reads (conversations, messages, Agents, models)."""
from __future__ import annotations

import asyncio

from openprogram.interfaces.sdk import (
    AsyncOpenProgram,
    OpenProgram,
    StatusChanged,
    TextDelta,
    ToolCall,
    ToolResult,
    TurnStarted,
    UsageUpdate,
)
from tests.support.live_worker import Call, Hold, Say


def test_a_turn_streams_its_text_and_ends_with_the_reply_and_its_usage(worker):
    worker.model.reply(Say("Hello there"), Hold())
    with OpenProgram(url=worker.url, token=worker.token) as op:
        session = op.session()
        turn = session.send("hi")
        events = []
        for event in turn:
            events.append(event)
            if isinstance(event, TextDelta):
                worker.model.release()  # The text is here while the model call goes on.
        result = turn.result()

    # In one piece or more: what waits for a busy connection is sent as one.
    assert "".join(event.text for event in events if isinstance(event, TextDelta)) == "Hello there"
    assert isinstance(events[0], TurnStarted) and events[0].execution_id == result.execution_id
    assert any(isinstance(event, StatusChanged) and event.status == "running" for event in events)
    assert any(isinstance(event, UsageUpdate) for event in events)
    assert result.status == "completed"
    assert result.text == "Hello there"
    assert result.session_id == session.id
    assert result.usage is not None
    assert (result.usage.input_tokens, result.usage.output_tokens) == (12, 5)


def test_a_tool_call_and_its_result_arrive_as_events(worker):
    worker.model.reply(Call("lookup", {"target": "docs"}))
    worker.model.reply(Say("Found it."))

    async def go():
        async with AsyncOpenProgram(url=worker.url, token=worker.token) as op:
            turn = await op.session().send("look it up", permission_mode="bypass")
            events = [event async for event in turn]
            return events, await turn.result()

    events, result = asyncio.run(go())
    calls = [event for event in events if isinstance(event, ToolCall)]
    results = [event for event in events if isinstance(event, ToolResult)]
    assert [(call.name, call.arguments) for call in calls] == [("lookup", {"target": "docs"})]
    assert results and results[0].id == calls[0].id and not results[0].is_error
    assert result.text == "Found it."
    assert [call.name for call in result.tool_calls] == ["lookup"]
    assert worker.tools.ran == ["lookup"]
    # Two model requests, both counted.
    assert result.usage.input_tokens == 24


def test_a_resumed_conversation_continues_and_lists_its_messages(worker):
    worker.model.reply(Say("First reply"))
    worker.model.reply(Say("Second reply"))
    with OpenProgram(url=worker.url, token=worker.token) as op:
        first = op.session()
        first.run("one")
        worker.wait_idle(first.id)
        again = op.session(first.id)
        assert again.run("two").text == "Second reply"
        worker.wait_idle(first.id)
        messages = again.messages()
        listed = op.sessions()

    assert [(message.role, message.text) for message in messages] == [
        ("user", "one"), ("assistant", "First reply"), ("user", "two"), ("assistant", "Second reply")]
    assert first.id in [info.id for info in listed]


def test_agents_and_models_are_the_ones_settings_holds(worker):
    worker.model.reply(Say("Reviewed."))
    with OpenProgram(url=worker.url, token=worker.token) as op:
        agents = {agent.id: agent for agent in op.agents()}
        models = [model.id for model in op.models()]
        session = op.session(agent="reviewer")
        result = session.run("review", model=models[0])
        worker.wait_idle(session.id)
        listed = {info.id: info for info in op.sessions()}

    assert agents["main"].default
    assert agents["reviewer"].model == "live-worker/scripted-model"
    assert models == ["live-worker/scripted-model"]
    assert result.text == "Reviewed."
    assert listed[session.id].agent_id == "reviewer"


def test_the_client_finds_this_profiles_worker_by_itself(worker):
    worker.model.reply(Say("Found."))
    with OpenProgram(start=False) as op:
        assert op.server.get("protocol")
        assert op.session().run("hi").text == "Found."
