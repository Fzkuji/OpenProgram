"""Wave 2B unit tests: call-id approval keying, async fail-closed EventBus, and parallel read dispatch."""
from __future__ import annotations

import asyncio
import threading

import pytest

from openprogram.host.cancellation import Cancelled, cancel_scope
from openprogram.models.providers.failures.errors import raise_if_cancelled
from openprogram.models.providers.streams.event_stream import EventStream
from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    TextContent,
    ToolCall,
    Usage,
)
from openprogram.runtime.agent.loop.tool_dispatch import _dispatch_tool_calls
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.events.bus import Event, create_event_bus, make_event
from openprogram.runtime.permissions.approvals.approval import (
    _escalation_granted,
    _grant_escalation,
    wrap_with_approval,
)


def _turn_req(mode: str = "auto") -> TurnRequest:
    return TurnRequest(
        session_id="s1",
        user_msg_id="u1",
        user_text="hi",
        agent_id="main",
        source="web",
        authority_tier="owner",
        interaction="interactive",
        permission_mode=mode,
    )


def test_call_id_keyed_live_permission_and_approval_do_not_clobber(monkeypatch):
    monkeypatch.setattr("openprogram.runtime.permissions.approvals.approval._escalation_needed", lambda *_a: False)

    seen_calls: list[str] = []

    async def _exec(call_id, args, _cancel, _on_update):
        seen_calls.append(f"{call_id}:{args['path']}")
        return AgentToolResult(content=[TextContent(text=f"ok:{args['path']}")], details={})

    base_tool = AgentTool(
        name="read",
        label="read",
        description="Read a file",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        execute=_exec,
    )
    wrapped = wrap_with_approval(base_tool, _turn_req("default"), lambda _e: None, _live=True)

    async def _run():
        await wrapped._permission_preflight("call_1", {"path": "a.txt"})
        await wrapped._permission_preflight("call_2", {"path": "b.txt"})
        r1, r2 = await asyncio.gather(
            wrapped.execute("call_1", {"path": "a.txt"}, None, None),
            wrapped.execute("call_2", {"path": "b.txt"}, None, None),
        )
        return r1, r2

    r1, r2 = asyncio.run(_run())
    assert r1.is_error is False and r1.content[0].text == "ok:a.txt"
    assert r2.is_error is False and r2.content[0].text == "ok:b.txt"
    assert set(seen_calls) == {"call_1:a.txt", "call_2:b.txt"}


def test_session_escalations_store_and_query():
    _grant_escalation("sess-esc", {"command": "id"})
    assert _escalation_granted("sess-esc", {"command": "id"}) is True
    assert _escalation_granted("sess-esc", {"command": "rm"}) is False


def test_event_bus_fail_closed_lanes_and_async_offload():
    bus = create_event_bus()
    caller_thread = threading.current_thread().name
    gate_threads: list[str] = []

    def bad_fail_open(_ev: Event):
        raise RuntimeError("boom open")

    def bad_fail_closed(_ev: Event):
        raise RuntimeError("boom closed")

    def slow_sync_gate(_ev: Event):
        gate_threads.append(threading.current_thread().name)
        return None

    bus.subscribe_gate("tool.before", bad_fail_open, name="open-hook", fail_closed=False)
    ev = make_event("tool.before", "agent", {"tool": "bash"})
    open_out = bus.emit_gate(ev)
    assert open_out.allowed is True

    bus.subscribe_gate("tool.before", bad_fail_closed, name="closed-hook", fail_closed=True)
    closed_out = bus.emit_gate(ev)
    assert closed_out.allowed is False
    assert "closed-hook" in closed_out.sources
    assert any("fail-closed" in r for r in closed_out.reasons)

    # Async gate dispatch runs sync gates off MainThread and enforces mid-gate timeout
    bus2 = create_event_bus()
    bus2.subscribe_gate("tool.before", slow_sync_gate, name="sync-gate", fail_closed=False)

    async def stalled_async_gate(_ev: Event):
        await asyncio.Future()
        return None

    bus2.subscribe_gate("tool.before", stalled_async_gate, name="hung-closed", fail_closed=True)

    async def _run_async():
        return await bus2.emit_gate_async(ev, timeout_s=0.001)

    async_out = asyncio.run(_run_async())
    assert len(gate_threads) == 1
    assert gate_threads[0] != caller_thread
    assert async_out.allowed is False
    assert "hung-closed" in async_out.sources

    # Re-entrant fail-closed gate denies instead of fail-open
    bus3 = create_event_bus()

    def reentrant_trigger(_ev: Event):
        nested = bus3.emit_gate(ev)
        assert nested.allowed is False
        return "denied inner" if not nested.allowed else None

    bus3.subscribe_gate("tool.before", reentrant_trigger, name="sec", fail_closed=True)
    assert bus3.emit_gate(ev).allowed is False


def test_parallel_read_only_batch_runs_concurrently_and_commits_in_index_order():
    entered: list[str] = []
    all_three_inside = asyncio.Event()
    observed_occ_ids: dict[str, str] = {}
    exec_order_barrier: list[str] = []

    async def _read_exec(call_id, args, _cancel, _on_update):
        from openprogram.runtime.agent.scopes.state import _current_tool_call_occurrence_id

        entered.append(call_id)
        observed_occ_ids[call_id] = _current_tool_call_occurrence_id.get() or ""
        if len(entered) == 3:
            all_three_inside.set()
        # Every concurrent call MUST wait on all 3 having entered before returning.
        # If dispatched sequentially, this would deadlock/timeout!
        await asyncio.wait_for(all_three_inside.wait(), timeout=2.0)
        return AgentToolResult(content=[TextContent(text=f"content:{args['path']}")], details={})

    async def _write_exec(call_id, args, _cancel, _on_update):
        exec_order_barrier.append(f"write:{call_id}")
        return AgentToolResult(content=[TextContent(text="wrote")], details={})

    read_tool = AgentTool(
        name="read",
        label="read",
        description="Read file",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        execute=_read_exec,
    )
    write_tool = AgentTool(
        name="write",
        label="write",
        description="Write file",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        execute=_write_exec,
    )

    assistant_msg = AssistantMessage(
        role="assistant",
        content=[
            ToolCall(id="r1", name="read", arguments={"path": "1.txt"}),
            ToolCall(id="r2", name="read", arguments={"path": "2.txt"}),
            ToolCall(id="r3", name="read", arguments={"path": "3.txt"}),
            ToolCall(id="w1", name="write", arguments={"path": "out.txt"}),
        ],
        api="openai-completions",
        provider="openai",
        model="gpt-5",
        usage=Usage(),
        stop_reason="toolUse",
        timestamp=0,
    )

    ev_stream = EventStream()
    safe_after_indices: list[int] = []

    async def _safe_point(name, payload):
        if name == "tool.after":
            safe_after_indices.append(payload["next_tool_index"])
        return False

    res = asyncio.run(
        _dispatch_tool_calls(
            [read_tool, read_tool, read_tool, write_tool],
            assistant_msg,
            cancel_event=None,
            ev_stream=ev_stream,
            safe_point_hook=_safe_point,
        )
    )
    tool_results = res["tool_results"]
    assert [tr.tool_call_id for tr in tool_results] == ["r1", "r2", "r3", "w1"]
    assert [tr.content[0].text for tr in tool_results] == [
        "content:1.txt",
        "content:2.txt",
        "content:3.txt",
        "wrote",
    ]
    assert safe_after_indices == [1, 2, 3, 4]
    assert len(set(observed_occ_ids.values())) == 3
    assert all(v.startswith("occ_") for v in observed_occ_ids.values())
    assert exec_order_barrier == ["write:w1"]


def test_parallel_batch_commits_all_outcomes_when_pause_requested_and_tracks_repeat_failures():
    import contextvars
    from openprogram.runtime.events.hook_handlers import make_prompt_gate, _shutdown_prompt_gate_executor

    async def _flaky_read(call_id, args, signal=None, on_update=None):
        if args.get("fail"):
            return AgentToolResult(content=[TextContent(text="boom")], is_error=True)
        return AgentToolResult(content=[TextContent(text=f"ok:{args['path']}")])

    read_tool = AgentTool(
        name="read",
        label="read",
        description="Read file",
        parameters={"type": "object", "properties": {"path": {"type": "string"}, "fail": {"type": "boolean"}}, "required": ["path"]},
        execute=_flaky_read,
    )

    assistant_msg = AssistantMessage(
        role="assistant",
        content=[
            ToolCall(id="c1", name="read", arguments={"path": "x.txt", "fail": True}),
            ToolCall(id="c2", name="read", arguments={"path": "x.txt", "fail": True}),
            ToolCall(id="c3", name="read", arguments={"path": "y.txt", "fail": False}),
        ],
        api="openai-completions",
        provider="openai",
        model="gpt-5",
        usage=Usage(),
        stop_reason="toolUse",
        timestamp=0,
    )
    ev_stream = EventStream()
    after_calls: list[tuple[str, bool]] = []

    async def _pause_on_first_after(kind, payload):
        if kind == "tool.after":
            after_calls.append((payload["tool_call_id"], bool(payload.get("defer_stop", False))))
            if payload["tool_call_id"] == "c1":
                return True
        return False

    events: list = []

    async def _run():
        task = asyncio.create_task(
            _dispatch_tool_calls(
                [read_tool, read_tool, read_tool],
                assistant_msg,
                cancel_event=None,
                ev_stream=ev_stream,
                safe_point_hook=_pause_on_first_after,
            )
        )
        res = await task
        ev_stream.end(res)
        async for ev in ev_stream:
            events.append(ev)
        return res

    repeat_failures: dict = {}
    res = asyncio.run(_run())
    # All 3 calls ran in parallel and all 3 outcomes were committed cleanly even though c1 paused
    assert [tr.tool_call_id for tr in res["tool_results"]] == ["c1", "c2", "c3"]
    assert res["stop_at_safe_point"] is True
    assert after_calls == [("c1", True), ("c2", True), ("c3", False)]
    starts = [e.tool_call_id for e in events if getattr(e, "type", None) == "tool_execution_start"]
    ends = [e.tool_call_id for e in events if getattr(e, "type", None) == "tool_execution_end"]
    assert starts == ends == ["c1", "c2", "c3"]
    assert next(iter(repeat_failures.values()), None) is None  # repeat_failures passed by default {}

    # Now pass explicit repeat_failures dict across two identical failing calls in one batch
    failures: dict = {}
    msg2 = AssistantMessage(
        role="assistant",
        content=[
            ToolCall(id="f1", name="read", arguments={"path": "dup.txt", "fail": True}),
            ToolCall(id="f2", name="read", arguments={"path": "dup.txt", "fail": True}),
        ],
        api="openai-completions",
        provider="openai",
        model="gpt-5",
        usage=Usage(),
        stop_reason="toolUse",
        timestamp=0,
    )
    asyncio.run(_dispatch_tool_calls([read_tool, read_tool], msg2, None, EventStream(), repeat_failures=failures))
    assert list(failures.values()) == [2]

    # Lookahead pausing on r2 before tool.before does not emit dangling ToolStart
    events2: list = []
    ev_stream2 = EventStream()

    async def _pause_on_second_before(kind, payload):
        if kind == "tool.before" and payload["tool_call_id"] == "c2":
            assert payload.get("batch_member") is True
            return True
        return False

    async def _run_pause_lookahead():
        r = await _dispatch_tool_calls(
            [read_tool, read_tool],
            AssistantMessage(
                role="assistant",
                content=[
                    ToolCall(id="c1", name="read", arguments={"path": "1.txt"}),
                    ToolCall(id="c2", name="read", arguments={"path": "2.txt"}),
                ],
                api="openai-completions",
                provider="openai",
                model="gpt-5",
                usage=Usage(),
                stop_reason="toolUse",
                timestamp=0,
            ),
            None,
            ev_stream2,
            safe_point_hook=_pause_on_second_before,
        )
        ev_stream2.end(r)
        async for ev in ev_stream2:
            events2.append(ev)
        return r

    res2 = asyncio.run(_run_pause_lookahead())
    assert res2["stop_at_safe_point"] is True
    assert [tr.tool_call_id for tr in res2["tool_results"]] == ["c1"]
    assert [e.tool_call_id for e in events2 if getattr(e, "type", None) == "tool_execution_start"] == ["c1"]
    assert [e.tool_call_id for e in events2 if getattr(e, "type", None) == "tool_execution_end"] == ["c1"]

    # make_prompt_gate preserves ContextVar into executor thread and cleans up via shutdown
    cvar: contextvars.ContextVar[str] = contextvars.ContextVar("prompt_gate_ctx", default="unset")
    seen_ctx: list[str] = []
    import openprogram.models.providers.streaming.background_llm as bg_mod
    orig_build = bg_mod.build_background_llm
    try:
        bg_mod.build_background_llm = lambda **kw: (lambda sys_p, user_p: (seen_ctx.append(cvar.get()), '{"ok": true}')[1])
        gate = make_prompt_gate("judge $ARGUMENTS")
        tok = cvar.set("req-42")
        try:
            assert gate(make_event("tool.before", "agent", {"tool": "read"})) is None
        finally:
            cvar.reset(tok)
        assert seen_ctx == ["req-42"]
    finally:
        bg_mod.build_background_llm = orig_build
        _shutdown_prompt_gate_executor()


def test_a_finished_read_is_on_record_while_a_slower_one_beside_it_runs():
    """The second read ends only once the first one's result is recorded and shown."""
    recorded: list[str] = []
    shown: list[str] = []

    async def body():
        first_recorded = asyncio.Event()

        async def _read(call_id, args, signal=None, on_update=None):
            if args["path"] == "slow.txt":
                await asyncio.wait_for(first_recorded.wait(), 10)
            return AgentToolResult(content=[TextContent(text=args["path"])])

        async def _safe_point(kind, payload):
            if kind == "tool.after":
                recorded.append(payload["tool_call_id"])
                first_recorded.set()
            return False

        class _Stream:
            def push(self, event):
                if event.type == "tool_execution_end":
                    shown.append(event.tool_call_id)

        read_tool = AgentTool(
            name="read", label="read", description="Read file", execute=_read,
            parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        )
        message = AssistantMessage(
            role="assistant",
            content=[ToolCall(id=f"c{number}", name="read", arguments={"path": path})
                     for number, path in enumerate(("quick.txt", "slow.txt", "third.txt"), 1)],
            api="openai-completions", provider="openai", model="gpt-5", usage=Usage(),
            stop_reason="toolUse", timestamp=0,
        )
        return await _dispatch_tool_calls([read_tool], message, cancel_event=None, ev_stream=_Stream(),
                                          safe_point_hook=_safe_point)

    execution = asyncio.run(body())
    assert [result.content[0].text for result in execution["tool_results"]] == ["quick.txt", "slow.txt", "third.txt"]
    assert recorded == shown == ["c1", "c2", "c3"], "in call order, though c3 ended before c2"


def test_a_stop_that_ends_a_batch_keeps_the_reads_that_had_finished_on_record():
    """One read finishes and the stop arrives before the read beside it starts."""
    stop = threading.Event()
    ran: list[str] = []
    recorded: list[tuple[str, str, bool]] = []
    ends: list[tuple[str, str]] = []

    first_ran = asyncio.Event()

    async def _read(call_id, args, signal=None, on_update=None):
        ran.append(args["path"])
        stop.set()
        first_ran.set()
        return AgentToolResult(content=[TextContent(text="first page")])

    read_tool = AgentTool(
        name="read", label="read", description="Read file", execute=_read,
        parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    )
    message = AssistantMessage(
        role="assistant",
        content=[
            ToolCall(id="c1", name="read", arguments={"path": "a.txt"}),
            ToolCall(id="c2", name="read", arguments={"path": "b.txt"}),
        ],
        api="openai-completions", provider="openai", model="gpt-5", usage=Usage(),
        stop_reason="toolUse", timestamp=0,
    )

    async def _safe_point(kind, payload):
        if kind == "tool.started" and payload["tool_call_id"] == "c2":
            await first_ran.wait()
        if kind == "tool.after":
            recorded.append((payload["tool_call_id"], payload["outcome"], payload["defer_stop"]))
        return False

    class _Stream:
        def push(self, event):
            if event.type == "tool_execution_end":
                ends.append((event.tool_call_id, event.outcome))

    with cancel_scope(stop), pytest.raises(Cancelled):
        asyncio.run(_dispatch_tool_calls(
            [read_tool], message, cancel_event=None, ev_stream=_Stream(), safe_point_hook=_safe_point,
            raise_if_stopped=raise_if_cancelled,
        ))

    assert ran == ["a.txt"]
    assert sorted(ends) == [("c1", "completed"), ("c2", "cancelled")]
    assert recorded == [("c1", "completed", True)]


@pytest.mark.parametrize("ids", [("repeat", "repeat"), ("ok", "")])
def test_ambiguous_call_ids_never_dispatch_a_partial_batch(ids):
    writes = []

    async def write(call_id, args, cancel_event, on_update):
        writes.append(call_id)
        return AgentToolResult(content=[TextContent(text="done")])

    tool = AgentTool(name="write", label="write", description="write", parameters={}, execute=write)
    msg = AssistantMessage(
        content=[ToolCall(id=call_id, name="write", arguments={}) for call_id in ids],
        api="completion", provider="fake", model="fake", stop_reason="toolUse", timestamp=1,
    )
    with pytest.raises(ValueError, match="tool call ID"):
        asyncio.run(_dispatch_tool_calls([tool], msg, cancel_event=None, ev_stream=EventStream()))
    assert not writes
