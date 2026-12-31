"""A tool call whose arguments are no JSON object, from each provider's stream to the model's next
request, across a restart, and in Live Control."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from openprogram.models.gateway import conversion
from openprogram.models.providers.adapters.amazon_bedrock import amazon_bedrock
from openprogram.models.providers.adapters.anthropic import anthropic
from openprogram.models.providers.adapters.openai_completions import openai_completions
from openprogram.models.providers.streams.event_stream import EventStream
from openprogram.models.providers.streams.tool_arguments import read_tool_arguments
from openprogram.models.providers.types import AssistantMessage, Context, Model, SimpleStreamOptions, UserMessage
from openprogram.programs.applications.live_control.realtime import RealtimeLiveSession, call_event
from openprogram.runtime.execution.turn_record import TurnRecord, latest_place, load_turn
from tests.support.turn_records import SESSION, TURN, conversation

BROKEN = '{"path": "a.py", "content": "print("hi")"}'
TWICE = json.dumps('{"path": "a.py"}')


def _last_call(module, client, monkeypatch, api: str):
    monkeypatch.setattr(module, "_build_client", lambda *a, **k: (client, False), raising=False)
    model = Model(id="m", name="m", api=api, provider="x", base_url="https://x.test/v1")

    async def run():
        return [event async for event in module.stream_simple(
            model, Context(messages=[UserMessage(content="hi", timestamp=0)]), SimpleStreamOptions(api_key="k"))]
    events = asyncio.run(run())
    ended = [event.tool_call for event in events if event.type == "toolcall_end"]
    done = events[-1].message
    assert [block for block in done.content if block.type == "toolCall"] == (ended if done.stop_reason != "length" else [])
    return ended[-1], done


class _Items:
    """An asynchronous stream of ``items``, used as a context or read as it is."""

    def __init__(self, items, final=None):
        self._items, self._final = iter(items), final

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._items)
        except StopIteration:
            raise StopAsyncIteration from None

    async def get_final_message(self):
        raise RuntimeError("not kept")


def _anthropic(written: str, stop: str = "tool_use", whole: dict | None = None):
    usage = SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0)
    items = [
        SimpleNamespace(type="message_start", message=SimpleNamespace(id="m", usage=usage, model="m", container=None)),
        SimpleNamespace(type="content_block_start", index=0, content_block=SimpleNamespace(
            type="tool_use", id="toolu_1", name="note", input=whole or {})),
        *[SimpleNamespace(type="content_block_delta", index=0, delta=SimpleNamespace(
            type="input_json_delta", partial_json=part)) for part in (written[:9], written[9:]) if part],
        SimpleNamespace(type="content_block_stop", index=0),
        SimpleNamespace(type="message_delta", delta=SimpleNamespace(stop_reason=stop, container=None), usage=None),
        SimpleNamespace(type="message_stop"),
    ]
    return SimpleNamespace(messages=SimpleNamespace(stream=lambda **_params: _Items(items)))


def _completions(monkeypatch, written: str, finish: str = "tool_calls"):
    def chunk(text, end=None):
        delta = SimpleNamespace(index=0, id="call_1", function=SimpleNamespace(name="note", arguments=text))
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(finish_reason=end, delta=SimpleNamespace(
            reasoning_content=None, reasoning=None, content=None, tool_calls=None if end else [delta]))])

    async def create(**_params):
        return _Items([chunk(written[:9]), chunk(written[9:]), chunk("", finish)])
    monkeypatch.setattr(openai_completions._openai, "AsyncOpenAI", lambda **_options: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    return _last_call(openai_completions, None, monkeypatch, "openai-completions")


@pytest.mark.parametrize("provider", ["anthropic", "completions", "bedrock"])
def test_each_adapter_repairs_and_reports_alike(monkeypatch, provider: str) -> None:
    def call(written: str):
        if provider == "anthropic":
            return _last_call(anthropic, _anthropic(written), monkeypatch, "anthropic-messages")[0]
        if provider == "completions":
            return _completions(monkeypatch, written)[0]
        output = {"content": []}
        blocks, stream, accumulators = output["content"], EventStream(), {}
        amazon_bedrock._handle_block_start_bedrock(
            {"contentBlockIndex": 0, "start": {"toolUse": {"toolUseId": "t", "name": "note"}}},
            blocks, output, stream, accumulators)
        for part in (written[:9], written[9:]):
            amazon_bedrock._handle_block_delta_bedrock(
                {"contentBlockIndex": 0, "delta": {"toolUse": {"input": part}}}, blocks, output, stream, accumulators)
        amazon_bedrock._handle_block_stop_bedrock({"contentBlockIndex": 0}, blocks, output, stream, accumulators)
        from openprogram.models.providers.types import ToolCall
        return ToolCall.model_validate(blocks[0])

    assert call(TWICE).arguments == {"path": "a.py"} and call(TWICE).unreadable is None
    unread = call(BROKEN)
    assert unread.arguments == {} and unread.unreadable.text == BROKEN
    assert 'hi")"}' in unread.unreadable.reading_error


def test_a_server_that_sends_the_arguments_whole_is_read(monkeypatch) -> None:
    call, _done = _last_call(anthropic, _anthropic("", whole={"path": "a.py"}), monkeypatch, "anthropic-messages")
    assert call.arguments == {"path": "a.py"}


def test_a_reply_cut_off_at_its_length_limit_still_has_no_call(monkeypatch) -> None:
    _call, done = _completions(monkeypatch, '{"path": "a.p', finish="length")
    assert done.stop_reason == "length" and done.content == []


def test_a_restart_does_not_turn_unreadable_arguments_into_empty_ones() -> None:
    sessions = conversation()
    record = TurnRecord(SESSION, "e1", sessions=sessions)
    record.record_snapshot({"contract": 1})
    read = read_tool_arguments(BROKEN)
    message = AssistantMessage.model_validate({
        "role": "assistant", "api": "fake", "provider": "fake", "model": "fake", "timestamp": 1, "stop_reason": "toolUse",
        "content": [{"type": "toolCall", "id": "c1", "name": "note", **read.fields()}]}).model_dump(mode="json")
    record.record_decision(message, action_id="p1", turn=TURN)
    state = load_turn(SESSION, latest_place(SESSION, "e1", sessions=sessions), sessions=sessions)
    call = AssistantMessage.model_validate(state.last.message).content[0]
    assert call.arguments == {} and call.unreadable.reading_error == read.unreadable.reading_error


def test_a_claude_plan_conversation_is_found_again_by_what_the_agent_was_given() -> None:
    from openprogram.models.gateway.claude_plan.plan import Msg, conversation_key
    from openprogram.models.providers.streams.tool_arguments import object_arguments
    from openprogram.models.providers.types import ToolCall

    given = object_arguments(ToolCall(id="c", name="note", **read_tool_arguments(BROKEN).fields()))
    keys = {conversation_key([Msg("assistant", [{"kind": "call", "id": "c", "name": "note", "args": args}])])
            for args in (given, conversion.json_arguments(BROKEN))}
    assert len(keys) == 1


def test_live_control_does_not_act_on_arguments_it_could_not_read() -> None:
    sent: list = []

    class Backend:
        async def send_tool_result(self, call_id, output, *, respond=True):
            sent.append((call_id, output, respond))

    async def run():
        async def handle(*_args, **_kwargs):
            raise AssertionError("the call ran")
        paused, queue = asyncio.Event(), asyncio.Queue()
        paused.set()
        queue.put_nowait(call_event("c", "quick_step", '{"line": "open "Mail""}', item_id="i"))
        queue.put_nowait(None)
        await RealtimeLiveSession._tool_pump(SimpleNamespace(
            _closed=False, killswitch=SimpleNamespace(tripped=False), paused=paused, _tool_q=queue, backend=Backend(),
            _conn_gen=0, _windows=SimpleNamespace(generation=0), _handle_tool=handle, _speaking=lambda: False, _halted=False))
    asyncio.run(run())
    ((call_id, output, respond),) = sent
    assert call_id == "c" and output["ok"] is False and "Reading stopped" in output["error"] and respond
    assert call_event("c", "quick_step", '{"line": "page back"}', item_id="i").arguments == {"line": "page back"}
