"""A script stops its own Agent calls with ``cancel_scope``."""
from __future__ import annotations

import asyncio
import threading

import pytest

import openprogram
from openprogram import Agent, Cancelled, Runtime, cancel_scope, check_cancelled, run_scope


def test_check_cancelled_raises_only_once_the_bound_event_is_set():
    check_cancelled()
    stop = threading.Event()
    with cancel_scope(stop) as bound:
        assert bound is stop
        check_cancelled()
        stop.set()
        with pytest.raises(Cancelled):
            check_cancelled()
    check_cancelled()


def test_an_inner_binding_does_not_hide_the_callers_event():
    from openprogram.host.cancellation import _current_cancel

    outer, tool = threading.Event(), threading.Event()
    with cancel_scope(outer):
        token = _current_cancel.set(tool)
        try:
            outer.set()
            with pytest.raises(Cancelled):
                check_cancelled()
        finally:
            _current_cancel.reset(token)


def test_nested_scopes_cancel_when_any_event_is_set():
    first, second = threading.Event(), asyncio.Event()
    with cancel_scope(first), cancel_scope(second):
        check_cancelled()
        second.set()
        with pytest.raises(Cancelled):
            check_cancelled()


def test_an_agent_call_stops_before_its_next_model_request():
    stop = threading.Event()
    calls = []

    def call(content, model="test", response_format=None):
        calls.append(content)
        stop.set()
        return "first"

    class Writer(Agent):
        """Write."""

        def two_drafts(self) -> list[str]:
            return [self("one"), self("two")]

    with cancel_scope(stop), pytest.raises(Cancelled):
        Writer(runtime=Runtime(call=call, model="test"), tools=[]).two_drafts()
    assert len(calls) == 1


def _tool_round(*names):
    """A model that asks for ``step`` once per name, then would answer; and its requests."""
    from openprogram.models.providers.types import (
        AssistantMessage, EventDone, EventStart, TextContent, ToolCall, Usage,
    )
    requests = []

    async def stream(model, context, options=None):
        requests.append(len(context.messages))
        first = len(requests) == 1
        reply = AssistantMessage(
            content=[ToolCall(id=name, name="step", arguments={"name": name}) for name in names]
            if first else [TextContent(text="an answer nobody waits for")],
            api="completion", provider="callable", model="fake",
            stop_reason="toolUse" if first else "stop", usage=Usage(input=1000, output=200), timestamp=0,
        )
        yield EventStart(partial=reply)
        yield EventDone(reason=reply.stop_reason, message=reply)

    return stream, requests


def _runtime():
    from openprogram.models.providers.types import Model
    runtime = Runtime(model="default", max_retries=1)
    runtime.api_model = Model(id="fake", name="fake", api="completion", provider="callable", base_url="")
    return runtime


@pytest.mark.parametrize("started_as", ["called", "awaited"])
@pytest.mark.parametrize("stop_seen_by", ["the loop", "the tool", "an Agent inside the tool"])
def test_a_stop_during_a_tool_ends_the_call_around_it(stop_seen_by, started_as):
    """Whoever sees the stop first, the caller gets ``Cancelled``, never an empty answer."""
    stop = threading.Event()
    ran = []

    def step(name: str) -> str:
        """Work."""
        ran.append(name)
        stop.set()
        if stop_seen_by == "the tool":
            check_cancelled()
        elif stop_seen_by == "an Agent inside the tool":
            return Agent(tools=[], runtime=Runtime(call=lambda *_a, **_k: "inner"))("inside")
        return name

    stream, requests = _tool_round("first", "second")
    runtime = _runtime()
    try:
        agent = Agent(tools=[step], runtime=runtime)
        with cancel_scope(stop), pytest.raises(Cancelled):
            if started_as == "called":
                agent("go", stream_fn=stream)
            else:
                asyncio.run(agent.arun("go", stream_fn=stream))
    finally:
        runtime.close()
    assert ran == ["first"]
    assert len(requests) == 1


@pytest.mark.parametrize("cancelled", ["by a scope of its own", "by its library"])
def test_what_is_cancelled_inside_a_tool_does_not_end_the_call_around_it(cancelled):
    """Nobody stopped the call: the tool failed, and the model reads that it did."""
    async def step(name: str) -> str:
        """Work."""
        if cancelled == "by its library":
            connection = asyncio.ensure_future(asyncio.Event().wait())
            asyncio.get_running_loop().call_soon(connection.cancel)
            await connection
        with cancel_scope(threading.Event()) as given_up:
            given_up.set()
            check_cancelled()
        return name

    stream, requests = _tool_round("first", "second")
    runtime = _runtime()
    try:
        answer = Agent(tools=[step], runtime=runtime)("go", stream_fn=stream)
    finally:
        runtime.close()
    assert answer == "an answer nobody waits for"
    assert requests == [1, 4]


def test_a_reply_whose_own_connection_was_cancelled_is_asked_for_again():
    """Cancelled by nobody's stop, it failed; what had arrived of it is not the answer."""
    from openprogram.models.providers.types import AssistantMessage, EventDone, EventStart, TextContent
    requests = []

    async def stream(model, context, options=None):
        requests.append(1)
        text = "half a" if len(requests) == 1 else "the whole answer"
        reply = AssistantMessage(content=[TextContent(text=text)], api="completion", provider="callable",
                                 model="fake", stop_reason="stop", timestamp=0)
        yield EventStart(partial=reply)
        if len(requests) == 1:
            raise asyncio.CancelledError()
        yield EventDone(reason="stop", message=reply)

    runtime = _runtime()
    runtime.max_retries = 2
    try:
        assert Agent(tools=[], runtime=runtime)("go", stream_fn=stream) == "the whole answer"
    finally:
        runtime.close()
    assert len(requests) == 2


def test_a_stopped_call_keeps_what_it_did_and_used_on_its_record(tmp_path):
    from openprogram.state.store import SessionNodeWriter, SessionStore, session_scope

    stop = threading.Event()

    def step(name: str) -> str:
        """Work."""
        stop.set()
        return name

    stream, _requests = _tool_round("first", "second")
    runtime = _runtime()
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s", "main")
    try:
        with session_scope(store, "s"), cancel_scope(stop), pytest.raises(Cancelled):
            Agent(tools=[step], runtime=runtime)("go", stream_fn=stream)
    finally:
        runtime.close()

    call = next(node for node in SessionNodeWriter(store, "s").load().nodes.values() if node.role == "llm")
    assert (call.output, call.metadata["status"]) == ("", "cancelled")
    assert (call.metadata["usage"]["input_tokens"], call.metadata["usage"]["output_tokens"]) == (1000, 200)
    assert [(block["type"], block["tool_call_id"]) for block in call.metadata["blocks"]] == [("tool", "first")]


def test_cancel_scope_is_public():
    assert "cancel_scope" in openprogram.__all__
    assert openprogram.cancel_scope is cancel_scope


def test_run_scope_says_true_names_no_folder():
    with pytest.raises(TypeError, match="names no folder"):
        with run_scope(True):  # type: ignore[arg-type]
            pass
