"""A read starts while the model still writes its message, with the Worker's own observers attached."""
from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from openprogram.interfaces.server import server
from openprogram.models.providers import types as T
from openprogram.operations import telemetry
from openprogram.operations.telemetry import metrics_export
from openprogram.operations.telemetry.trace_store import TraceAnalyticsStore
from openprogram.runtime.agent.loop import agent_loop
from openprogram.runtime.agent.loop.tool_cache import get_session_tool_cache, reset_session_tool_cache
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
from openprogram.runtime.events import bus as bus_module
from openprogram.runtime.events import emit_safe, get_event_bus, register_tool_gate
from openprogram.runtime.events.webhooks import (
    WebhookDispatcher, WebhookStore, install_webhook_bus_bridge, uninstall_webhook_bus_bridge,
)
from openprogram.state.audit_chain import unregister_audit_entry_hook
from openprogram.state.store import _current_turn_id
from openprogram.state.store.session.files import spill

#: How long the read takes, and how much longer the model writes than that.
READ_S, MORE_S = 0.1, 0.1


@pytest.fixture
def worker(tmp_path, monkeypatch):
    """The observers a Worker attaches to the bus when it starts, on a bus of this test's own."""
    def detach():
        telemetry.shutdown_telemetry()
        telemetry.shutdown_trace_analytics()
        telemetry.shutdown_runtime_metrics()
        metrics_export.reset_metrics_registry()
        uninstall_webhook_bus_bridge()

    detach()
    monkeypatch.setattr(bus_module, "_event_bus", bus_module.create_event_bus())
    traces = TraceAnalyticsStore(db_path=tmp_path / "traces.db")
    monkeypatch.setattr(telemetry, "get_trace_analytics_store", lambda: traces)
    webhooks = WebhookStore(tmp_path / "webhooks.db", state_dir=tmp_path)
    reset_session_tool_cache()

    server._install_observability_and_siem()
    install_webhook_bus_bridge(WebhookDispatcher(webhooks))
    assert telemetry.trace_analytics_running()
    yield traces
    detach()
    unregister_audit_entry_hook(server._audit_siem_hook)
    webhooks.close()
    traces.close()
    reset_session_tool_cache()


def _message(content: list[Any], reason: str = "stop") -> T.AssistantMessage:
    return T.AssistantMessage(content=content, api="completion", provider="fake", model="fake",
                              stop_reason=reason, timestamp=1)


class _Turn:
    """One turn whose model asks for a read and goes on writing; ``sent_again`` voids the first try."""

    def __init__(self, *, sent_again: bool = False, window: int = 10_000) -> None:
        self.sent_again = sent_again
        self.window = window
        self.started: list[float] = []
        self.ended: list[float] = []
        self.caps: list[int] = []
        self.message_ended = 0.0
        self.told: list[tuple[str, dict]] = []

    async def _read(self, call_id, args, cancel=None, on_update=None):
        self.started.append(time.time())
        self.caps.append(spill.result_cap())
        await asyncio.sleep(READ_S)
        self.ended.append(time.time())
        return T.AgentToolResult(content=[T.TextContent(text=f"read {args['path']}")])

    def _respond(self, model, context, options):
        self.requests += 1
        answer = self.requests > 1

        async def events():
            if answer:
                done = _message([T.TextContent(text="done")])
                yield T.EventStart(partial=done)
                yield T.EventDone(reason="stop", message=done)
                return
            yield T.EventStart(partial=_message([], "toolUse"))
            for attempt in range(2 if self.sent_again else 1):
                call = T.ToolCall(id=f"call-{attempt}", name="read", arguments={"path": f"/nowhere/{attempt}"})
                asked = _message([call], "toolUse")
                yield T.EventToolCallStart(content_index=0, partial=asked)
                yield T.EventToolCallEnd(content_index=0, tool_call=call, partial=asked)
                await asyncio.sleep(READ_S + MORE_S)
                if self.sent_again and not attempt:
                    yield T.EventRetry(attempt=1, reason="network", restart=True)
            self.message_ended = time.time()
            yield T.EventDone(reason="toolUse", message=asked)
        return events()

    def run(self) -> list[Any]:
        self.requests = 0
        tool = T.AgentTool(
            name="read", label="read", description="", execute=self._read,
            parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        )
        config = AgentLoopConfig(
            model=T.Model(id="fake", name="fake", api="completion", provider="fake",
                          base_url="https://example.invalid", context_window=self.window, max_tokens=200),
            convert_to_llm=lambda messages: messages,
        )
        unsubscribe = get_event_bus().subscribe(
            lambda event: self.told.append((event.type, event.payload)),
            types={"tool.before", "tool.after", "tool.failed"}, passive=True,
        )

        async def drive():
            return await agent_loop(
                [T.UserMessage(content="read it", timestamp=1)], AgentContext(tools=[tool]), config,
                stream_fn=self._respond,
            ).result()

        turn = _current_turn_id.set("a1")
        try:
            emit_safe("turn.start", "system", {"session_id": "s1", "assistant_msg_id": "a1"})
            messages = asyncio.run(drive())
            emit_safe("turn.end", "system", {"session_id": "s1", "assistant_msg_id": "a1"})
        finally:
            _current_turn_id.reset(turn)
            unsubscribe()
        return messages


def _metric(name: str) -> float:
    for line in metrics_export.get_metrics_registry().render_prometheus().splitlines():
        if line.startswith(name + "{"):
            return float(line.rsplit(" ", 1)[1])
    raise AssertionError(f"{name} was not recorded")


def test_a_read_starts_early_and_the_workers_records_say_when_it_ran(worker):
    turn = _Turn()
    messages = turn.run()

    assert len(turn.started) == 1 and turn.ended[0] < turn.message_ended
    assert "read /nowhere/0" in str(messages)
    # An observer is told of the call once and in order, at its turn.
    assert [kind for kind, _ in turn.told] == ["tool.before", "tool.after"]
    ran = turn.told[1][1]["ran_early"]
    assert ran["started_at"] <= turn.started[0] and turn.ended[0] <= ran["ended_at"] < turn.message_ended

    [span] = [span for span in worker.get_trace("a1")["spans"] if span["kind"] == "tool"]
    assert span["span_id"] == "call-0" and span["status"] == "ok"
    assert span["started_at"] <= turn.started[0]
    assert span["duration_ms"] >= READ_S * 1000 * 0.9
    assert worker.get_trace("a1")["tool_calls"] == 1
    assert _metric("openprogram_tool_calls_total") == 1
    assert _metric("openprogram_tool_duration_ms_sum") >= READ_S * 1000 * 0.9


def test_an_early_read_whose_message_is_void_leaves_no_record(worker):
    turn = _Turn(sent_again=True)
    turn.run()

    assert len(turn.started) == 2
    assert [(kind, about["tool_call_id"]) for kind, about in turn.told] == [
        ("tool.before", "call-1"), ("tool.after", "call-1")]
    trace = worker.get_trace("a1")
    assert [span["span_id"] for span in trace["spans"] if span["kind"] == "tool"] == ["call-1"]
    assert trace["tool_calls"] == 1 and _metric("openprogram_tool_calls_total") == 1


@pytest.mark.parametrize("listen", [
    lambda heard: register_tool_gate(heard),
    lambda heard: get_event_bus().subscribe(heard, types={"tool.before"}),
    lambda heard: get_event_bus().subscribe(heard),
], ids=["gate", "observer told first", "observer of everything told first"])
def test_who_must_be_told_first_is(worker, listen):
    turn = _Turn()
    heard: list[float] = []

    def hear(event):
        if event.type == "tool.before":
            heard.append(time.time())

    listen(hear)
    turn.run()
    assert len(turn.started) == 1
    assert turn.message_ended <= heard[0] <= turn.started[0]
    assert "ran_early" not in turn.told[-1][1]


def test_a_gate_that_comes_while_the_message_is_written_still_decides(worker):
    """The early result is there already, and the model does not get it."""
    turn = _Turn()
    respond = turn._respond

    def gated(model, context, options):
        async def events():
            async for event in respond(model, context, options):
                yield event
                if event.type == "toolcall_end":
                    register_tool_gate(lambda event: "not today")
        return events()

    turn._respond = gated
    messages = turn.run()
    assert len(turn.started) == 1
    assert "not today" in str(messages) and "read /nowhere/0" not in str(messages)


def test_an_early_read_is_held_to_the_models_window(worker):
    roomy, small = _Turn(window=1_000_000), _Turn(window=2_000)
    roomy.run()
    small.run()
    assert small.caps[0] < roomy.caps[0]


def test_an_early_read_is_not_kept_for_later_calls(worker):
    """The file may have changed since, and the cache would compare it with how it is now."""
    _Turn().run()
    assert get_session_tool_cache().stats()["entries"] == 0


@pytest.mark.parametrize("mode", ["ask", "auto", "bypass"])
def test_the_read_tool_starts_early_in_a_chat_turn(worker, tmp_path, monkeypatch, mode):
    """The whole turn as the App runs it: the tool with its permission, the file kept as read."""
    from openprogram.programs.tools.files import read as read_tool
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.context.session_database import SessionDB
    from openprogram.runtime.conversation import turn_runtime
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.state.store.snapshot import read_tracking

    db = SessionDB(tmp_path / "sessions.sqlite")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    model = T.Model(id="stub", name="stub", api="completion", provider="openai",
                    base_url="https://example.invalid")
    monkeypatch.setattr(turn_runtime, "_resolve_model", lambda profile, override=None: model)
    monkeypatch.setattr(turn_runtime, "_load_agent_profile",
                        lambda agent_id: {"id": agent_id, "system_prompt": "", "tools": ["read"]})
    seen = tmp_path / "a.txt"
    seen.write_text("the contents")
    read_at: list[float] = []
    mark = read_tool._mark_read_baseline
    monkeypatch.setattr(read_tool, "_mark_read_baseline",
                        lambda path: (read_at.append(time.time()), mark(path)))
    kept_at: list[float] = []
    remember = read_tracking._remember
    monkeypatch.setattr(read_tracking, "_remember",
                        lambda *args: (kept_at.append(time.time()), remember(*args))[1])
    ended: list[float] = []

    async def respond(_model, context, options):
        if ended:
            done = _message([T.TextContent(text="done")])
            yield T.EventStart(partial=done)
            yield T.EventDone(reason="stop", message=done)
            return
        call = T.ToolCall(id="c1", name="read", arguments={"file_path": str(seen)})
        asked = _message([call], "toolUse")
        yield T.EventStart(partial=_message([], "toolUse"))
        yield T.EventToolCallStart(content_index=0, partial=asked)
        yield T.EventToolCallEnd(content_index=0, tool_call=call, partial=asked)
        for _ in range(200):
            if read_at:
                break
            await asyncio.sleep(0.01)
        ended.append(time.time())
        yield T.EventDone(reason="toolUse", message=asked)

    run = turn_runtime._run_loop_blocking
    monkeypatch.setattr(turn_runtime, "_run_loop_blocking", lambda *, req, history, on_event, cancel_event, **_: run(
        req=req, history=history, on_event=on_event, cancel_event=cancel_event, stream_fn=respond))
    frames: list[dict] = []
    result = turn_runtime.process_user_turn(
        TurnRequest(session_id="c1", user_text="read it", agent_id="main", source="web",
                    permission_mode=mode, **local_owner_authority()),
        on_event=frames.append,
    )
    assert not result.failed, result.error
    assert len(read_at) == 1 and read_at[0] <= ended[0] <= kept_at[0]
    assert "the contents" in str(frames)
