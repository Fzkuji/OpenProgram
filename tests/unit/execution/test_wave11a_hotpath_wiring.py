"""Wave 11A tests verifying hot-path wiring across routing, loop, webhooks, reloader, fork & broadcasts."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
import httpx
import pytest

from openprogram.interfaces.server.rate_limit import (
    TenantQuotaPolicy,
    get_default_rate_limiter,
    reset_default_rate_limiter,
)
from openprogram.interfaces.server.replay_buffer import FrameReplayBuffer
from openprogram.interfaces.server.routes.execution import lifecycle as lifecycle_routes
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
from openprogram.runtime.events import bus as bus_mod
from openprogram.runtime.events.bus import WS_FRAME_EVENT, get_event_bus, make_event
from openprogram.runtime.events.webhooks import (
    WebhookDeliveryWorker,
    WebhookDispatcher,
    WebhookStore,
    install_webhook_bus_bridge,
    uninstall_webhook_bus_bridge,
)
from openprogram.runtime.execution.counterfactual import fork_execution_live
from openprogram.runtime.execution.store import ExecutionStore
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


def test_webhook_bus_bridge_and_config_reloader_live_wiring(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(bus_mod, "_event_bus", bus_mod.create_event_bus())
    uninstall_webhook_bus_bridge()
    reset_default_rate_limiter()
    try:
        sd = tmp_path / "state"
        sd.mkdir()
        wh = WebhookStore(sd / "webhooks.db", state_dir=sd)
        sub, _ = wh.create_subscription("https://93.184.216.34/hook", workspace_id="ws-a", event_types=("turn.*",))

        delivered: list[tuple[str, dict]] = []

        def fake_sender(url: str, headers: dict[str, str], body: bytes):
            delivered.append((url, json.loads(body.decode("utf-8"))))
            return 200, None

        dispatcher = WebhookDispatcher(wh, sender=fake_sender)
        # Calling install twice is idempotent (no duplicate deliveries)
        install_webhook_bus_bridge(dispatcher)
        install_webhook_bus_bridge(dispatcher)

        bus = get_event_bus()
        # Noisy ws.frame is ignored unless explicitly subscribed
        bus.emit(make_event(WS_FRAME_EVENT, "server", {"workspace_id": "ws-a", "frame": {"type": "ping"}}))
        # Different workspace event is isolated
        bus.emit(make_event("turn.done", "loop", {"workspace_id": "ws-b", "answer": 2}))
        # Matching workspace & pattern is queued
        bus.emit(make_event("turn.done", "loop", {"workspace_id": "ws-a", "answer": 42}))

        worker = WebhookDeliveryWorker(wh, dispatcher)
        outcomes = worker.run_once()
        assert len(outcomes) == 1
        assert len(delivered) == 1
        assert delivered[0][1]["type"] == "turn.done"
        assert delivered[0][1]["payload"]["answer"] == 42
        assert sub.webhook_id
        wh.close()

        # ConfigReloader watcher + server tenant_rate_limiter hook
        cfg_box = {"rate_limit": {"rpm": 120, "burst": 10, "max_concurrent": 8, "tpm": 0}}
        reloader = ConfigReloader(reader=lambda: dict(cfg_box))
        try:
            install_default_reload_hooks(reloader)
            server_mod.register_server_reload_hooks(reloader)
            reloader.reload()
            assert get_default_rate_limiter().snapshot("t1")["policy"]["rpm"] == 120

            updated_ev = threading.Event()
            reloader.register_hook(
                "test_signal",
                lambda cfg, _changed: updated_ev.set() if cfg.get("rate_limit", {}).get("rpm") == 300 else None,
            )
            reloader.start_watcher(interval_s=0.05)
            assert reloader.watcher_running() is True
            cfg_box["rate_limit"] = {"rpm": 300, "burst": 20, "max_concurrent": 8, "tpm": 0}
            assert updated_ev.wait(timeout=2.0) is True
            assert get_default_rate_limiter().snapshot("t1")["policy"]["rpm"] == 300
        finally:
            reloader.stop_watcher(timeout_s=1.0)
            assert reloader.watcher_running() is False
    finally:
        uninstall_webhook_bus_bridge()
        reset_default_rate_limiter()


def test_fork_execution_live_continue_mode_and_rest_validation(tmp_path, monkeypatch) -> None:
    store = ExecutionStore(tmp_path / "exec.db")
    rev = store.create_revision(manifest={"kind": "agent", "version": 1})
    ex_no_ckpt = store.create_execution(session_id="sess-no", revision_id=rev.revision_id)

    with pytest.raises(ValueError, match="checkpoint_required"):
        asyncio.run(fork_execution_live(ex_no_ckpt.execution_id, store=store, mode="continue"))

    # Seed execution with input + published checkpoint
    ex = store.admit_execution(
        session_id="sess-1",
        revision_id=rev.revision_id,
        input_ref="msg:u1",
        input_hash="h1",
        entrypoint="chat",
        trusted_actor={"speaker_id": "owner"},
        config_snapshot_ref="cfg:1",
        user_message_id="u1",
        assistant_message_id="a1",
    )
    from openprogram.runtime.execution.attempts import AttemptStore
    from openprogram.runtime.execution.recovery.checkpoints import ExecutionCheckpointStore

    att_store = AttemptStore(store)
    att, ex_leased = att_store.lease(
        ex.execution_id,
        expected_version=ex.status_version,
        owner_id="worker:test",
    )
    att, ex_active = att_store.activate(
        att.attempt_id,
        generation=att.generation,
        expected_execution_version=ex_leased.status_version,
    )
    ckpt, _updated_ex = ExecutionCheckpointStore(store).publish(
        ex.execution_id,
        expected_version=ex_active.status_version,
        revision_id=rev.revision_id,
        parent_checkpoint_id=None,
        frontier=[{"step": 0, "name": "plan"}],
        state_refs={"step": 0},
        completed_actions=[],
        effect_receipts=[],
        child_frontier={},
        pending_command_ids=[],
        created_by_attempt_id=att.attempt_id,
    )

    activated: list[tuple[str, dict]] = []

    async def fake_activator(branch_id: str, cloned: dict):
        activated.append((branch_id, cloned))
        return {"attempt_id": f"att_{branch_id}", "started": True}

    res = asyncio.run(
        fork_execution_live(
            ex.execution_id,
            store=store,
            fork_at_step=0,
            override_model="claude-sonnet-4",
            override_prompt="Try safer refactor",
            mode="continue",
            activator=fake_activator,
            actor={"speaker_id": "api-key:k1"},
        )
    )
    assert res["mode"] == "continue"
    assert res["status"] == "running"
    assert res["source_checkpoint_id"] == ckpt.checkpoint_id
    assert res["continuation_ready"] is True
    assert res["cloned_input"]["cloned"] is True
    assert res["cloned_input"]["overrides"]["model"] == "claude-sonnet-4"
    assert res["continuation"]["started"] is True
    assert len(activated) == 1

    child = store.get_execution(res["branch_execution_id"])
    assert child is not None and child.parent_execution_id == ex.execution_id
    assert child.source_checkpoint_id == ckpt.checkpoint_id
    child_input = store.get_execution_input(child.execution_id)
    assert child_input is not None and child_input.assistant_message_id == f"{child.execution_id}_reply"

    # REST route returns 400 when checkpoint_required
    app = FastAPI()
    monkeypatch.setattr(lifecycle_routes, "run_for_conversation", lambda *a, **kw: None, raising=False)
    import openprogram.runtime.execution as exec_pkg

    monkeypatch.setattr(exec_pkg, "default_store", lambda: store)
    import openprogram.interfaces.server.rbac as rbac_mod

    monkeypatch.setattr(
        rbac_mod,
        "authorize_route_actor",
        lambda req, scope: ({"speaker_kind": "owner", "speaker_id": "owner"}, None, 0),
    )
    monkeypatch.setattr(lifecycle_routes, "_authorize_read", lambda *a, **kw: True)
    lifecycle_routes.register(app)

    async def _post_missing_ckpt():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r = await client.post(
                f"/api/executions/{ex_no_ckpt.execution_id}/fork-live",
                json={"mode": "continue"},
            )
            assert r.status_code == 400
            r_bad = await client.post(
                f"/api/executions/{ex.execution_id}/fork-live",
                json={"mode": "bogus"},
            )
            assert r_bad.status_code == 400

    asyncio.run(_post_missing_ckpt())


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
        scope={"state": {"authority": {"speaker_kind": "api_key", "scopes": ["executions:read"], "workspace_id": "ws-beta"}}}
    )
    ws_same = SimpleNamespace(
        scope={"state": {"authority": {"speaker_kind": "api_key", "scopes": ["executions:read"], "workspace_id": "ws-alpha"}}}
    )
    assert broadcasts._ws_allows_broadcast(ws_other, prepared.envelope, sid, ws_id) is False
    assert broadcasts._ws_allows_broadcast(ws_same, prepared.envelope, sid, ws_id) is True
