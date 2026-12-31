"""Wave 11A tests verifying hot-path wiring across routing, loop, reloader & broadcasts."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace
from typing import Any

from openprogram.interfaces.server.replay_buffer import FrameReplayBuffer
import openprogram.interfaces.server.server as server_mod
from openprogram.interfaces.server.server_runtime import broadcasts
from openprogram.models.providers.failures.circuit_breaker import get_circuit_breaker
from openprogram.models.providers.failures.errors import ErrorReason, LLMError
from openprogram.models.providers.failures.failover import stream_with_failover
from openprogram.models.providers.streaming.routing import (
    get_adaptive_model_router,
    reset_adaptive_model_router,
)
from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    Context,
    EventDone,
    EventStart,
    EventTextDelta,
    EventTextEnd,
    EventTextStart,
    Model,
    SimpleStreamOptions,
    TextContent,
    ToolCall,
    UserMessage,
)
from openprogram.operations.worker.config_reloader import (
    ConfigReloader,
    install_default_reload_hooks,
)
from openprogram.runtime.agent.loop import agent_loop
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
from openprogram.models.providers.structured_output import normalize_response_format
from openprogram.state.store.session.files import spill as _spill


def _fake_model(provider: str, model_id: str, *, context_window: int = 10_000, max_tokens: int = 8192) -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api="completion",
        provider=provider,
        base_url="https://example.invalid",
        context_window=context_window,
        max_tokens=max_tokens,
    )


def _assistant(text: str, *, provider: str = "fake", model: str = "fake", tool_calls: list[ToolCall] | None = None) -> AssistantMessage:
    content: list[Any] = [TextContent(text=text)] if text else []
    if tool_calls:
        content.extend(tool_calls)
    return AssistantMessage(
        content=content,
        api="completion",
        provider=provider,
        model=model,
        stop_reason="toolUse" if tool_calls else "stop",
        timestamp=int(time.time() * 1000),
    )


def test_stream_with_failover_wires_adaptive_router(monkeypatch) -> None:
    reset_adaptive_model_router()
    get_circuit_breaker().reset()
    try:
        router = get_adaptive_model_router()
        m_primary = _fake_model("p1", "m-prim")
        m_slow_fb = _fake_model("p2", "m-slow")
        m_fast_fb = _fake_model("p3", "m-fast")

        # Seed EWMA telemetry: slow fallback has slower latency & an error, fast fallback is healthy & fast
        router.record_outcome("p2", "m-slow", latency_ms=2500.0, ok=False)
        router.record_outcome("p3", "m-fast", latency_ms=25.0, ok=True)

        tried: list[str] = []

        def base_stream_fn(cand, context, options):
            del context, options
            tried.append(f"{cand.provider}/{cand.id}")
            if cand.id == "m-prim":
                raise LLMError("overloaded", reason=ErrorReason.PROVIDER_INTERNAL, http_status=503)
            msg = _assistant("ok", provider=cand.provider, model=cand.id)

            async def _events():
                yield EventStart(partial=msg)
                yield EventDone(reason="stop", message=msg)

            return _events()

        async def _run():
            out = stream_with_failover(
                base_stream_fn,
                m_primary,
                Context(messages=[]),
                SimpleStreamOptions(),
                [m_slow_fb, m_fast_fb],
            )
            return await out.result()

        res = asyncio.run(_run())
        assert res.model == "m-fast"
        # Primary ran first, then EWMA chose fast fallback over slow fallback
        assert tried == ["p1/m-prim", "p3/m-fast"]
        assert router.has_samples("p1", "m-prim")
        assert router.has_samples("p3", "m-fast")
        assert router.is_degraded("p1", "m-prim")

        # Next call with OPENPROGRAM_ADAPTIVE_ROUTING=1 bypasses degraded primary straight to m-fast
        monkeypatch.setenv("OPENPROGRAM_ADAPTIVE_ROUTING", "1")
        tried.clear()
        res2 = asyncio.run(_run())
        assert res2.model == "m-fast"
        assert tried == ["p3/m-fast"]
    finally:
        reset_adaptive_model_router()
        get_circuit_breaker().reset()


def test_agent_loop_json_repair_and_headroom_spill() -> None:
    # 1. Deterministic JSON repair avoids extra LLM repair call on markdown fence + trailing comma
    calls = 0

    def stream_repair_fn(model, context, options):
        nonlocal calls
        del model, context, options
        calls += 1
        if calls > 1:
            raise AssertionError("deterministic repair should avoid a second provider turn")
        msg = _assistant('```json\n{"answer": 42,}\n```')

        async def _events():
            empty = msg.model_copy(update={"content": [TextContent(text="")]})
            yield EventStart(partial=empty)
            yield EventTextStart(content_index=0, partial=empty)
            yield EventTextDelta(content_index=0, delta=msg.content[0].text, partial=msg)
            yield EventTextEnd(content_index=0, content=msg.content[0].text, partial=msg)
            yield EventDone(reason="stop", message=msg)

        return _events()

    cfg = AgentLoopConfig(
        model=_fake_model("fake", "fake"),
        response_format=normalize_response_format({
            "type": "json_schema",
            "schema": {
                "type": "object",
                "properties": {"answer": {"type": "integer"}},
                "required": ["answer"],
                "additionalProperties": False,
            },
            "fallback": "prompt",
            "max_validation_retries": 1,
        }),
        convert_to_llm=lambda messages: messages,
    )

    async def _run_structured():
        st = agent_loop([UserMessage(content="answer 42", timestamp=1)], AgentContext(), cfg, stream_fn=stream_repair_fn)
        return await st.result()

    msgs = asyncio.run(_run_structured())
    assert calls == 1
    assert msgs[-1].structured_output == {"answer": 42}

    # 2. High context occupancy dynamically lowers _spill.result_cap() during tool execution
    observed_caps: list[int] = []

    async def _probe_exec(tool_call_id, params, signal=None, on_update=None):
        del tool_call_id, params, signal, on_update
        observed_caps.append(_spill.result_cap())
        return AgentToolResult(content=[TextContent(text="ok")])

    probe_tool = AgentTool(
        name="probe_cap",
        label="probe_cap",
        description="check spill cap",
        parameters={"type": "object", "properties": {}},
        execute=_probe_exec,
    )

    def _run_with_history(msg_text: str) -> int:
        observed_caps.clear()
        turn = 0

        def sfn(model, context, options):
            nonlocal turn
            del model, context, options
            turn += 1
            if turn == 1:
                m = _assistant("", tool_calls=[ToolCall(id="tc1", name="probe_cap", arguments={})])
            else:
                m = _assistant("done")

            async def _ev():
                yield EventStart(partial=m)
                yield EventDone(reason=m.stop_reason, message=m)

            return _ev()

        c = AgentLoopConfig(
            model=_fake_model("fake", "fake", context_window=10_000, max_tokens=200),
            convert_to_llm=lambda ms: ms,
        )

        async def _go():
            s = agent_loop(
                [UserMessage(content=msg_text, timestamp=1)],
                AgentContext(tools=[probe_tool]),
                c,
                stream_fn=sfn,
            )
            await s.result()

        asyncio.run(_go())
        return observed_caps[0]

    cap_low = _run_with_history("short")
    cap_high = _run_with_history("word " * 8000)
    assert cap_high < cap_low


def test_config_reloader_watcher_calls_hooks_on_a_change() -> None:
    cfg_box = {"limits": {"cap": 120}}
    seen: list[int] = []
    updated_ev = threading.Event()

    def _hook(cfg, _changed):
        seen.append(cfg["limits"]["cap"])
        if cfg["limits"]["cap"] == 300:
            updated_ev.set()

    reloader = ConfigReloader(reader=lambda: dict(cfg_box))
    try:
        install_default_reload_hooks(reloader)
        server_mod.register_server_reload_hooks(reloader)
        reloader.register_hook("test_signal", _hook)
        reloader.reload()
        assert seen == [120]

        reloader.start_watcher(interval_s=0.05)
        assert reloader.watcher_running() is True
        cfg_box["limits"] = {"cap": 300}
        assert updated_ev.wait(timeout=2.0) is True
    finally:
        reloader.stop_watcher(timeout_s=1.0)
        assert reloader.watcher_running() is False


def test_broadcast_prepare_and_record_single_serialization(monkeypatch) -> None:
    buf = FrameReplayBuffer(max_frames=32)
    monkeypatch.setattr("openprogram.interfaces.server.replay_buffer.get_replay_buffer", lambda: buf)

    import openprogram.interfaces.server.ws_delivery as wd_mod
    from openprogram.host._platform import json_codec

    dumps_calls = 0
    loads_calls = 0
    real_dumps = json_codec.dumps_text
    real_loads = json_codec.loads

    def counting_dumps(*args, **kwargs):
        nonlocal dumps_calls
        dumps_calls += 1
        return real_dumps(*args, **kwargs)

    def counting_loads(*args, **kwargs):
        nonlocal loads_calls
        loads_calls += 1
        return real_loads(*args, **kwargs)

    monkeypatch.setattr(json_codec, "dumps_text", counting_dumps)
    monkeypatch.setattr(json_codec, "loads", counting_loads)
    monkeypatch.setattr(wd_mod, "_json_dumps", counting_dumps)
    monkeypatch.setattr(wd_mod, "_json_loads", counting_loads)
    monkeypatch.setattr(json, "dumps", counting_dumps)
    monkeypatch.setattr(json, "loads", counting_loads)

    prepared, sid, ws_id = broadcasts._prepare_and_record(
        {"type": "chat_delta", "session_id": "s-1", "workspace_id": "ws-alpha", "text": "hi"}
    )
    assert sid == "s-1"
    assert ws_id == "ws-alpha"
    assert prepared.envelope["seq"] == 1
    assert real_loads(prepared.payload)["seq"] == 1
    assert dumps_calls == 1
    assert loads_calls == 0

    # Fail-closed WS tenant check still enforces workspace_id isolation
    ws_other = SimpleNamespace(
        scope={"state": {"authority": {"speaker_kind": "oauth_client", "scopes": ["executions:read"], "workspace_id": "ws-beta"}}}
    )
    ws_same = SimpleNamespace(
        scope={"state": {"authority": {"speaker_kind": "oauth_client", "scopes": ["executions:read"], "workspace_id": "ws-alpha"}}}
    )
    assert broadcasts._ws_allows_broadcast(ws_other, prepared.envelope, sid, ws_id) is False
    assert broadcasts._ws_allows_broadcast(ws_same, prepared.envelope, sid, ws_id) is True
