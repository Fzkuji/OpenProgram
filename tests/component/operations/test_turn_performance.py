"""Public chat and socket boundaries for local, content-free timing observations."""
from __future__ import annotations

import asyncio
import json
import os
import re

import pytest
from starlette.websockets import WebSocketDisconnect

from openprogram.interfaces.server.ws_delivery import QueuedWebSocket
from openprogram.models.providers.types import EventRetry, Usage
from openprogram.operations.diagnostics import performance_log, performance_report
from tests.component.agent.execution import test_agent_continuation_real as chat
from tests.component.providers.scripted_provider import ScriptedText, ScriptedThinking, ScriptedToolCall
from tests.component.webui.runtime.test_websocket_delivery import _FailedTransport, _GateTransport

real_agent_chat = chat.real_agent_chat


@pytest.fixture
def log(tmp_path, monkeypatch):
    sink = performance_log.PerfLog(tmp_path / performance_log.LOG_NAME, start=False)
    monkeypatch.setattr(performance_log, "_shared", sink)
    yield sink
    sink.close()


def _rows(log):
    log.flush()
    return [row for row in performance_report.read_records(log.path.parent, 0)
            if row["kind"].startswith("turn_")]


def _observed(log, h, count=1):
    chat._wait(lambda: len(h.outcomes) >= count)
    def ready():
        rows = _rows(log)
        return rows if sum(r["kind"] == "turn_attempt" for r in rows) >= count else None
    return chat._wait(ready, timeout=2, detail=lambda: _rows(log))


def test_native_chat_links_timed_stages_to_one_attempt_and_filters_the_report(real_agent_chat, log, monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.maintenance import performance
    from openprogram.interfaces.cli.parser import build_parser

    h = real_agent_chat
    h.provider.add_response(ScriptedToolCall("first", {}, "private-call-id"))
    h.provider.add_response(ScriptedThinking("private reasoning"), ScriptedText("private reply"))
    original = h.provider.stream_simple

    async def metered(model, context, options=None):
        async for event in original(model, context, options):
            if event.type == "done" and event.reason == "stop":
                event.message.usage = Usage(input=13, output=5, cache_read=7, cache_write=0)
            yield event
            if event.type == "start" and h.provider.call_count == 2:
                yield EventRetry(attempt=1, reason="rate_limit", error="private error")

    monkeypatch.setattr(h.provider, "stream_simple", metered)
    execution = chat._chat(h)
    rows = _observed(log, h)
    assert h.tools.calls == ["first"] and h.outcomes[0].final_text == "private reply"
    assert sorted(r["kind"] for r in rows) == [
        "turn_attempt", "turn_context", "turn_model", "turn_model", "turn_tool",
    ]
    for field in ("task", "execution", "attempt", "turn"):
        assert len({r[field] for r in rows}) == 1
        assert re.fullmatch("[0-9a-f]{20}", rows[0][field])
    assert all(r["ms"] >= 0 for r in rows)
    attempt, = (r for r in rows if r["kind"] == "turn_attempt")
    assert attempt["status"] == "completed"
    assert attempt["queue_ms"] >= 0 and 0 <= attempt["finish_ms"] <= attempt["ms"]
    first, answer = (r for r in rows if r["kind"] == "turn_model")
    tool, = (r for r in rows if r["kind"] == "turn_tool")
    assert tool["request"] == first["request"] != answer["request"]
    assert tool["occurrence"] and tool["tool"] and tool["status"] == "completed"
    assert first["model"] == answer["model"] and first["reason"] == "toolUse"
    assert "first_text_ms" not in first and "input_tokens" not in first
    assert 0 <= answer["first_token_ms"] <= answer["first_text_ms"] <= answer["ms"]
    assert answer["input_tokens"] == 13 and answer["output_tokens"] == 5
    assert answer["cache_read_tokens"] == 7 and answer["cache_write_tokens"] == 0
    assert answer["retries"] == 1 and answer["retry_reasons"] == {"rate_limit": 1}
    wire = log.path.read_text()
    for secret in ("private", "continue safely", h.session_id, h.model.id, execution.execution_id):
        assert secret not in wire

    monkeypatch.setattr("openprogram.state.paths.get_logs_dir", lambda: log.path.parent)
    monkeypatch.setattr(performance, "map_roots", lambda: [])
    args = build_parser().parse_args(["performance", "report", "--execution", execution.execution_id])
    assert performance._cmd_performance(args) == 0
    report = capsys.readouterr().out
    assert "first text" in report and "tool wait" in report and "rate_limit" in report
    assert answer["request"] in report and tool["occurrence"] in report
    assert "input=13" in report and "output=5" in report
    assert execution.execution_id not in report
    args.execution = attempt["execution"]
    assert performance._cmd_performance(args) == 0
    assert answer["request"] in capsys.readouterr().out
    args.execution = "unrelated"
    assert performance._cmd_performance(args) == 0
    assert answer["request"] not in capsys.readouterr().out


@pytest.mark.timeout(400)    # A step takes a second or more on a busy Windows computer.
@pytest.mark.parametrize("steps", [10, 100])
def test_a_turn_writes_one_line_with_everything_added_up_however_many_steps_it_had(
    real_agent_chat, log, monkeypatch, steps,
):
    from openprogram.host.security import safe_http
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    h = real_agent_chat
    for n in range(steps):
        h.provider.add_response(ScriptedToolCall("first", {"n": n}, f"call-{n}"))
    h.provider.add_response(ScriptedText("private reply"))
    original = h.provider.stream_simple

    async def through_a_transport(model, context, options=None):
        if h.provider.call_count < 2:  # What the managed transport says of a request.
            safe_http.tell_network(safe_http.NetTiming("provider.fixed_api", 0.0, wait=0.0, reused=h.provider.call_count == 0))
        async for event in original(model, context, options):
            yield event

    monkeypatch.setattr(h.provider, "stream_simple", through_a_transport)
    socket = chat._WebSocket()
    asyncio.run(handle_chat(socket, {"text": "private question", "session_id": h.session_id, "permission_mode": "bypass"}))
    h.execution_id = next(f for f in socket.frames if f.get("type") == "chat_ack")["data"]["execution_id"]
    chat._wait(lambda: len(h.outcomes) >= 1, timeout=300 if os.name == "nt" else 60)
    rows = _observed(log, h)
    line, = (r for r in rows if r["kind"] == "turn_attempt")
    assert (line["steps"], line["tools"], line["reused"]) == (steps + 1, steps, True)
    times = ("ack_ms", "request_ms", "frame_ms", "tool_ms", "compaction_ms", "cpu_ms", "process_cpu_ms", "queue_ms", "finish_ms")
    assert all(line[name] >= 0 for name in times) and line["status"] == "completed"
    assert 0 < line["ack_ms"] and 0 < line["tool_ms"] < line["ms"] and 0 < line["cpu_ms"] <= line["process_cpu_ms"]
    # The parts of the preparation follow one another without a gap.
    parts = [line[name] for name in ("start_ms", "message_ms", "bind_ms", "resolve_ms", "context_ms", "send_ms")]
    assert min(parts) >= 0 and sum(parts) == pytest.approx(line["request_ms"], abs=0.01)
    assert line["load"] >= 0 if hasattr(os, "getloadavg") else "load" not in line  # Windows has no load average.
    assert line["execution"] and "private" not in json.dumps(rows)


def test_compaction_of_a_turn_counts_in_its_line_and_one_outside_a_turn_nowhere(log, monkeypatch):
    from types import SimpleNamespace

    from openprogram.runtime import interface_link
    from openprogram.runtime.context.engine import DefaultContextEngine
    from openprogram.runtime.events import turn_performance

    @turn_performance.timed_compaction
    async def compact(seconds):
        await asyncio.sleep(seconds)
        return seconds

    monkeypatch.setattr(interface_link, "current", lambda: SimpleNamespace(record_turn_performance=log.record))
    execution = SimpleNamespace(run_id="run", session_id="s", execution_id="e", created_at=0.0)
    asyncio.run(compact(0.01))
    with turn_performance.observe_attempt(execution, SimpleNamespace(attempt_id="a", generation=2, activated_at=None), "m"):
        assert asyncio.run(compact(0.05)) == 0.05
    line, = _rows(log)
    # The loop's clock moves in steps of 16 ms on Windows, so a sleep can end one step early.
    assert (34 if os.name == "nt" else 50) <= line["compaction_ms"] < 200
    assert "steps" not in line  # No loop of the Worker told of any.
    assert hasattr(DefaultContextEngine.compact, "__wrapped__")


def test_stopping_a_silent_request_has_no_fictitious_first_text(real_agent_chat, log):
    h = real_agent_chat
    h.provider.block_calls.add(0)
    h.provider.add_response(ScriptedText("unseen"))
    execution = chat._chat(h)
    chat._wait(h.provider.entered.is_set)
    chat._command(h, "execution.cancel", h.store.get_execution(execution.execution_id), "cancel")
    rows = _observed(log, h)
    attempt, = (r for r in rows if r["kind"] == "turn_attempt")
    model, = (r for r in rows if r["kind"] == "turn_model")
    assert attempt["status"] == "cancelled" and attempt["reason"] == "cancel.user"
    assert model["status"] == "cancelled"
    assert "first_text_ms" not in model and "input_tokens" not in model


def test_resume_keeps_the_turn_but_never_reports_paused_time_as_queue(real_agent_chat, log):
    h = real_agent_chat
    h.provider.block_calls.add(0)
    h.provider.add_response(ScriptedText("saved answer"))
    execution = chat._chat(h)
    chat._wait(h.provider.entered.is_set)
    chat._command(h, "execution.pause", h.store.get_execution(execution.execution_id), "pause")
    h.provider.release.set()
    _observed(log, h)
    paused = h.store.get_execution(execution.execution_id)
    assert paused.status.value == "paused"
    chat._command(h, "execution.continue", paused, "resume")
    rows = _observed(log, h, 2)
    before, after = (r for r in rows if r["kind"] == "turn_attempt")
    assert before["execution"] == after["execution"]
    assert before["turn"] == after["turn"] and before["attempt"] != after["attempt"]
    assert before["status"] == "handoff" and after["status"] == "completed"
    assert "queue_ms" in before and "queue_ms" not in after
    assert len([r for r in rows if r["kind"] == "turn_model"]) == 1


@pytest.mark.parametrize("failed", [False, True])
def test_terminal_transport_measures_only_actual_sends_and_encoded_bytes(log, failed):
    payload = json.dumps({"type": "chat_response", "data": {
        "type": "result", "msg_id": "private-id", "session_id": "private-session",
        "content": "中文 private /Users/private/test.txt",
    }}, ensure_ascii=False)

    async def send():
        raw = _FailedTransport() if failed else _GateTransport()
        socket = QueuedWebSocket(raw, asyncio.get_running_loop())
        socket.start()
        try:
            if failed:
                with pytest.raises(WebSocketDisconnect):
                    await socket.send_text(payload)
            else:
                first = asyncio.create_task(socket.send_text('{"type":"progress"}'))
                await raw.started.wait()
                terminal = asyncio.create_task(socket.send_text(payload))
                await asyncio.sleep(0)
                assert not _rows(log)
                raw.release.set()
                await asyncio.gather(first, terminal)
                assert raw.sent[-1] == json.loads(payload)
        finally:
            await socket.stop()

    asyncio.run(send())
    row, = _rows(log)
    assert row["kind"] == "turn_delivery" and row["status"] == ("failed" if failed else "completed")
    assert row["bytes"] == len(payload.encode("utf-8"))
    assert row["queue_ms"] >= 0 and row["ms"] >= 0
    assert row["turn"] and "attempt" not in row
    assert "private" not in log.path.read_text()


def test_delivery_retains_owner_across_threads_and_does_not_guess_for_another_turn(real_agent_chat, log, monkeypatch):
    h = real_agent_chat
    h.provider.add_response(ScriptedText("private answer"))

    async def serve():
        raw = _GateTransport()
        socket = QueuedWebSocket(raw, asyncio.get_running_loop())
        socket.start()
        try:
            def broadcast(message, *_args, **_kwargs):
                env = json.loads(message) if isinstance(message, str) else message
                if env.get("type") != "chat_response" or (env.get("data") or {}).get("type") != "result":
                    return
                socket.enqueue_text_threadsafe(json.dumps(env))
                other = {**env, "data": {**env["data"], "msg_id": "not-this-turn"}}
                socket.enqueue_text_threadsafe(json.dumps(other))

            monkeypatch.setattr(h.server, "_broadcast", broadcast)
            await asyncio.to_thread(chat._chat, h)
            await asyncio.wait_for(raw.started.wait(), timeout=5)
            await asyncio.to_thread(_observed, log, h)
            assert all(r["kind"] != "turn_delivery" for r in _rows(log))
            raw.release.set()
            await asyncio.to_thread(chat._wait, lambda: len(raw.sent) == 2)
        finally:
            await socket.stop()

    asyncio.run(serve())
    rows = _rows(log)
    origin, = (r for r in rows if r["kind"] == "turn_attempt")
    own, other = (r for r in rows if r["kind"] == "turn_delivery")
    assert (own["turn"], own["attempt"]) == (origin["turn"], origin["attempt"])
    assert other["turn"] != own["turn"] and "attempt" not in other


def test_a_broken_log_never_prevents_the_reply_or_tool_from_completing(real_agent_chat, monkeypatch):
    h = real_agent_chat
    h.provider.add_response(ScriptedToolCall("first", {}, "call"))
    h.provider.add_response(ScriptedText("reply"))
    observations = []

    def broken(kind, **fields):
        observations.append(kind)
        raise OSError("disk unavailable")

    monkeypatch.setattr(performance_log, "record", broken)
    chat._chat(h)
    chat._wait(lambda: "turn_attempt" in observations)
    assert h.tools.calls == ["first"] and h.outcomes[0].final_text == "reply"
    assert "turn_tool" in observations and "turn_model" in observations


def test_context_failure_is_timed_without_a_fake_response(real_agent_chat, log, monkeypatch):
    from openprogram.runtime.conversation.turn_runtime import loop_runner

    h = real_agent_chat

    def fail(*args, **kwargs):
        raise RuntimeError("private context failure: /Users/private/test.txt")

    monkeypatch.setattr(loop_runner, "_new_turn_agent_context", fail)
    chat._chat(h)
    rows = _observed(log, h)
    assert h.outcomes[0].failed and not h.provider.call_count
    assert [r["kind"] for r in rows] == ["turn_context", "turn_attempt"]
    context, attempt = rows
    assert context["status"] == attempt["status"] == "failed"
    assert 0 <= context["ms"] <= attempt["ms"]
    assert "private" not in log.path.read_text()


@pytest.mark.parametrize("answers,succeeds", [
    (['{"ok":true}'], True),
    (['{"ok":"private-invalid"}', '{"ok":true}'], True),
    (['{"ok":"private-invalid"}'], False),
])
def test_structured_chat_meters_each_candidate_once_before_validation(
    real_agent_chat, log, monkeypatch, capsys, answers, succeeds,
):
    from openprogram.interfaces.cli.commands.maintenance import performance
    from openprogram.interfaces.cli.parser import build_parser
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    h = real_agent_chat
    for text in answers:
        h.provider.add_response(ScriptedText(text))
    original = h.provider.stream_simple

    async def metered(model, context, options=None):
        async for event in original(model, context, options):
            if event.type == "done":
                event.message.usage = Usage(input=11 + h.provider.call_count, output=8)
            yield event

    monkeypatch.setattr(h.provider, "stream_simple", metered)
    socket = chat._WebSocket()
    asyncio.run(handle_chat(socket, {
        "text": "return a boolean", "session_id": h.session_id, "permission_mode": "bypass",
        "response_format": {
            "type": "json_schema", "fallback": "prompt", "max_validation_retries": len(answers) - 1,
            "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        },
    }))
    ack = next(frame for frame in socket.frames if frame.get("type") == "chat_ack")
    h.execution_id = ack["data"]["execution_id"]
    rows = _observed(log, h)
    assert h.provider.call_count == len(answers)
    assert h.outcomes[0].failed is not succeeds
    models = [row for row in rows if row["kind"] == "turn_model"]
    assert len(models) == len({row["request"] for row in models}) == len(answers)
    monkeypatch.setattr("openprogram.state.paths.get_logs_dir", lambda: log.path.parent)
    monkeypatch.setattr(performance, "map_roots", lambda: [])
    args = build_parser().parse_args(["performance", "report", "--execution", h.execution_id])
    assert performance._cmd_performance(args) == 0
    report = capsys.readouterr().out
    assert f"usage={len(answers)}/{len(answers)}" in report and "model.completed/stop" in report
    assert [row["input_tokens"] for row in models] == [12, 13][:len(answers)]
    assert all(row["reason"] == "stop" and row["output_tokens"] == 8 for row in models)
    assert f"input={12 if len(answers) == 1 else 25}" in report and f"output={8 * len(answers)}" in report
    assert f"retries={len(answers) - 1}" in report
    if len(answers) > 1:
        assert models[1]["retry_reasons"] == {"structured_output": 1}
    assert "private-invalid" not in log.path.read_text() + report
