"""Wave 16A unit & integration tests: Gateway Inference Economics & Live Prompt Content Rollout."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes import anthropic_compatible as _routes_anthropic
from openprogram.interfaces.server.routes import openai_compatible as _routes_openai
from openprogram.interfaces.server.routes.settings import analytics as _routes_analytics
from openprogram.models.providers.streaming.budget import SpendCircuitBreaker
from openprogram.models.providers.streaming.response_cache import (
    GatewayResponseCache,
    get_gateway_response_cache,
    reset_gateway_response_cache,
)
from openprogram.models.providers.streaming.routing import (
    AdaptiveModelRouter,
    ModelRouteCandidate,
    hedged_execute,
    reset_adaptive_model_router,
)
from openprogram.operations.telemetry.prompt_rollouts import (
    PromptRolloutManager,
    reset_prompt_rollout_manager,
)
from openprogram.operations.worker.runner import _install_prompt_rollout_port
from openprogram.runtime.context.prompt_assembly import components as prompt_components
from openprogram.runtime.context.prompt_assembly.rollout_port import (
    reset_active_rollout_template,
    reset_prompt_rollout_port,
    resolve_active_prompt_variant,
    set_active_rollout_template,
)
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
    reset_state_backend_adapter,
)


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
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(home / ".openprogram"))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


@pytest.fixture(autouse=True)
def _clean_wave16a_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_gateway_response_cache()
    reset_adaptive_model_router()
    reset_prompt_rollout_manager()
    reset_prompt_rollout_port()
    reset_api_key_store()
    reset_state_backend_adapter()
    yield
    reset_gateway_response_cache()
    reset_adaptive_model_router()
    reset_prompt_rollout_manager()
    reset_prompt_rollout_port()
    reset_api_key_store()
    reset_state_backend_adapter()


def test_gateway_response_cache_exact_semantic_isolation_ttl_and_kv(tmp_path: Path):
    now_box = [1000.0]

    def _embed(text: str) -> list[float]:
        low = text.lower()
        if "capital" in low and "france" in low:
            return [0.99, 0.14, 0.0]
        if "paris" in low:
            return [0.97, 0.24, 0.0]
        return [0.0, 0.0, 1.0]

    adapter = LocalSQLiteStateAdapter(tmp_path / "cache_kv.db")
    try:
        cache_a = GatewayResponseCache(
            enabled=True,
            max_entries=16,
            default_ttl_s=60.0,
            semantic_threshold=0.92,
            adapter=adapter,
            embed_fn=_embed,
            clock=lambda: now_box[0],
        )
        # 1) Cache miss then store, exact hit on same workspace
        miss = cache_a.lookup(
            workspace_id="ws-a",
            org_id="org-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="What is the capital of France?",
            temperature=0.0,
        )
        assert miss.hit is False and miss.kind == "miss" and miss.header_value == "MISS"

        payload = {"id": "cmpl-1", "choices": [{"message": {"content": "Paris"}}]}
        key = cache_a.put(
            workspace_id="ws-a",
            org_id="org-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="What is the capital of France?",
            payload=payload,
            temperature=0.0,
            unit_cost_usd=0.0125,
        )
        assert key is not None

        hit = cache_a.lookup(
            workspace_id="ws-a",
            org_id="org-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="What is the capital of France?",
            temperature=0.0,
        )
        assert hit.hit is True and hit.kind == "exact" and hit.header_value == "HIT"
        assert hit.payload == payload
        assert hit.saved_cost_usd == pytest.approx(0.0125)

        # 2) Semantic similarity hit within ws-a
        sem = cache_a.lookup(
            workspace_id="ws-a",
            org_id="org-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="Tell me about Paris city",
            temperature=0.1,
        )
        assert sem.hit is True and sem.kind == "semantic" and sem.header_value == "SEMANTIC-HIT"
        assert sem.similarity >= 0.92

        # 3) Tenant isolation: ws-b cannot hit ws-a entry (exact or semantic)
        other_exact = cache_a.lookup(
            workspace_id="ws-b",
            org_id="org-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="What is the capital of France?",
            temperature=0.0,
        )
        assert other_exact.hit is False

        # 4) Bypass rules: temperature > 0.2, Cache-Control: no-cache, no-store, max-age expiration
        hot = cache_a.lookup(
            workspace_id="ws-a",
            org_id="org-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="What is the capital of France?",
            temperature=0.7,
        )
        assert hot.hit is False and hot.kind == "bypass" and hot.header_value == "BYPASS"

        no_c = cache_a.lookup(
            workspace_id="ws-a",
            org_id="org-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="What is the capital of France?",
            cache_control="no-cache",
        )
        assert no_c.hit is False and no_c.kind == "bypass"

        assert (
            cache_a.put(
                workspace_id="ws-a",
                org_id="org-1",
                endpoint="/v1/chat/completions",
                model="main",
                prompt_text="ephemeral",
                payload={"ok": True},
                cache_control="no-store",
            )
            is None
        )

        # Advance 10s: max-age=5 should miss while default TTL=60 hits
        now_box[0] += 10.0
        max_age_miss = cache_a.lookup(
            workspace_id="ws-a",
            org_id="org-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="What is the capital of France?",
            cache_control="max-age=5",
        )
        assert max_age_miss.hit is False

        # 5) Cross-worker KV hit on second worker instance without local in-memory entry
        cache_b = GatewayResponseCache(
            enabled=True,
            adapter=adapter,
            clock=lambda: now_box[0],
        )
        kv_hit = cache_b.lookup(
            workspace_id="ws-a",
            org_id="org-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="What is the capital of France?",
        )
        assert kv_hit.hit is True and kv_hit.kind == "exact" and kv_hit.payload == payload

        # 6) Telemetry tracks total_cost_saved_usd for exact + semantic hits (0.0125 * 2 = 0.025)
        st_a = cache_a.stats(workspace_id="ws-a")
        assert st_a["exact_hits"] == 1
        assert st_a["semantic_hits"] == 1
        assert st_a["total_cost_saved_usd"] == pytest.approx(0.025)
    finally:
        adapter.close()


def test_gateway_v1_endpoints_cache_headers_across_openai_responses_and_anthropic(
    monkeypatch: pytest.MonkeyPatch,
):
    from openprogram.runtime.agent_registry import manager
    import openprogram.runtime.conversation.turn_admission.owner_turn as owner_turn_mod
    import openprogram.state.store.session.conversation_work as conv_work_mod

    spec = manager.AgentSpec(id="main", name="Main", default=True, created_at=1.0)
    monkeypatch.setattr(manager, "list_ids", lambda: ["main"])
    monkeypatch.setattr(manager, "get", lambda agent_id: spec if agent_id == "main" else None)
    monkeypatch.setattr(manager, "get_default", lambda: spec)

    turn_calls = [0]

    async def _passthrough_run_for_conv(conv_id, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def _fake_start_owner_turn(session_id, agent_id, text, **kwargs):
        turn_calls[0] += 1
        on_done = kwargs.get("on_done")
        if callable(on_done):
            fake_res = SimpleNamespace(
                final_text=f"cached reply #{turn_calls[0]}",
                error_message=None,
                stop_reason="stop",
                usage={"input_tokens": 100, "output_tokens": 50},
            )
            on_done(fake_res)
        return f"exec-{turn_calls[0]}"

    monkeypatch.setattr(conv_work_mod, "run_for_conversation", _passthrough_run_for_conv)
    monkeypatch.setattr(owner_turn_mod, "start_owner_turn", _fake_start_owner_turn)
    monkeypatch.setattr(_routes_openai, "_new_conversation", lambda agent_id, authority=None: f"sess-{turn_calls[0]}")
    monkeypatch.setattr(_routes_anthropic, "_new_conversation", lambda agent_id, authority=None: f"asess-{turn_calls[0]}")

    gw_cache = get_gateway_response_cache()
    gw_cache.set_enabled(True)

    state = _auth_state()
    tok_gw = get_api_key_store().issue_key("gw-cache", scopes=("chat:read", "chat:write"), workspace_id="ws-gw")[0]
    raw_app = FastAPI()
    _routes_anthropic.register(raw_app)
    _routes_openai.register(raw_app)
    app = OwnerAuthMiddleware(raw_app, auth_state=state)
    hdr = {"Authorization": f"Bearer {tok_gw}"}

    with TestClient(app, base_url="http://127.0.0.1:18100") as client:
        # /v1/chat/completions MISS then HIT without invoking start_owner_turn twice
        r1 = client.post(
            "/v1/chat/completions",
            headers=hdr,
            json={"model": "main", "messages": [{"role": "user", "content": "Hello cache"}], "temperature": 0.0},
        )
        assert r1.status_code == 200, r1.text
        assert r1.headers.get("x-openprogram-cache") == "MISS"
        assert turn_calls[0] == 1

        r2 = client.post(
            "/v1/chat/completions",
            headers=hdr,
            json={"model": "main", "messages": [{"role": "user", "content": "Hello cache"}], "temperature": 0.0},
        )
        assert r2.status_code == 200, r2.text
        assert r2.headers.get("x-openprogram-cache") == "HIT"
        assert r2.json()["choices"][0]["message"]["content"] == "cached reply #1"
        assert turn_calls[0] == 1

        # Cache-Control: no-cache bypasses cached entry and invokes fresh turn
        r3 = client.post(
            "/v1/chat/completions",
            headers={**hdr, "Cache-Control": "no-cache"},
            json={"model": "main", "messages": [{"role": "user", "content": "Hello cache"}], "temperature": 0.0},
        )
        assert r3.status_code == 200
        assert r3.headers.get("x-openprogram-cache") == "BYPASS"
        assert turn_calls[0] == 2

        # /v1/responses MISS -> HIT
        rr1 = client.post("/v1/responses", headers=hdr, json={"model": "main", "input": "Ping responses"})
        assert rr1.status_code == 200
        assert rr1.headers.get("x-openprogram-cache") == "MISS"
        assert turn_calls[0] == 3

        rr2 = client.post("/v1/responses", headers=hdr, json={"model": "main", "input": "Ping responses"})
        assert rr2.status_code == 200
        assert rr2.headers.get("x-openprogram-cache") == "HIT"
        assert turn_calls[0] == 3

        # /v1/messages (Anthropic) MISS -> HIT
        am1 = client.post(
            "/v1/messages",
            headers=hdr,
            json={"model": "main", "max_tokens": 128, "messages": [{"role": "user", "content": "Ping anthropic"}]},
        )
        assert am1.status_code == 200, am1.text
        assert am1.headers.get("x-openprogram-cache") == "MISS"
        assert turn_calls[0] == 4

        am2 = client.post(
            "/v1/messages",
            headers=hdr,
            json={"model": "main", "max_tokens": 128, "messages": [{"role": "user", "content": "Ping anthropic"}]},
        )
        assert am2.status_code == 200
        assert am2.headers.get("x-openprogram-cache") == "HIT"
        assert turn_calls[0] == 4


def test_spend_circuit_breaker_soft_budget_downgrade_warn_and_block():
    breaker = SpendCircuitBreaker(
        tenant_cap_usd=10.0,
        soft_budget_ratio=0.80,
        downgrade_model_map={"gpt-5": "gpt-5-mini"},
    )
    breaker.record_spend(5.0, tenant_id="ws-1", session_id="s-1")
    act_allow = breaker.evaluate_budget_action(tenant_id="ws-1", session_id="s-1", model="gpt-5")
    assert act_allow["action"] == "allow"
    assert act_allow["target_model"] == "gpt-5"

    # Cross 80% soft threshold -> downgrade when model in downgrade map, warn otherwise
    breaker.record_spend(3.5, tenant_id="ws-1", session_id="s-1")
    act_down = breaker.evaluate_budget_action(tenant_id="ws-1", session_id="s-1", model="gpt-5")
    assert act_down["action"] == "downgrade"
    assert act_down["original_model"] == "gpt-5"
    assert act_down["target_model"] == "gpt-5-mini"
    assert act_down["ratio"] == pytest.approx(0.85)

    act_warn = breaker.evaluate_budget_action(tenant_id="ws-1", session_id="s-1", model="claude-sonnet")
    assert act_warn["action"] == "warn"
    assert act_warn["target_model"] == "claude-sonnet"

    # Cross 100% hard threshold -> block
    breaker.record_spend(1.5, tenant_id="ws-1", session_id="s-1")
    act_block = breaker.evaluate_budget_action(tenant_id="ws-1", session_id="s-1", model="gpt-5")
    assert act_block["action"] == "block"


def test_adaptive_router_shared_rate_limits_and_hedged_execute(tmp_path: Path):
    adapter = LocalSQLiteStateAdapter(tmp_path / "router_rl.db")
    try:
        r1 = AdaptiveModelRouter(adapter=adapter)
        r2 = AdaptiveModelRouter(adapter=adapter)

        cand_primary = ModelRouteCandidate(provider="openai", model_id="gpt-5", priority=1)
        cand_backup = ModelRouteCandidate(provider="anthropic", model_id="claude-sonnet", priority=2)

        # r1 records a 429 cooldown for openai/gpt-5; r2 sees it via shared SQLite KV & deprioritizes it
        r1.record_rate_limit("openai", "gpt-5", retry_after_s=30.0)
        rem = r2.rate_limit_remaining_s("openai", "gpt-5")
        assert rem > 15.0
        ranked = r2.rank_candidates([cand_primary, cand_backup])
        assert ranked[0].provider == "anthropic"

        # Hedged execution: slow primary waits on Event until hedge backup wins & cancels primary
        cancelled: list[str] = []
        hold_primary = asyncio.Event()

        async def _slow_primary_wins_hedge(cand: ModelRouteCandidate) -> str:
            if cand.provider == "openai":
                try:
                    await hold_primary.wait()
                    return "primary-late"
                except asyncio.CancelledError:
                    cancelled.append(cand.provider)
                    raise
            await asyncio.sleep(0)
            return "backup-fast"

        winner, result, is_hedge = asyncio.run(
            hedged_execute([cand_primary, cand_backup], _slow_primary_wins_hedge, hedge_delay_s=0.01)
        )
        assert winner == cand_backup
        assert result == "backup-fast"
        assert is_hedge is True
        assert cancelled == ["openai"]

        # Primary fast error before hedge triggers -> falls back immediately to backup
        async def _primary_raises(cand: ModelRouteCandidate) -> str:
            if cand.provider == "openai":
                raise RuntimeError("upstream 500")
            return "backup-recovered"

        winner2, res2, is_hedge2 = asyncio.run(
            hedged_execute([cand_primary, cand_backup], _primary_raises, hedge_delay_s=0.2)
        )
        assert winner2 == cand_backup
        assert res2 == "backup-recovered"
        assert is_hedge2 is True
    finally:
        adapter.close()


def test_live_prompt_template_registry_rest_api_and_system_prompt_injection(tmp_path: Path):
    # 1) DB Migration v2 + template API CRUD + resolve_version enrichment
    app = FastAPI()
    _routes_analytics.register(app)
    keys = get_api_key_store()
    tok_rw = keys.issue_key("pm-rw", scopes=("analytics:read", "analytics:write", "prompts:manage"), workspace_id="ws-p")[0]
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    put_res = client.put(
        "/api/analytics/prompts/system_main/templates/2",
        headers={"Authorization": f"Bearer {tok_rw}"},
        json={
            "workspace_id": "ws-p",
            "mode": "append",
            "template_body": "Canary instruction for {{agent_name}} in {{workspace_id}}.",
        },
    )
    assert put_res.status_code == 200, put_res.text
    got_res = client.get(
        "/api/analytics/prompts/system_main/templates/2?workspace_id=ws-p",
        headers={"Authorization": f"Bearer {tok_rw}"},
    )
    assert got_res.status_code == 200
    assert got_res.json()["mode"] == "append"

    from openprogram.operations.telemetry.prompt_rollouts import get_prompt_rollout_manager

    mgr = get_prompt_rollout_manager()
    mgr.set_rollout(
        "system_main",
        workspace_id="ws-p",
        baseline_version=1,
        canary_version=2,
        canary_percent=100,
    )
    resolved = mgr.resolve_version("system_main", workspace_id="ws-p", sticky_key="conv-1")
    assert resolved["version"] == 2
    assert resolved["template_mode"] == "append"
    assert resolved["template_body"] == "Canary instruction for {{agent_name}} in {{workspace_id}}."
    assert len(resolved["prompt_hash"]) == 64

    # 2) PromptRolloutPort wiring + ContextVar template injection across append/prepend/replace
    _install_prompt_rollout_port(mgr)
    port_sel = resolve_active_prompt_variant("system_main", workspace_id="ws-p", sticky_key="conv-1")
    assert isinstance(port_sel, dict) and port_sel["version"] == 2

    fake_agent = SimpleNamespace(
        id="agent-alpha",
        name="AlphaCoder",
        role="developer",
        instructions="Always write tests.",
        system_prompt="Base System Prompt.",
        workspace_id="ws-p",
    )

    tok_app = set_active_rollout_template(resolved)
    try:
        prompt_append = prompt_components.build_system_prompt(fake_agent)
        assert "Canary instruction for AlphaCoder in ws-p." in prompt_append
        assert "Base System Prompt." in prompt_append
        assert prompt_append.index("Base System Prompt.") < prompt_append.index("Canary instruction for AlphaCoder in ws-p.")
    finally:
        reset_active_rollout_template(tok_app)

    tok_rep = set_active_rollout_template(
        {
            "version": 3,
            "template_mode": "replace",
            "template_body": "Replaced prompt for {{agent_id}}.",
        }
    )
    try:
        prompt_replace = prompt_components.build_system_prompt(fake_agent)
        assert "Replaced prompt for agent-alpha." in prompt_replace
        assert "Base System Prompt." not in prompt_replace
    finally:
        reset_active_rollout_template(tok_rep)

    tok_pre = set_active_rollout_template(
        {
            "version": 4,
            "template_mode": "prepend",
            "template_body": "HEADER {{agent_name}}",
        }
    )
    try:
        prompt_prepend = prompt_components.build_system_prompt(fake_agent)
        assert "HEADER AlphaCoder" in prompt_prepend
        assert "Base System Prompt." in prompt_prepend
        assert prompt_prepend.index("HEADER AlphaCoder") < prompt_prepend.index("Base System Prompt.")
    finally:
        reset_active_rollout_template(tok_pre)
