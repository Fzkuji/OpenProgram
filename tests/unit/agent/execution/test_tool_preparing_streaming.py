"""Unit tests for mid-generation tool-call & SpeculativeReadPool live streaming feedback."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openprogram.interfaces.server.ws_delivery import is_row_writing_frame, prepare_frame
from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    EventDone,
    EventError,
    EventRetry,
    EventStart,
    EventStructuredOutputRetry,
    EventToolCallDelta,
    EventToolCallEnd,
    EventToolCallStart,
    Model,
    TextContent,
    ToolCall,
    UserMessage,
)
from openprogram.runtime.agent.loop.streaming import (
    ToolPreparingTracker,
    _stream_assistant_response,
)
from openprogram.runtime.agent.loop.tool_dispatch import SpeculativeReadPool
from openprogram.runtime.agent.loop.types import (
    AgentContext,
    AgentEventAgentEnd,
    AgentEventMessageEnd,
    AgentEventMessageUpdate,
    AgentEventToolPreparing,
    AgentEventToolStart,
    AgentEventTurnEnd,
    AgentLoopConfig,
)
from openprogram.runtime.agent.runtime.stream_forwarding import _StreamForwarder
from openprogram.runtime.conversation.event_parsing import agent_event_to_envelope
from openprogram.runtime.conversation.turn_runtime.stream_tap import make_stream_tap
from openprogram.runtime.permissions import authority
from openprogram.state.worktree.context import reset_worktree, set_worktree


def _model() -> Model:
    return Model(
        id="test-model",
        name="Test Model",
        api="anthropic-messages",
        provider="anthropic",
        base_url="https://example.invalid/v1",
    )


def _partial(blocks: list[Any], *, stop_reason: str = "toolUse") -> AssistantMessage:
    return AssistantMessage(
        content=blocks,
        api="anthropic-messages",
        provider="anthropic",
        model="test-model",
        stop_reason=stop_reason,
        timestamp=1,
    )


def _tool(name: str, execute, **marks: Any) -> AgentTool:
    tool = AgentTool(
        name=name,
        label=name,
        description=name,
        execute=execute,
        parameters={"type": "object", "properties": {}},
    )
    for key, value in marks.items():
        object.__setattr__(tool, key, value)
    return tool


class _FakeRuntime:
    def __init__(self) -> None:
        self.on_stream = None
        self.last_blocks: list[dict[str, Any]] = []
        self._active_llm_node_id = "llm_1"
        self.nested_calls: list[dict[str, Any]] = []
        self.projected_calls = 0

    def _exec_state(self):
        return SimpleNamespace(call_stream=None)

    def _ensure_nested_tool_node(self, **kwargs: Any) -> str:
        self.nested_calls.append(kwargs)
        return f"node:{kwargs.get('tool_call_id', '')}"

    def _finish_nested_tool_node(self, **kwargs: Any) -> None:
        self.nested_calls.append({"finish": True, **kwargs})


def test_stream_forwarder_throttles_writer_deltas_and_never_creates_dag_nodes():
    now = [10.0]
    runtime = _FakeRuntime()
    events: list[dict[str, Any]] = []
    runtime.on_stream = events.append
    forwarder = _StreamForwarder(runtime, model_call_budget=None)
    forwarder._preparing = ToolPreparingTracker(throttle_s=0.3, clock=lambda: now[0])

    projected: list[dict[str, Any]] = []
    forwarder._project = projected.append  # type: ignore[method-assign]

    tc_start = ToolCall(id="call_w1", name="write", arguments={})
    p0 = _partial([tc_start])
    forwarder.forward(AgentEventMessageUpdate(
        message=p0,
        assistant_message_event=EventToolCallStart(content_index=0, partial=p0),
    ))

    # First delta reveals file_path -> emits immediately despite elapsed == 0.
    forwarder.forward(AgentEventMessageUpdate(
        message=p0,
        assistant_message_event=EventToolCallDelta(
            content_index=0, delta='{"file_path": "src/app.ts", "content": "line1\\n', partial=p0,
        ),
    ))

    # Burst of 50 rapid content deltas within 0.1s -> suppressed (no WS flooding).
    for i in range(50):
        now[0] += 0.002
        forwarder.forward(AgentEventMessageUpdate(
            message=p0,
            assistant_message_event=EventToolCallDelta(
                content_index=0, delta=f"line {i}\\n", partial=p0,
            ),
        ))

    # Advance past throttle window -> exactly one throttled progress update emits.
    now[0] += 0.35
    forwarder.forward(AgentEventMessageUpdate(
        message=p0,
        assistant_message_event=EventToolCallDelta(
            content_index=0, delta="final line\\n\"}", partial=p0,
        ),
    ))

    # Finalize with a huge 100 KB content body -> input stays compact, bytes/lines accurate.
    big_content = ("x" * 100 + "\n") * 1000
    tc_end = ToolCall(id="call_w1", name="write", arguments={"file_path": "src/app.ts", "content": big_content})
    p_end = _partial([tc_end])
    forwarder.forward(AgentEventMessageUpdate(
        message=p_end,
        assistant_message_event=EventToolCallEnd(content_index=0, tool_call=tc_end, partial=p_end),
    ))

    prep_events = [ev for ev in events if ev["type"] == "tool_preparing"]
    assert len(prep_events) == 4  # start + target_hint + 1 throttled delta + ready
    assert [ev["phase"] for ev in prep_events] == ["preparing", "preparing", "preparing", "ready"]
    assert prep_events[1]["target_hint"] == "src/app.ts"
    assert prep_events[2]["lines"] >= 50
    assert prep_events[2]["bytes"] > 0
    assert prep_events[3]["lines"] == 1000
    assert prep_events[3]["bytes"] == len(big_content.encode("utf-8"))
    # Ephemeral input must never echo the 100 KB file body.
    assert len(prep_events[3]["input"]) < 256
    assert json.loads(prep_events[3]["input"]) == {"file_path": "src/app.ts"}

    # Ephemeral tool_preparing must never create DAG nodes, touch tool_index, or project.
    assert runtime.nested_calls == []
    assert forwarder.tool_index == {}
    assert projected == []

    # Reconciling on real tool_execution_start clears tracker cleanly so turn_end emits no extra clear.
    forwarder.forward(AgentEventToolStart(
        tool_call_id="call_w1", tool_name="write", args={"file_path": "src/app.ts"},
    ))
    assert forwarder._preparing.active_ids == ()
    before_turn_end = len(events)
    forwarder.forward(AgentEventTurnEnd(message=p_end, tool_results=[]))
    assert [ev for ev in events[before_turn_end:] if ev["type"] == "tool_preparing"] == []


def test_stream_forwarder_handles_proxied_tool_search_and_clears_on_retry_and_abort():
    now = [1.0]
    runtime = _FakeRuntime()
    events: list[dict[str, Any]] = []
    runtime.on_stream = events.append
    forwarder = _StreamForwarder(runtime, model_call_budget=None)
    forwarder._preparing = ToolPreparingTracker(throttle_s=0.25, clock=lambda: now[0])

    # Proxied tool_search(call="edit", arguments={"file_path": ...}) streams cleanly.
    tc = ToolCall(id="call_proxy", name="tool_search", arguments={})
    p0 = _partial([tc])
    forwarder.forward(AgentEventMessageUpdate(
        message=p0,
        assistant_message_event=EventToolCallStart(content_index=0, partial=p0),
    ))
    forwarder.forward(AgentEventMessageUpdate(
        message=p0,
        assistant_message_event=EventToolCallDelta(
            content_index=0,
            delta='{"call": "edit", "arguments": {"file_path": "pkg/mod.py", "new_string": "a\\nb"}}',
            partial=p0,
        ),
    ))
    assert events[-1]["type"] == "tool_preparing"
    assert events[-1]["target_hint"] == "pkg/mod.py"
    assert json.loads(events[-1]["input"]) == {
        "call": "edit",
        "arguments": {"file_path": "pkg/mod.py"},
    }

    # Restart retry clears active preparing entries and emits one clear frame.
    forwarder.forward(AgentEventMessageUpdate(
        message=p0,
        assistant_message_event=EventRetry(attempt=2, reason="transport", restart=True),
    ))
    assert events[-1]["type"] == "tool_preparing"
    assert events[-1]["phase"] == "clear"
    assert forwarder._preparing.active_ids == ()

    # Second clear when already empty emits nothing (no spurious frames).
    count_after_retry = len(events)
    forwarder.forward(AgentEventMessageUpdate(
        message=p0,
        assistant_message_event=EventStructuredOutputRetry(attempt=1, next_attempt=2, issues=[]),
    ))
    assert [ev for ev in events[count_after_retry:] if ev["type"] == "tool_preparing"] == []

    # Abort / error message_end clears unfinished preparing calls.
    tc2 = ToolCall(id="call_abort", name="read", arguments={})
    p1 = _partial([tc2])
    forwarder.forward(AgentEventMessageUpdate(
        message=p1,
        assistant_message_event=EventToolCallStart(content_index=0, partial=p1),
    ))
    aborted = _partial([], stop_reason="aborted")
    forwarder.forward(AgentEventMessageEnd(message=aborted))
    assert events[-1]["type"] == "tool_preparing"
    assert events[-1]["phase"] == "clear"
    assert forwarder._preparing.active_ids == ()

    # Provider EventError also clears active entries.
    tc3 = ToolCall(id="call_err", name="bash", arguments={})
    p2 = _partial([tc3])
    forwarder.forward(AgentEventMessageUpdate(
        message=p2,
        assistant_message_event=EventToolCallStart(content_index=0, partial=p2),
    ))
    err_msg = _partial([], stop_reason="error")
    forwarder.forward(AgentEventMessageUpdate(
        message=err_msg,
        assistant_message_event=EventError(reason="error", error=err_msg),
    ))
    assert events[-1]["type"] == "tool_preparing"
    assert events[-1]["phase"] == "clear"

    # Hidden tools are never emitted.
    before_hidden = len(events)
    hidden_tc = ToolCall(id="call_hidden", name="task_start", arguments={"title": "x"})
    ph = _partial([hidden_tc])
    forwarder.forward(AgentEventMessageUpdate(
        message=ph,
        assistant_message_event=EventToolCallStart(content_index=0, partial=ph),
    ))
    assert len(events) == before_hidden


def test_speculative_read_pool_callback_non_blocking_and_stream_integration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from openprogram.state import paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    authority._reset_owner_cache_for_tests()
    token = set_worktree(str(tmp_path))
    target = tmp_path / "sample.py"
    target.write_text("value = 42\n", encoding="utf-8")

    try:
        async def fake_read(_cid: str, args: dict[str, Any], _cancel: Any, _update: Any):
            return AgentToolResult(content=[TextContent(text=f"read:{args['file_path']}")])

        async def fake_edit(_cid: str, _args: dict[str, Any], _cancel: Any, _update: Any):
            return AgentToolResult(content=[TextContent(text="edited")])

        read_tool = _tool("read", fake_read)
        hidden_read = _tool("read", fake_read, _dag_expose="hidden")
        edit_tool = _tool("edit", fake_edit)

        async def run_pool_checks():
            seen: list[tuple[str, str, Any, bool]] = []
            pool_ref: list[SpeculativeReadPool] = []

            def on_start(call_id: str, tool_name: str, args: Any) -> None:
                # Re-entrant inspection of pool.has_entries inside callback must never deadlock.
                seen.append((call_id, tool_name, args, pool_ref[0].has_entries))

            pool = SpeculativeReadPool([read_tool, edit_tool], on_speculative_start=on_start)
            pool_ref.append(pool)

            assert pool.maybe_submit(ToolCall(id="r1", name="read", arguments={"file_path": str(target)})) is True
            assert seen == [("r1", "read", {"file_path": str(target)}, True)]

            # Mutating tool poisons the pool and does NOT emit speculative start.
            assert pool.maybe_submit(ToolCall(id="e1", name="edit", arguments={"file_path": str(target)})) is False
            assert len(seen) == 1

            # Subsequent read after poison is rejected without callback.
            assert pool.maybe_submit(ToolCall(id="r2", name="read", arguments={"file_path": str(target)})) is False
            assert len(seen) == 1

            # Reset clears entries & poison cleanly.
            pool.reset()
            assert pool.has_entries is False

            # A failing callback must never break maybe_submit or speculative execution.
            def broken(_cid: str, _name: str, _args: Any) -> None:
                raise RuntimeError("boom")

            resilient = SpeculativeReadPool([read_tool], on_speculative_start=broken)
            assert resilient.maybe_submit(ToolCall(id="r3", name="read", arguments={"file_path": str(target)})) is True
            consumed = await resilient.consume("r3", "read", {"file_path": str(target)})
            assert consumed is not None and consumed[1].content[0].text == f"read:{target}"
            await resilient.cancel_all()

            # Hidden tools do not invoke on_speculative_start.
            hidden_seen: list[str] = []
            hidden_pool = SpeculativeReadPool([hidden_read], on_speculative_start=lambda cid, *_: hidden_seen.append(cid))
            assert hidden_pool.maybe_submit(ToolCall(id="rh", name="read", arguments={"file_path": str(target)})) is True
            assert hidden_seen == []
            await hidden_pool.cancel_all()

        asyncio.run(run_pool_checks())

        # Full _stream_assistant_response integration pushes AgentEventToolPreparing(speculative_running).
        async def run_stream_integration():
            pushed: list[Any] = []
            ev_stream = SimpleNamespace(push=pushed.append)
            tc = ToolCall(id="spec_1", name="read", arguments={"file_path": str(target)})
            p_empty = _partial([])
            p_start = _partial([ToolCall(id="spec_1", name="read", arguments={})])
            p_end = _partial([tc])

            async def fake_stream(_model, _ctx, _opts):
                yield EventStart(partial=p_empty)
                yield EventToolCallStart(content_index=0, partial=p_start)
                yield EventToolCallEnd(content_index=0, tool_call=tc, partial=p_end)
                yield EventDone(reason="toolUse", message=p_end)

            ctx = AgentContext(
                system_prompt="sys",
                messages=[UserMessage(content=[TextContent(text="read sample.py")], timestamp=1)],
                tools=[read_tool],
                memory_prefetch="",
                current_date="",
            )
            cfg = AgentLoopConfig(
                model=_model(),
                convert_to_llm=lambda msgs: msgs,
                recall=False,
            )
            await _stream_assistant_response(ctx, cfg, None, ev_stream, fake_stream)
            pool = getattr(ctx, "_speculative_read_pool", None)
            if pool is not None:
                await pool.cancel_all()
            return pushed

        pushed = asyncio.run(run_stream_integration())
        spec_events = [ev for ev in pushed if isinstance(ev, AgentEventToolPreparing)]
        assert len(spec_events) == 1
        assert spec_events[0].tool_call_id == "spec_1"
        assert spec_events[0].tool_name == "read"
        assert spec_events[0].phase == "speculative_running"
        assert spec_events[0].args == {"file_path": str(target)}
    finally:
        reset_worktree(token)


def test_chat_event_parsing_stream_tap_and_ws_delivery_stay_ephemeral(monkeypatch: pytest.MonkeyPatch):
    now = [1.0]
    tracker = ToolPreparingTracker(throttle_s=0.3, clock=lambda: now[0])
    req = SimpleNamespace(session_id="s1", user_msg_id="u1")

    tc_start = ToolCall(id="c1", name="read", arguments={})
    p0 = _partial([tc_start])
    env_start = agent_event_to_envelope(
        AgentEventMessageUpdate(
            message=p0,
            assistant_message_event=EventToolCallStart(content_index=0, partial=p0),
        ),
        req,
        preparing=tracker,
    )
    assert env_start is not None
    assert env_start["data"]["event"] == {
        "type": "tool_preparing",
        "tool_call_id": "c1",
        "tool": "read",
        "phase": "preparing",
    }

    env_spec = agent_event_to_envelope(
        AgentEventToolPreparing(
            tool_call_id="c1",
            tool_name="read",
            phase="speculative_running",
            args={"file_path": "src/main.py"},
        ),
        req,
        preparing=tracker,
    )
    assert env_spec is not None
    assert env_spec["data"]["event"]["phase"] == "speculative_running"
    assert env_spec["data"]["event"]["target_hint"] == "src/main.py"

    # ws_delivery classifies tool_preparing as replaceable per tool_call_id and non-row-writing.
    prepared = prepare_frame(env_spec)
    assert prepared.kind == "replace"
    assert prepared.key == ("chat_response", "tool_preparing", "s1", "c1")
    assert is_row_writing_frame(env_spec) is False

    # StreamTap must pass tool_preparing straight through without SQLite writes or seq bumps.
    db_writes: list[Any] = []
    fake_store = SimpleNamespace(
        get_node=lambda *_a, **_k: None,
        update_stream_progress=lambda *a, **k: db_writes.append(("progress", a, k)),
    )
    monkeypatch.setattr(
        "openprogram.runtime.context.session_database.default_db",
        lambda: fake_store,
    )
    forwarded: list[dict[str, Any]] = []
    tap = make_stream_tap(
        on_event=forwarded.append,
        req=req,
        assistant_msg_id="u1_reply",
        placeholder_inserted=True,
        agentic_tool_names={},
    )
    tap(env_start)
    tap(env_spec)
    assert len(forwarded) == 2
    assert "seq" not in forwarded[0]["data"]
    assert tap.blocks == []
    assert db_writes == []

    # AgentEnd clears any unreconciled preparing entries.
    env_clear = agent_event_to_envelope(AgentEventAgentEnd(messages=[]), req, preparing=tracker)
    assert env_clear is not None
    assert env_clear["data"]["event"]["phase"] == "clear"


def test_hidden_tool_transition_emits_per_call_clear_and_suppresses_ghost_rows():
    from openprogram.runtime.agent.runtime.stream_forwarding import subscribe_stream_forwarding

    now = [1.0]
    tracker = ToolPreparingTracker(
        throttle_s=0.25,
        clock=lambda: now[0],
        hidden_tools=frozenset({"internal_hidden"}),
    )

    # Case 1: tool_search starts visible, then delta reveals built-in hidden tool `task_start`.
    p_start = _partial([ToolCall(id="ts_delta", name="tool_search", arguments={})])
    ev_start = tracker.on_message_update(EventToolCallStart(content_index=0, partial=p_start))
    assert ev_start is not None
    assert ev_start["phase"] == "preparing"
    assert ev_start["tool_call_id"] == "ts_delta"

    ev_delta_clear = tracker.on_message_update(
        EventToolCallDelta(content_index=0, delta='{"call": "task_start", "arguments": {"title": "x"}}', partial=p_start)
    )
    assert ev_delta_clear == {
        "type": "tool_preparing",
        "tool_call_id": "ts_delta",
        "tool": "",
        "phase": "clear",
    }
    assert "ts_delta" not in tracker.active_ids

    # Follow-up delta & end for the suppressed call emit nothing (never resurrect a ghost row).
    assert tracker.on_message_update(
        EventToolCallDelta(content_index=0, delta=' ', partial=p_start)
    ) is None
    tc_delta_end = ToolCall(id="ts_delta", name="tool_search", arguments={"call": "task_start"})
    assert tracker.on_message_update(
        EventToolCallEnd(content_index=0, tool_call=tc_delta_end, partial=_partial([tc_delta_end]))
    ) is None

    # Case 2: tool_search reveals custom hidden tool ONLY at toolcall_end.
    p_end_start = _partial([tc_delta_end, ToolCall(id="ts_end", name="tool_search", arguments={})])
    assert tracker.on_message_update(EventToolCallStart(content_index=1, partial=p_end_start)) is not None
    tc_end_hidden = ToolCall(id="ts_end", name="tool_search", arguments={"call": "internal_hidden"})
    ev_end_clear = tracker.on_message_update(
        EventToolCallEnd(content_index=1, tool_call=tc_end_hidden, partial=_partial([tc_delta_end, tc_end_hidden]))
    )
    assert ev_end_clear == {
        "type": "tool_preparing",
        "tool_call_id": "ts_end",
        "tool": "",
        "phase": "clear",
    }
    assert tracker.active_ids == ()

    # Case 3: subscribe_stream_forwarding reads `_dag_expose == "hidden"` from session.agent.state.tools.
    emitted_sub: list[dict[str, Any]] = []
    runtime_sub = _FakeRuntime()
    runtime_sub.on_stream = emitted_sub.append
    hidden_tool = SimpleNamespace(name="secret_hidden", _dag_expose="hidden")
    subscribers: list[Any] = []
    fake_session = SimpleNamespace(
        agent=SimpleNamespace(
            state=SimpleNamespace(tools=[hidden_tool]),
            subscribe=lambda fn: (subscribers.append(fn), lambda: None)[1],
        )
    )
    subscribe_stream_forwarding(runtime_sub, fake_session, None)
    p_hidden = _partial([ToolCall(id="h_sub", name="secret_hidden", arguments={})])
    subscribers[0](
        AgentEventMessageUpdate(
            message=p_hidden,
            assistant_message_event=EventToolCallStart(content_index=0, partial=p_hidden),
        )
    )
    assert emitted_sub == []

    # Case 4: _StreamForwarder without pre-declared hidden_tools clears active preparing on expose="hidden".
    emitted_dyn: list[dict[str, Any]] = []
    runtime_dyn = _FakeRuntime()
    runtime_dyn.on_stream = emitted_dyn.append
    fwd = _StreamForwarder(runtime_dyn, None)
    p_dyn = _partial([ToolCall(id="h_dyn", name="dynamic_hidden", arguments={})])
    fwd.forward(
        AgentEventMessageUpdate(
            message=p_dyn,
            assistant_message_event=EventToolCallStart(content_index=0, partial=p_dyn),
        )
    )
    fwd.forward(
        SimpleNamespace(
            type="tool_execution_start",
            tool_call_id="h_dyn",
            occurrence_id="h_dyn",
            tool_name="dynamic_hidden",
            args={},
            expose="hidden",
        )
    )
    assert [ev["phase"] for ev in emitted_dyn if ev.get("type") == "tool_preparing"] == ["preparing", "clear"]
    assert emitted_dyn[-1]["tool_call_id"] == "h_dyn"
    assert not any(ev.get("type") == "tool_use" for ev in emitted_dyn)
