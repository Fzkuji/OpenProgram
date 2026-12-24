"""Calls of one message that run side by side: asked once each, answered in order, kept on record at a stop."""
from __future__ import annotations

import asyncio
from collections import Counter

import pytest

from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    TextContent,
    ToolCall,
)
from openprogram.runtime.agent.loop import tool_dispatch
from openprogram.runtime.agent.loop.tool_dispatch import _dispatch_tool_calls
from openprogram.runtime.events import get_event_bus
from openprogram.runtime.events.hook_protocol import HookDirective, record_hook_directive


def _tool(name, execute, **marks):
    tool = AgentTool(name=name, label=name, description=name, execute=execute,
                     parameters={"type": "object", "properties": {}})
    for key, value in marks.items():
        object.__setattr__(tool, key, value)
    return tool


def _message(*calls):
    return AssistantMessage(
        content=[ToolCall(id=f"c{i}", name=name, arguments=args) for i, (name, args) in enumerate(calls)],
        api="openai-completions", provider="openai", model="m", stop_reason="toolUse", timestamp=0,
    )


class _Events:
    def __init__(self):
        self.seen = []

    def push(self, event):
        self.seen.append(event)

    def of(self, kind):
        return [event for event in self.seen if event.type == kind]


def _run(tools, message, **options):
    events = _Events()
    out = asyncio.run(_dispatch_tool_calls(tools, message, None, events, **options))
    return [(r.tool_call_id, r.content[0].text, r.is_error) for r in out["tool_results"]], events


async def _echo(_call_id, args, _cancel, _update):
    return AgentToolResult(content=[TextContent(text=f"read {args['x']}")])


@pytest.fixture(autouse=True)
def _no_kept_reads():
    from openprogram.runtime.agent.loop.tool_cache import reset_session_tool_cache

    reset_session_tool_cache()


@pytest.fixture
def gate():
    """Subscribes a ``tool.before`` gate and counts how often each call is asked."""
    asked: Counter[str] = Counter()
    leave = []

    def subscribe(answer):
        def ask(event):
            if not event.metadata.get("_rewritten"):
                asked[event.payload["tool_call_id"]] += 1
            return answer(event)

        leave.append(get_event_bus().subscribe_gate("tool.before", ask, name="g"))
        return asked

    yield subscribe
    for unsubscribe in leave:
        unsubscribe()


READS = [("read", {"x": 0}), ("read", {"x": 1}), ("read", {"x": 2})]
ONCE = {"c0": 1, "c1": 1, "c2": 1}


def test_a_refused_read_in_a_group_is_asked_about_once(gate):
    asked = gate(lambda event: "no" if event.payload["args"]["x"] == 1 else None)
    results, events = _run([_tool("read", _echo)], _message(*READS))
    assert asked == ONCE
    assert [(call, error) for call, _text, error in results] == [("c0", False), ("c1", True), ("c2", False)]
    assert [event.tool_call_id for event in events.of("tool_execution_start")] == ["c0", "c1", "c2"]


def test_a_read_rewritten_in_a_group_is_rewritten_once(gate):
    def rewrite(event):
        if event.payload["args"]["x"] == 1 and not event.metadata.get("_rewritten"):
            record_hook_directive(event, HookDirective(hook_name="g", updated_input={"x": 7}))

    asked = gate(rewrite)
    results, events = _run([_tool("read", _echo)], _message(*READS))
    assert asked == ONCE
    assert [text for _call, text, _error in results] == ["read 0", "read 7", "read 2"]
    assert [event.args["x"] for event in events.of("tool_execution_start")] == [0, 7, 2]


def test_a_read_that_needs_an_answer_leaves_the_group_and_has_its_permission_checked_when_it_runs(gate):
    asked = gate(lambda event: None)
    checks, waits = [], []

    async def preflight(call_id, _args, **_kwargs):
        checks.append(call_id)

    tool = _tool("read", _echo, _permission_preflight=preflight,
                 _interaction_manifest=lambda _id, args: {"kind": "approval"} if args["x"] == 1 else None)

    async def safe_point(kind, payload):
        if kind == "tool.before" and payload["pre_wait"]:
            waits.append((payload["tool_call_id"], checks.count("c1")))
            payload["preapproved_wait_id"] = "w1"
        return False

    results, _events = _run([tool], _message(*READS), safe_point_hook=safe_point)
    assert asked == ONCE
    assert waits == [("c1", 2)]
    assert [text for _call, text, _error in results] == ["read 0", "read 1", "read 2"]


def test_a_call_carried_out_of_a_group_counts_the_failures_of_that_group(gate):
    """The second call equals the first, which fails for the second time while it waits."""
    from openprogram.runtime.agent.loop.failure_policy import repeat_key

    asked = gate(lambda event: "no" if event.payload["tool_call_id"] == "c1" else None)
    ran = []

    async def fails(call_id, args, _cancel, _update):
        ran.append(call_id)
        return AgentToolResult(content=[TextContent(text="gone")], is_error=True)

    results, _events = _run(
        [_tool("read", fails)], _message(("read", {"x": 0}), ("read", {"x": 0})),
        repeat_failures={repeat_key("read", {"x": 0}): 1},
    )
    assert asked == {"c0": 1, "c1": 1}
    assert ran == ["c0"]
    assert results[1][1].startswith("Not run")


def _overlapping(names, *, limit=None):
    """Tools whose calls end only once ``limit`` of them run at the same time; and the most that did."""
    state = {"now": 0, "most": 0}
    met = asyncio.Event()

    async def execute(_call_id, args, _cancel, _update):
        state["now"] += 1
        state["most"] = max(state["most"], state["now"])
        if limit is not None:
            if state["now"] == limit:
                met.set()
            await asyncio.wait_for(met.wait(), 5)
        await asyncio.sleep(0)
        state["now"] -= 1
        return AgentToolResult(content=[TextContent(text=f"read {args['x']}")])

    return [_tool(name, execute) for name in names], state


@pytest.mark.parametrize("name", ["web_fetch", "web_search"])
def test_web_lookups_of_one_message_run_together_and_answer_in_order(name):
    tools, state = _overlapping([name], limit=4)
    results, _events = _run(tools, _message(*[(name, {"x": i}) for i in range(4)]))
    assert state["most"] == 4
    assert [text for _call, text, _error in results] == [f"read {i}" for i in range(4)]


def test_no_more_than_four_web_lookups_run_at_once():
    tools, state = _overlapping(["web_fetch"])
    results, _events = _run(tools, _message(*[("web_fetch", {"x": i}) for i in range(7)]))
    assert state["most"] == 4
    assert [text for _call, text, _error in results] == [f"read {i}" for i in range(7)]


@pytest.mark.parametrize("name", ["agent", "bash", "write"])
def test_calls_with_effects_still_run_one_at_a_time(name):
    tools, state = _overlapping([name])
    _run(tools, _message(*[(name, {"x": i}) for i in range(3)]))
    assert state["most"] == 1


def test_a_web_lookup_that_needs_an_answer_runs_alone(gate):
    asked = gate(lambda event: None)
    tools, state = _overlapping(["web_fetch"])
    object.__setattr__(tools[0], "_interaction_manifest", lambda _id, _args: {"kind": "approval"})

    async def safe_point(kind, payload):
        if kind == "tool.before":
            payload["preapproved_wait_id"] = "w1"
        return False

    _run(tools, _message(*[("web_fetch", {"x": i}) for i in range(3)]), safe_point_hook=safe_point)
    assert state["most"] == 1
    assert asked == ONCE


def test_a_web_lookup_is_not_a_read_to_anyone_else():
    """Early starts, the read cache, Auto mode and sub-agent limits go by ``reads_only``."""
    from openprogram.runtime.agent.loop.tool_dispatch import SpeculativeReadPool
    from openprogram.runtime.tool_calls import limits

    async def run():
        tools, _state = _overlapping(["web_fetch"])
        assert limits.runs_beside_others(tools[0], {}) and not limits.reads_only(tools[0], {})
        return SpeculativeReadPool(tools).maybe_submit(ToolCall(id="c0", name="web_fetch", arguments={}))

    assert asyncio.run(run()) is False


def _stopped_group(safe_point=None):
    """Cancels a group whose first call has ended; returns its events.

    Of web lookups: a read's result is also kept in a thread, which this could not wait for.
    """
    events = _Events()

    async def run():
        ended = asyncio.Event()

        async def execute(call_id, args, _cancel, _update):
            if call_id == "c0":
                asyncio.get_running_loop().call_soon(ended.set)
                return AgentToolResult(content=[TextContent(text="first page")])
            await asyncio.Event().wait()

        task = asyncio.create_task(_dispatch_tool_calls(
            [_tool("web_fetch", execute)], _message(("web_fetch", {"x": 0}), ("web_fetch", {"x": 1})), None, events,
            safe_point_hook=safe_point,
        ))
        await ended.wait()
        for _ in range(20):  # the ended call's task finishes; its group still waits for the other
            await asyncio.sleep(0)
        task.cancel("stop")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 5)

    asyncio.run(run())
    return events


def test_a_stop_while_a_group_runs_keeps_the_result_of_the_call_that_had_ended():
    recorded = []

    async def safe_point(kind, payload):
        if kind == "tool.after":
            recorded.append((payload["tool_call_id"], payload["outcome"], payload["defer_stop"]))
        return False

    events = _stopped_group(safe_point)
    ends = {event.tool_call_id: event for event in events.of("tool_execution_end")}
    assert ends["c0"].outcome == "completed" and ends["c0"].result.content[0].text == "first page"
    assert ends["c1"].outcome == "cancelled"
    assert [event.message.tool_call_id for event in events.of("message_end")] == ["c0"]
    assert recorded == [("c0", "completed", True)]


@pytest.mark.parametrize("waits_for", ["hook", "verifier"])
@pytest.mark.parametrize("calls", [1, 2])
def test_a_stop_while_a_result_is_looked_at_keeps_it(monkeypatch, waits_for, calls):
    from openprogram.runtime import verification

    entered, recorded, events = asyncio.Event(), [], _Events()

    async def forever(*_args, **_options):
        entered.set()
        await asyncio.Event().wait()

    async def safe_point(kind, payload):
        if kind == "tool.after":
            recorded.append((payload["tool_call_id"], payload["outcome"], payload["defer_stop"]))
        return False

    async def execute(call_id, _args, _cancel, _update):
        return AgentToolResult(content=[TextContent(text=f"done {call_id}")])

    name = "web_fetch" if waits_for == "hook" else "edit"
    if waits_for == "hook":
        dispose = get_event_bus().subscribe_gate("tool.finished", forever)
    else:
        monkeypatch.setattr(verification, "run_post_edit_verifiers", forever)

    async def run():
        task = asyncio.create_task(_dispatch_tool_calls(
            [_tool(name, execute)], _message(*[(name, {"x": i}) for i in range(calls)]), None, events,
            safe_point_hook=safe_point))
        await asyncio.wait_for(entered.wait(), 10)
        for _ in range(20):  # a verifier starts beside the call; the call's record then waits for it
            await asyncio.sleep(0)
        task.cancel("stop")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 5)

    try:
        asyncio.run(run())
    finally:
        if waits_for == "hook":
            dispose()
    first = events.of("tool_execution_end")[0]
    assert (first.tool_call_id, first.outcome, first.result.content[0].text) == ("c0", "completed", "done c0")
    assert events.of("message_end")[0].message.tool_call_id == "c0"
    assert recorded[0] == ("c0", "completed", True)


def test_a_record_that_hangs_or_fails_does_not_hold_up_the_stop(monkeypatch):
    async def hangs(kind, _payload):
        if kind == "tool.after":
            await asyncio.Event().wait()
        return False

    async def fails(kind, _payload):
        if kind == "tool.after":
            raise RuntimeError("no store")
        return False

    assert tool_dispatch._KEEP_AT_STOP_S < 1  # the second cut comes after a second
    monkeypatch.setattr(tool_dispatch, "_KEEP_AT_STOP_S", 0.01)
    for safe_point in (hangs, fails):
        assert "c1" in [event.tool_call_id for event in _stopped_group(safe_point).of("tool_execution_end")]


@pytest.mark.parametrize(("name", "effect", "parallel"), [
    ("read", "write_parameter", False),
    ("read", "written_paths", False),
    ("bash", "mutator", False),
    ("read", "lookup", True),
])
def test_parallel_lookups_do_not_authorize_read_reuse_or_override_a_write(monkeypatch, name, effect, parallel):
    """A read name alone does not authorize a cache hit or a speculative result."""
    from openprogram.runtime.agent.loop import tool_cache
    from openprogram.runtime.permissions import tool_profiles

    monkeypatch.setenv("OPENPROGRAM_TOOL_CACHE", "1")
    tools, state = _overlapping([name], limit=2 if parallel else None)
    if effect == "write_parameter":
        object.__setattr__(tools[0], "_path_params", {"path": "write"})
    profile = tool_profiles.ToolProfile(
        reads_only=lambda _: effect != "lookup",
        runs_beside_others=lambda _: True,
        written_paths=(lambda args: [args["path"]]) if effect == "written_paths" else None,
    )
    monkeypatch.setitem(tool_profiles._profiles, name, profile)
    reused = []

    async def cache_access(*_args):
        reused.append("cache")

    class EarlyReads:
        async def consume(self, *_args):
            reused.append("speculation")

        async def cancel_all(self):
            pass

    cache = tool_cache.get_session_tool_cache()
    monkeypatch.setattr(cache, "aget", cache_access)
    monkeypatch.setattr(cache, "aput", cache_access)
    calls = [(name, {"x": i, "path": f"file-{i}"}) for i in range(2)]
    results, _events = _run(tools, _message(*calls), speculative_pool=EarlyReads())
    assert results == [("c0", "read 0", False), ("c1", "read 1", False)]
    assert state["most"] == (2 if parallel else 1)
    assert reused == []


@pytest.mark.parametrize("approval", ["tool", "manifest", "granted", "policy"])
def test_a_read_requiring_approval_cannot_be_answered_by_an_earlier_read(monkeypatch, approval):
    from openprogram.runtime.agent.loop import tool_cache
    from openprogram.runtime.agent.turns import request
    from openprogram.runtime.tool_calls import limits
    from openprogram.state.trace_context import register_span_sink

    monkeypatch.setenv("OPENPROGRAM_TOOL_CACHE", "1")
    tool = _tool("read", _echo)
    if approval == "tool":
        object.__setattr__(tool, "_requires_approval", True)
    elif approval == "policy":
        object.__setattr__(tool, "_permission_managed", True)
        monkeypatch.setattr(request, "get_turn_request", lambda: object())
        monkeypatch.setattr(limits, "refused_unasked", lambda *_: object())
    else:
        object.__setattr__(tool, "_interaction_manifest", lambda *_: {"kind": "approval"})

    async def safe_point(kind, payload):
        if kind == "tool.before" and approval == "granted":
            payload["preapproved_wait_id"] = "grant-for-this-call"
        return False

    async def hit(*_args):
        return AgentToolResult(content=[TextContent(text="earlier result")])

    monkeypatch.setattr(tool_cache.get_session_tool_cache(), "aget", hit)
    spans = []
    unsubscribe = register_span_sink(spans.append)
    try:
        results, events = _run([tool], _message(("read", {"x": 1})), safe_point_hook=safe_point)
    finally:
        unsubscribe()
    assert results == [("c0", "read 1", False)]
    executed = [span["attributes"] for span in spans if span["name"] == "gen_ai.execute_tool"]
    assert [attributes["gen_ai.tool.call.id"] for attributes in executed] == ["c0"]
    assert executed[0]["gen_ai.tool.is_error"] is False
    assert events.of("tool_execution_start")[0].occurrence_id == events.of("tool_execution_end")[0].occurrence_id
