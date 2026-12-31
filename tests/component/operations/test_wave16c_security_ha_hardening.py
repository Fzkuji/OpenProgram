"""Spend limits as a /v1 caller sees them, cooldowns after a 429, and the limits of a live stream."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes import openai_compatible as _routes_openai
from openprogram.models.providers.failures import failover as failover_mod
from openprogram.models.providers.streaming.budget import (
    SpendCircuitBreaker,
    get_spend_circuit_breaker,
    reset_spend_circuit_breaker,
)
from openprogram.models.providers.streaming.routing import (
    AdaptiveModelRouter,
    get_adaptive_model_router,
    reset_adaptive_model_router,
)
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
    reset_state_backend_adapter,
)
from openprogram.state.live_events import (
    LiveEventBus,
    SSEConnectionLimitError,
    reset_live_event_bus,
)
from tests.component.operations.limited_sign_in import limited_sign_in  # noqa: F401


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=frozenset({"http://127.0.0.1:18100"}),
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(home / ".openprogram"))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


@pytest.fixture(autouse=True)
def _clean_wave16c_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_spend_circuit_breaker()
    reset_adaptive_model_router()
    reset_live_event_bus()
    reset_state_backend_adapter()
    yield
    reset_spend_circuit_breaker()
    reset_adaptive_model_router()
    reset_live_event_bus()
    reset_state_backend_adapter()


def test_a_v1_call_moves_to_the_smaller_model_near_the_limit_and_stops_at_it(
    monkeypatch: pytest.MonkeyPatch, limited_sign_in,  # noqa: F811
):
    from openprogram.runtime.agent_registry import manager
    import openprogram.runtime.conversation.turn_admission.owner_turn as owner_turn_mod
    import openprogram.state.store.session.conversation_work as conv_work_mod

    specs = {
        "main": manager.AgentSpec(id="main", name="Main", default=True, created_at=1.0),
        "main-mini": manager.AgentSpec(id="main-mini", name="Main Mini", default=False, created_at=2.0),
    }
    monkeypatch.setattr(manager, "list_ids", lambda: list(specs.keys()))
    monkeypatch.setattr(manager, "get", lambda agent_id: specs.get(agent_id))
    monkeypatch.setattr(manager, "get_default", lambda: specs["main"])

    executed: list[str] = []

    async def _passthrough_run_for_conv(conv_id, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def _fake_start_owner_turn(session_id, agent_id, text, **kwargs):
        executed.append(agent_id)
        on_done = kwargs.get("on_done")
        if callable(on_done):
            on_done(
                SimpleNamespace(
                    final_text="done",
                    error_message=None,
                    stop_reason="stop",
                    usage={"input_tokens": 1000, "output_tokens": 500, "cost_usd": 0.02},
                )
            )
        return f"exec-{len(executed)}"

    monkeypatch.setattr(conv_work_mod, "run_for_conversation", _passthrough_run_for_conv)
    monkeypatch.setattr(owner_turn_mod, "start_owner_turn", _fake_start_owner_turn)
    monkeypatch.setattr(_routes_openai, "_new_conversation", lambda agent_id, authority=None: f"sess-{len(executed)}")

    app = FastAPI()
    _routes_openai.register(app)
    caller = limited_sign_in("chat:read", "chat:write", workspace_id="ws-gw")
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    brk = get_spend_circuit_breaker()
    brk.set_caps(tenant_cap_usd=10.0)
    brk.configure_soft_budget(soft_budget_ratio=0.80, downgrade_model_map={"main": "main-mini"})
    brk.record_spend(8.5, tenant_id="ws-gw")
    soft_r = client.post(
        "/v1/chat/completions",
        headers=caller,
        json={"model": "main", "messages": [{"role": "user", "content": "Budget check"}]},
    )
    assert soft_r.status_code == 200
    assert soft_r.headers.get("x-openprogram-budget-action") == "downgrade"
    assert soft_r.headers.get("x-openprogram-target-model") == "main-mini"
    assert soft_r.headers.get("x-openprogram-effective-model") == "main-mini"
    assert executed == ["main-mini"]

    brk.record_spend(2.0, tenant_id="ws-gw")
    hard_r = client.post(
        "/v1/chat/completions",
        headers=caller,
        json={"model": "main", "messages": [{"role": "user", "content": "Blocked budget"}]},
    )
    assert hard_r.status_code == 429
    assert hard_r.json()["error"]["code"] == "budget_exhausted"


def test_a_spend_limit_of_zero_blocks() -> None:
    brk_zero = SpendCircuitBreaker(tenant_cap_usd=0.0)
    act_zero = brk_zero.evaluate_budget_action(tenant_id="ws-frozen", model="gpt-5")
    assert act_zero["action"] == "block"


def test_a_shorter_cooldown_does_not_shrink_a_longer_one(tmp_path: Path):
    rl_adapter = LocalSQLiteStateAdapter(tmp_path / "rl_cas.db")
    r1 = AdaptiveModelRouter(adapter=rl_adapter)
    r2 = AdaptiveModelRouter(adapter=rl_adapter)
    try:
        dl_long = r1.record_rate_limit("openai", "gpt-5", retry_after_s=60.0)
        dl_short = r2.record_rate_limit("openai", "gpt-5", retry_after_s=5.0)
        assert dl_short >= dl_long - 1.0 or dl_short >= 30.0
        assert r2.rate_limit_remaining_s("openai", "gpt-5") > 20.0
    finally:
        rl_adapter.close()


def test_a_429_that_leads_to_another_model_starts_a_cooldown():
    class _RateLimitErr(RuntimeError):
        http_status = 429
        retry_after = 45.0

    class _StreamCand:
        def __init__(self, provider: str, model_id: str):
            self.provider = provider
            self.id = model_id

    async def _run_failover_rl():
        calls = [0]

        async def _empty_primary():
            calls[0] += 1
            if calls[0] == 1:
                raise _RateLimitErr("429 Too Many Requests")
            yield SimpleNamespace(type="start")
            yield SimpleNamespace(type="done", message=SimpleNamespace(content="ok"))

        stream = failover_mod.stream_with_failover(
            lambda _c, _ctx, _opts: _empty_primary(),
            _StreamCand("prov-rl", "m-rl"),
            None,
            None,
            [_StreamCand("prov-ok", "m-ok")],
        )
        events = [ev async for ev in stream]
        assert events[-1].type == "done"

    asyncio.run(_run_failover_rl())

    assert get_adaptive_model_router().rate_limit_remaining_s("prov-rl", "m-rl") > 20.0


def test_wave16c_live_pubsub_stream_limits_pagination_gap(tmp_path: Path):
    adapter = LocalSQLiteStateAdapter(tmp_path / "sse_hard.db")
    try:
        bus = LiveEventBus(adapter=adapter, max_total_streams=2, max_per_workspace=1)
        bus.acquire_stream_slot("ws-cap")
        with pytest.raises(SSEConnectionLimitError):
            bus.acquire_stream_slot("ws-cap")
        bus.release_stream_slot("ws-cap")

        # Publish 250 events on chan:big and verify once=True drains all 250
        for i in range(250):
            bus.publish("chan:big", "tick", {"i": i}, workspace_id="ws-p")

        async def _drain_all() -> list[str]:
            return [f async for f in bus.stream_sse("chan:big", after_seq=0, once=True, workspace_id="ws-p")]

        all_frames = asyncio.run(_drain_all())
        assert len(all_frames) == 250

        # Requesting stale after_seq where first available seq > after_seq + 1 emits gap_detected
        bus.publish("chan:gap", "e1", {"n": 1}, workspace_id="ws-p")
        seq2 = bus.publish("chan:gap", "e2", {"n": 2}, workspace_id="ws-p")
        assert seq2 >= 2

        async def _gap_frames() -> list[str]:
            # Simulate client at after_seq=1 when only seq > 2 remains -> test with fresh adapter trimmed or higher seq
            return [f async for f in bus.stream_sse("chan:gap", after_seq=0, once=True, workspace_id="ws-p")]

        assert len(asyncio.run(_gap_frames())) == 2

        # Direct gap test with simulated trimmed replay
        class _TrimmedAdapter:
            def publish(self, ch, pl):
                return 10

            def replay_since(self, ch, after_seq, limit=200):
                return [(10, '{"type":"ev","data":{}}')]

        gbus = LiveEventBus(adapter=_TrimmedAdapter())

        async def _consume_gap():
            return [f async for f in gbus.stream_sse("chan:trim", after_seq=3, once=True)]

        gframes = asyncio.run(_consume_gap())
        assert "event: gap_detected" in gframes[0]
        assert "event: ev" in gframes[1]
    finally:
        adapter.close()
