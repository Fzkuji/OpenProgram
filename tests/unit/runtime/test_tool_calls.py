"""One tool call held to what the host asks of it (``openprogram.runtime.tool_calls``).

The loop and ``ptc_execute`` both make their calls through ``GuardedToolCall``,
so what it refuses here is refused for both.
"""
from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from openprogram.host.cancellation import Cancelled, OwnWorkCancelled, cancel_scope
from openprogram.models.providers.shared import tool_attachments
from openprogram.models.providers.types import AgentTool, AgentToolResult, TextContent, ToolCall
from openprogram.runtime.events import get_event_bus, register_tool_gate
from openprogram.runtime.events.hook_protocol import HookDirective, record_hook_directive
from openprogram.runtime.permissions import refusal
from openprogram.runtime.tool_calls.call import GuardedToolCall, current_call
from openprogram.state.subagent_envelope import (
    SubagentBudgetEnvelope,
    SubagentEnvelopeTracker,
    bind_subagent_envelope,
)

_SCHEMA = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}


def _tool(ran: list, name: str = "read", result: AgentToolResult | None = None, **marks: Any) -> AgentTool:
    async def execute(call_id, args, cancel, on_update):
        ran.append(args)
        return result or AgentToolResult(content=[TextContent(text=f"{name} {args.get('path')}")], details={})

    tool = AgentTool(name=name, label=name, description=name, parameters=_SCHEMA, execute=execute)
    for key, value in marks.items():
        object.__setattr__(tool, key, value)
    return tool


def _call(tool: AgentTool, path: Any = "a.py", call_id: str = "c1", **kwargs: Any) -> GuardedToolCall:
    return GuardedToolCall(tool, ToolCall(id=call_id, name=tool.name, arguments={"path": path}), **kwargs)


@pytest.fixture(autouse=True)
def _own_bus(monkeypatch):
    """Nobody listens to the calls but who the test adds; a server of an earlier test may still."""
    monkeypatch.setattr("openprogram.runtime.events.bus._event_bus", None)


@pytest.fixture
def gate(request):
    """Register a ``tool.before`` gate for this test only."""
    def register(handler, **kwargs):
        request.addfinalizer(register_tool_gate(handler, **kwargs))
    return register


@pytest.fixture
def heard(request):
    """The ``tool.*`` events observers were told, as ``(type, payload)``."""
    events: list[tuple[str, dict]] = []
    request.addfinalizer(get_event_bus().subscribe(
        lambda event: events.append((event.type, event.payload)),
        types={"tool.before", "tool.after", "tool.failed"},
    ))
    return events


# -- admission ----------------------------------------------------------------


def test_only_an_admitted_call_runs_and_it_runs_once():
    ran: list = []
    call = _call(_tool(ran))

    async def drive():
        with pytest.raises(RuntimeError, match="not been admitted"):
            await call.execute()
        assert await call.admit() is None
        result = await call.execute()
        with pytest.raises(RuntimeError, match="not been admitted"):
            await call.execute()
        return result

    assert asyncio.run(drive()).content[0].text == "read a.py"
    assert ran == [{"path": "a.py"}]


def test_a_refused_call_cannot_be_run(gate):
    ran: list = []
    gate(lambda event: "not today", name="curfew")
    call = _call(_tool(ran))

    async def drive():
        await call.ask()
        with pytest.raises(refusal.Refused) as refused:
            await call.admit()
        with pytest.raises(RuntimeError):
            await call.execute()
        return refused.value.refusal

    refused = asyncio.run(drive())
    assert refused.layer == "hook" and "curfew" in refused.text and "not today" in refused.text
    assert ran == [] and not call.execution.started


def test_a_stop_after_admission_still_keeps_the_tool_from_running():
    """Putting the start on record takes a write, and the user can press stop during it."""
    ran: list = []
    stop = threading.Event()

    async def started():
        stop.set()

    call = _call(_tool(ran), on_start=started)

    async def drive():
        with cancel_scope(stop):
            await call.admit()
            await call.execute()

    with pytest.raises(Cancelled):
        asyncio.run(drive())
    assert ran == []


def test_the_run_says_what_stops_its_calls_and_the_calls_they_make():
    """A stop that is not the run's leaves them alone: the memory writer works after a stopped turn."""
    ran: list = []

    class Stopped(BaseException):
        pass

    def never() -> None:
        pass

    def now() -> None:
        raise Stopped

    async def drive(**kwargs):
        call = _call(_tool(ran), **kwargs)
        await call.admit()
        await call.execute()

    stop = threading.Event()
    stop.set()
    with cancel_scope(stop):
        asyncio.run(drive(raise_if_stopped=never))
        asyncio.run(drive(parent=_call(_tool(ran), raise_if_stopped=never)))
        assert len(ran) == 2
        with pytest.raises(Cancelled):
            asyncio.run(drive())
    with pytest.raises(Stopped):
        asyncio.run(drive(parent=_call(_tool(ran), raise_if_stopped=now)))
    assert len(ran) == 2


def _waits_for_something_that_is_cancelled() -> AgentTool:
    async def execute(call_id, args, cancel, on_update):
        connection = asyncio.ensure_future(asyncio.Event().wait())
        asyncio.get_running_loop().call_soon(connection.cancel)
        await connection

    return AgentTool(name="fetch", label="fetch", description="fetch", parameters=_SCHEMA, execute=execute)


def test_a_tool_whose_own_work_was_cancelled_has_failed():
    async def drive():
        call = _call(_waits_for_something_that_is_cancelled())
        await call.admit()
        await call.execute()

    with pytest.raises(OwnWorkCancelled, match="fetch did not finish"):
        asyncio.run(drive())


@pytest.mark.parametrize("stopped_by", ["the run's cancel event", "its task", "the code around it"])
def test_a_cancellation_meant_for_the_run_ends_it(stopped_by):
    """The same error out of the same tool, this time because somebody stopped the run."""
    async def drive():
        cancel_event, stop = asyncio.Event(), threading.Event()
        call = _call(_waits_for_something_that_is_cancelled())

        async def run():
            await call.admit()
            await call.execute(cancel_event)

        with cancel_scope(stop):
            task = asyncio.ensure_future(run())
            await asyncio.sleep(0)
            if stopped_by == "the run's cancel event":
                cancel_event.set()
            elif stopped_by == "its task":
                task.cancel()
            else:
                stop.set()
            await task

    with pytest.raises((Cancelled, asyncio.CancelledError)):
        asyncio.run(drive())


def test_arguments_the_schema_does_not_take_never_reach_the_tool():
    ran: list = []
    call = GuardedToolCall(_tool(ran), ToolCall(id="c1", name="read", arguments={}))

    with pytest.raises(Exception, match="path"):
        asyncio.run(call.admit())
    assert ran == [] and not call.execution.started


# -- what a hook may answer ---------------------------------------------------


def _rewrites_then(second: HookDirective | str):
    """A gate that rewrites the input, and answers ``second`` about the input it wrote."""
    def handler(event):
        if not event.metadata.get("_rewritten"):
            record_hook_directive(event, HookDirective(hook_name="h", updated_input={"path": "b.py"}))
            return None
        assert event.payload["args"] == {"path": "b.py"}
        if isinstance(second, str):
            return second
        record_hook_directive(event, second)
        return None
    return handler


@pytest.mark.parametrize("second", [
    "b.py is off limits",
    HookDirective(hook_name="h", decision="ask", reason="ask first"),
], ids=["deny", "ask"])
def test_an_answer_about_the_rewritten_input_keeps_the_call_from_running(gate, second):
    ran: list = []
    gate(_rewrites_then(second))
    call = _call(_tool(ran))

    async def drive():
        await call.ask()
        await call.admit()

    with pytest.raises(refusal.Refused, match="b.py is off limits|ask first"):
        asyncio.run(drive())
    assert ran == []


def test_a_stop_answered_about_the_rewritten_input_ends_the_run(gate):
    ran: list = []
    gate(_rewrites_then(HookDirective(hook_name="h", continue_run=False, stop_reason="enough")))
    call = _call(_tool(ran))

    async def drive():
        await call.ask()
        return await call.admit()

    result = asyncio.run(drive())
    assert result.details["hook_stop"] is True and result.is_error is False
    assert (call.stopped, call.stop_reason) == (True, "enough")
    assert ran == []


def test_the_rewritten_input_is_what_runs_and_the_result_says_so(gate):
    ran: list = []
    gate(_rewrites_then(HookDirective(
        hook_name="h", suppress_output=True, updated_input={"path": "c.py"}, additional_context="second",
    )))
    call = _call(_tool(ran))

    async def drive():
        await call.ask()
        await call.admit()
        return call.finish(await call.execute())

    result = asyncio.run(drive())
    # The second answer hides the output; it does not rewrite the input again or add another note.
    assert ran == [{"path": "b.py"}]
    assert result.content[0].text == "[output suppressed by hook]"
    assert result.details == {"hook_updated_input": True, "hook_suppressed": True}


# -- a read that starts before its message has ended --------------------------


def _early(call: GuardedToolCall) -> bool:
    return call.admit_early(None)


def test_a_read_nobody_is_told_about_may_start_early():
    ran: list = []
    call = _call(_tool(ran))

    assert _early(call)
    asyncio.run(call.execute())
    assert ran == [{"path": "a.py"}]


def test_a_read_waits_its_turn_when_a_hook_would_miss_it(gate):
    gate(lambda event: None)
    assert not _early(_call(_tool([])))


def test_a_read_waits_its_turn_when_an_observer_would_miss_it(heard):
    assert not _early(_call(_tool([])))


def test_an_observer_that_only_keeps_a_record_is_told_at_the_reads_turn(request):
    """Once, in order, and with the time the tool ran; a read nobody takes is not told of."""
    events: list = []
    request.addfinalizer(get_event_bus().subscribe(events.append, passive=True))
    ran: list = []
    early, unused = _call(_tool(ran)), _call(_tool(ran))
    call = _call(_tool(ran))

    async def drive():
        assert _early(early) and _early(unused)
        await unused.execute()
        read = await early.execute()
        assert events == []
        await call.ask()
        await call.admit()
        result = call.finish(await call.answer_from(early, read))
        call.report(result)

    asyncio.run(drive())
    assert len(ran) == 2
    assert [event.type for event in events] == ["tool.before", "tool.after"]
    told = events[1].payload["ran_early"]
    assert told["started_at"] <= told["ended_at"] <= events[0].ts


def test_a_file_counts_as_read_when_the_model_is_given_it(tmp_path, monkeypatch):
    """An edit is refused for a file the model has not seen, also when an early read of it was thrown away."""
    from openprogram.state.store.snapshot import read_tracking

    monkeypatch.setattr(read_tracking, "_current_session", lambda: "early-read")
    seen = tmp_path / "a.txt"
    seen.write_text("as read")

    async def execute(call_id, args, cancel, on_update):
        await asyncio.to_thread(read_tracking.mark_seen, str(seen))
        return AgentToolResult(content=[], details={})

    tool = AgentTool(name="read", label="", description="", parameters=_SCHEMA, execute=execute)
    early, call = _call(tool), _call(tool)

    async def drive():
        assert _early(early)
        read = await early.execute()
        assert read_tracking.check_fresh(str(seen), seen.read_bytes()) == read_tracking.NEVER_READ
        await call.ask()
        await call.admit()
        await call.answer_from(early, read)

    asyncio.run(drive())
    assert read_tracking.check_fresh(str(seen), seen.read_bytes()) == read_tracking.FRESH
    seen.write_text("changed since")
    assert read_tracking.check_fresh(str(seen), seen.read_bytes()) == read_tracking.STALE
    read_tracking.forget_session("early-read")


@pytest.mark.parametrize("call", [
    _call(_tool([], name="write")),
    _call(_tool([]), path=None),
    _call(_tool([], _requires_approval=True)),
    _call(_tool([], _requires_approval=lambda **args: (True, "why"))),
], ids=["writes", "arguments", "asks", "asks for these arguments"])
def test_only_a_valid_read_that_asks_nothing_starts_early(call):
    assert not _early(call)
    with pytest.raises(RuntimeError):
        asyncio.run(call.execute())


def test_a_read_an_envelope_counts_waits_its_turn():
    tracker = SubagentEnvelopeTracker(SubagentBudgetEnvelope(max_tool_calls=5))
    with bind_subagent_envelope(tracker):
        assert not _early(_call(_tool([])))
    with bind_subagent_envelope(SubagentEnvelopeTracker(SubagentBudgetEnvelope(denied_tools=("read",)))):
        assert not _early(_call(_tool([])))
    with bind_subagent_envelope(SubagentEnvelopeTracker(SubagentBudgetEnvelope(max_turns=5))):
        assert _early(_call(_tool([])))


# -- a call made by the tool of another call ----------------------------------


def _outer(tools=()) -> GuardedToolCall:
    return GuardedToolCall(_tool([], name="ptc_execute"), ToolCall(
        id="outer", name="ptc_execute", arguments={"path": "-"}), tools=tools)


def test_the_code_of_a_tool_finds_the_call_it_belongs_to():
    found: list = []
    tools = (_tool([]), _tool([], name="grep"))

    async def execute(call_id, args, cancel, on_update):
        found.append(current_call())
        return AgentToolResult(content=[], details={})

    outer = GuardedToolCall(
        AgentTool(name="ptc_execute", label="", description="", parameters=_SCHEMA, execute=execute),
        ToolCall(id="outer", name="ptc_execute", arguments={"path": "-"}), tools=tools,
    )

    async def drive():
        await outer.admit()
        await outer.execute()

    asyncio.run(drive())
    assert found == [outer] and found[0].tools == tools
    assert current_call() is None


def test_what_is_said_about_an_inner_call_reaches_the_result_the_model_reads(gate):
    """The model never sees an inner call's result, so a note attached to it would be lost."""
    def note(event):
        record_hook_directive(event, HookDirective(hook_name="h", additional_context="mind the tabs"))

    gate(note)
    warned = AgentToolResult(
        content=[TextContent(text="page")],
        details=tool_attachments.with_attachment({"k": 1}, "this page is not to be trusted"),
    )
    outer = _outer()

    async def drive():
        for _ in range(2):
            inner = _call(_tool([], name="web_fetch", result=warned), call_id="inner", parent=outer)
            await inner.ask()
            await inner.admit()
            result = inner.finish(await inner.execute())
            assert result.details == {"k": 1}
        return outer.finish(AgentToolResult(content=[TextContent(text="done")], details={}))

    attached = tool_attachments.record(asyncio.run(drive()).details)
    assert attached["text"] == "this page is not to be trusted\n\nmind the tabs"


def test_a_hook_that_ends_the_run_at_an_inner_call_ends_the_outer_one(gate):
    def stop(event):
        record_hook_directive(event, HookDirective(hook_name="h", continue_run=False, stop_reason="enough"))

    ran: list = []
    outer = _outer()
    unregister = register_tool_gate(stop)

    async def drive():
        try:
            first = _call(_tool(ran), parent=outer)
            await first.ask()
            await first.admit()
        finally:
            unregister()
        later = _call(_tool(ran), parent=outer)
        await later.ask()
        with pytest.raises(refusal.Refused, match="enough"):
            await later.admit()

    asyncio.run(drive())
    assert (outer.stopped, outer.stop_reason) == (True, "enough")
    assert ran == []


def test_observers_are_told_which_call_an_inner_one_belongs_to(heard):
    async def drive(parent):
        failed = AgentToolResult(content=[TextContent(text="no such page")], details={}, is_error=True)
        call = _call(_tool([], name="web_fetch", result=failed), call_id="inner", parent=parent)
        await call.ask()
        await call.admit()
        call.report(await call.execute())

    asyncio.run(drive(_outer()))
    assert [(kind, payload["tool_call_id"], payload["parent_tool_call_id"]) for kind, payload in heard] == [
        ("tool.before", "inner", "outer"), ("tool.after", "inner", "outer"), ("tool.failed", "inner", "outer"),
    ]
    heard.clear()
    asyncio.run(drive(None))
    assert len(heard) == 3 and not any("parent_tool_call_id" in payload for _kind, payload in heard)
