"""A step of a long turn counts the messages it added, not its whole history."""
from __future__ import annotations

from _thread import get_ident
import asyncio
from collections import Counter
import threading

import pytest

from openprogram.models.providers.shared.list_values import CHECK_ENV
from openprogram.models.providers.types import (
    AgentTool, AgentToolResult, AssistantMessage, EventDone, EventStart, EventToolCallEnd,
    Model, TextContent, ToolCall, ToolResultMessage, UserMessage,
)
from openprogram.runtime.agent.loop import agent_loop
from openprogram.runtime.agent.loop.driver import _default_convert_to_llm
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
from openprogram.runtime.context import request_history
from openprogram.runtime.context.token_accounting import tokens
from tests.support.histories import Story
from tests.support.request_bytes import WIRES, sent, wire_model
from tests.support.working_time import WorkingTime

STEPS = 6
SECRETS = [f"ghp_{number}aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3" for number in (10, 20, 30)]


def _reply(content, stop):
    return AssistantMessage(content=content, api="completion", provider="openai", model="m",
                            stop_reason=stop, timestamp=1)


def _run(history, model_stream):
    async def read(_call_id, args, _cancel, _update):
        return AgentToolResult(content=[TextContent(text=args["file_path"])])

    tool = AgentTool(name="read", label="read", description="read", parameters={"type": "object"}, execute=read)
    model = Model(id="m", name="m", api="completion", provider="openai", base_url="https://api.openai.com/v1",
                  context_window=10_000_000, max_tokens=1_000)

    async def run():
        stream = agent_loop(
            [UserMessage(content="go", timestamp=1)],
            AgentContext(messages=history, tools=[tool], memory_prefetch="recalled for this turn"),
            AgentLoopConfig(model=model, convert_to_llm=_default_convert_to_llm), stream_fn=model_stream,
        )
        return [event async for event in stream]

    asyncio.run(run())


def _stream(at_request):
    asked = []

    async def model_stream(_model, context, _options):
        asked.append(1)
        at_request(len(asked), context)
        call = ToolCall(id=f"c{len(asked)}", name="read", arguments={"file_path": f"/{len(asked)}"})
        done = len(asked) > STEPS
        message = _reply([TextContent(text="done")] if done else [call], "stop" if done else "toolUse")
        yield EventStart(partial=_reply([], "stop"))
        if not done:
            yield EventToolCallEnd(content_index=0, tool_call=call, partial=message)
        yield EventDone(reason=message.stop_reason, message=message)

    return model_stream


@pytest.fixture(autouse=True)
def _kept_values_are_not_worked_out_again(monkeypatch):
    monkeypatch.delenv(CHECK_ENV, raising=False)
    request_history.forget()
    yield
    request_history.forget()


def test_a_message_is_counted_once_in_a_whole_turn(monkeypatch):
    counted = Counter()
    estimate = tokens.estimate_message_tokens

    def count(message):
        if not isinstance(message, dict):
            counted[id(message)] += 1
        return estimate(message)

    monkeypatch.setattr(tokens, "estimate_message_tokens", count)
    history = Story(1, images=False).grow(600).messages
    sizes = []
    _run(list(history), _stream(lambda _number, context: sizes.append(len(context.messages))))
    assert sizes == [len(history) + 1 + 2 * step for step in range(STEPS + 1)]
    assert {counted[id(message)] for message in history} == {1}
    # The turn's own message is sent with what was recalled for it, so what
    # follows it is counted once as stored and once as sent.
    assert max(counted.values()) <= 2 and len(counted) <= sizes[-1] + 2


def _with_secrets(history):
    """``history`` with a result that shows a token in the place of every tenth message."""
    return [ToolResultMessage(tool_call_id=f"k{at}", tool_name="read", timestamp=1,
                              content=[TextContent(text=f"GITHUB_TOKEN={SECRETS[at // 10 % 3]} of file {at}")])
            if at % 10 == 5 else message for at, message in enumerate(history)]


def _calls_of_one_step(messages, wire=None, change=list):
    """Python and C calls between two requests of a turn, the body of the
    second one, made by the adapter of ``wire``, among them."""
    calls = [0]
    adapter = wire and wire_model(wire)
    history = change(Story(1, images=False, **(
        {"api": adapter.api, "provider": adapter.provider, "model": adapter.id} if adapter else {})).grow(messages).messages)

    of_the_turn: dict[int, bool] = {}

    def count(frame, event, _arg):
        thread = get_ident()
        if thread not in of_the_turn:
            while frame.f_back is not None:
                frame = frame.f_back
            # The clock of the tests looks every tenth of a second, however much the turn does.
            of_the_turn[thread] = frame.f_code is not WorkingTime._tick.__code__
        calls[0] += of_the_turn[thread] and event in ("call", "c_call")

    def at_request(number, context):
        if number == 5 and not adapter:
            threading.setprofile_all_threads(None)
        if adapter and number <= 5:
            sent(adapter, context)
        if number == 5:
            threading.setprofile_all_threads(None)
        elif number == 4:
            threading.setprofile_all_threads(count)

    try:
        _run(history, _stream(at_request))
    finally:
        threading.setprofile_all_threads(None)
    return calls[0]


@pytest.mark.parametrize("wire", [None, *WIRES])
def test_a_step_does_not_cost_more_in_a_longer_conversation(wire):
    _costs_the_same(300, 2_400, wire)


def test_a_step_does_not_cost_more_where_many_messages_hold_secrets():
    """A message is searched for secrets, and given placeholders, by the first request that holds it."""
    _costs_the_same(300, 7_200, None, _with_secrets)


def _costs_the_same(messages, more, wire, change=list):
    # A loop over the messages adds a call for each of them, at this step of every turn. What
    # another thread does meanwhile, and a file looked at again after its second, add a few
    # hundred to one turn: the same step of a further turn does without.
    short = _calls_of_one_step(messages, wire, change)
    long = []
    while len(long) < 4 and (not long or min(long) > short + 450):
        long.append(_calls_of_one_step(more, wire, change))
    assert min(long) <= short + 450, (short, long)
