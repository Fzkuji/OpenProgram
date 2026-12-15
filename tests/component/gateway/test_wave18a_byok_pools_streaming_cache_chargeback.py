"""Wave 18A unit & integration tests: Tenant BYOK Pools, Weighted Failover, Chargeback & SSE Cache Replay."""
from __future__ import annotations

import asyncio
from collections import Counter
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes import anthropic_compatible as _routes_anthropic
from openprogram.interfaces.server.routes import openai_compatible as _routes_openai
from openprogram.interfaces.server.routes.identity import provider_pools as _routes_pools
from openprogram.interfaces.server.routes.settings import usage as _routes_usage
from openprogram.models.auth.store import set_store_for_testing
from openprogram.models.auth.tenant_resolver import (
    DeploymentRateTracker,
    TenantByokPolicyError,
    reset_tenant_resolver_state,
    select_tenant_deployment,
)
from openprogram.models.providers.failures.errors import LLMError
from openprogram.models.providers.streaming.budget import (
    SpendCircuitBreaker,
    clear_budget_alert_hooks,
    forward_usage_to_spend_breaker,
    get_spend_circuit_breaker,
    register_budget_alert_hook,
    reset_spend_circuit_breaker,
)
from openprogram.models.providers.streaming.credential_failover import with_credential
from openprogram.models.providers.streaming.response_cache import (
    GatewayResponseCache,
    get_gateway_response_cache,
    reset_gateway_response_cache,
)
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    Model,
    SimpleStreamOptions,
    TextContent,
    Usage,
    UsageCost,
)
from openprogram.models.usage.context import usage_scope
from openprogram.models.usage.event import UsageEvent
from openprogram.models.usage.ledger import UsageLedger, default_ledger
from openprogram.models.usage.recorder import build_message_event
from openprogram.runtime.evals.live_hook import get_live_guardrail_registry, reset_live_guardrail_registry
from openprogram.state.safeguards.dlp import DLPPolicy, get_dlp_engine, reset_dlp_engine
from openprogram.state.org_hierarchy import get_org_hierarchy_store, reset_org_hierarchy_store
from openprogram.state.provider_pools import (
    TenantProviderPoolStore,
    get_tenant_provider_pool_store,
    reset_tenant_provider_pool_store,
)
from openprogram.state.secrets.vault import get_secret_vault, reset_secret_vault
from openprogram.state.tenant_quotas import get_tenant_quota_store, reset_tenant_quota_store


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
def _clean_wave18a_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    default_ledger.close()
    reset_tenant_provider_pool_store()
    reset_tenant_resolver_state()
    reset_secret_vault()
    reset_org_hierarchy_store()
    reset_tenant_quota_store()
    reset_spend_circuit_breaker()
    clear_budget_alert_hooks()
    reset_gateway_response_cache()
    reset_api_key_store()
    reset_dlp_engine()
    reset_live_guardrail_registry()
    set_store_for_testing(None)
    yield
    default_ledger.close()
    reset_tenant_provider_pool_store()
    reset_tenant_resolver_state()
    reset_secret_vault()
    reset_org_hierarchy_store()
    reset_tenant_quota_store()
    reset_spend_circuit_breaker()
    clear_budget_alert_hooks()
    reset_gateway_response_cache()
    reset_api_key_store()
    reset_dlp_engine()
    reset_live_guardrail_registry()
    set_store_for_testing(None)


def test_wave18a_provider_pool_store_hierarchy_and_secret_containment(tmp_path: Path):
    store = TenantProviderPoolStore(tmp_path / "pools.sqlite")
    try:
        org_dep = store.upsert_deployment(
            scope_type="org",
            scope_id="org-acme",
            provider="openai",
            secret_name="org_key_1",
            deployment_id="dep-org",
            label="Org OpenAI",
            weight=100,
            priority=50,
            billing_mode="byok",
            markup_bps=250,
        )
        ws_dep = store.upsert_deployment(
            scope_type="workspace",
            scope_id="ws-alpha",
            provider="openai",
            secret_name="ws_key_1",
            deployment_id="dep-ws",
            label="Workspace OpenAI",
            weight=200,
            priority=100,
            billing_mode="byok",
        )
        store.set_policy("org", "org-acme", "openai", byok_only=True)

        with pytest.raises(ValueError, match="secret_scope"):
            store.upsert_deployment(
                scope_type="workspace",
                scope_id="ws-alpha",
                provider="openai",
                secret_scope_type="workspace",
                secret_scope_id="ws-victim",
                secret_name="victim_key",
            )

        effective, byok_only = store.resolve_effective_pool(
            "openai",
            org_id="org-acme",
            workspace_id="ws-alpha",
        )
        assert byok_only is True
        # Workspace deployment precedes org deployment even with higher numeric priority value.
        assert [d.deployment_id for d in effective] == [ws_dep.deployment_id, org_dep.deployment_id]

        raw_sql_text = sqlite3.connect(str(tmp_path / "pools.sqlite")).execute(
            "SELECT * FROM tenant_provider_deployments"
        ).fetchall()
        assert len(raw_sql_text) == 2
        assert "sk-" not in json.dumps([list(r) for r in raw_sql_text])

        updated = store.update_deployment("dep-ws", weight=500, rpm_limit=60)
        assert updated is not None and updated.weight == 500 and updated.rpm_limit == 60
        assert store.delete_deployment("dep-org") is True
        assert store.get_deployment("dep-org") is None
    finally:
        store.close()


def test_wave18a_tenant_resolver_weighted_rpm_failover_and_byok_only_fail_closed():
    vault = get_secret_vault()
    vault.set_secret("workspace", "ws-pool", "key_a", "sk-tenant-a")
    vault.set_secret("workspace", "ws-pool", "key_b", "sk-tenant-b")

    pools = get_tenant_provider_pool_store()
    pools.upsert_deployment(
        scope_type="workspace",
        scope_id="ws-pool",
        provider="openai",
        deployment_id="dep-a",
        secret_name="key_a",
        weight=300,
        priority=10,
        billing_mode="byok",
        markup_bps=1500,
    )
    pools.upsert_deployment(
        scope_type="workspace",
        scope_id="ws-pool",
        provider="openai",
        deployment_id="dep-b",
        secret_name="key_b",
        weight=100,
        priority=10,
        billing_mode="byok",
        markup_bps=0,
    )

    tracker = DeploymentRateTracker()
    counts: Counter[str] = Counter()
    for _ in range(20):
        res = select_tenant_deployment("openai", workspace_id="ws-pool", tracker=tracker)
        assert res is not None
        counts[res.deployment.deployment_id] += 1
    assert counts["dep-a"] == 15
    assert counts["dep-b"] == 5

    # RPM cap shedding: dep-a capped at 1 rpm -> second call shifts cleanly to dep-b
    pools.update_deployment("dep-a", rpm_limit=1)
    tracker.reset()
    first = select_tenant_deployment("openai", workspace_id="ws-pool", tracker=tracker)
    assert first is not None and first.deployment.deployment_id == "dep-a"
    tracker.record_request("dep-a")
    second = select_tenant_deployment("openai", workspace_id="ws-pool", tracker=tracker)
    assert second is not None and second.deployment.deployment_id == "dep-b"

    # Full failover + billing_mode/markup propagation through with_credential()
    pools.update_deployment("dep-a", rpm_limit=None)
    reset_tenant_resolver_state()
    model = Model(
        id="gpt-4o",
        name="GPT-4o",
        api="openai-completions",
        provider="openai",
        base_url="https://api.openai.com/v1",
        cost={"input": 2.0, "output": 8.0, "cacheRead": 0.0, "cacheWrite": 0.0},
    )
    seen_keys: list[str] = []

    class _RateLimitErr(Exception):
        http_status = 429
        retry_after_s = 30.0

    async def _attempt(opts: SimpleStreamOptions):
        key = opts.api_key or ""
        seen_keys.append(key)
        if key == "sk-tenant-a":
            raise _RateLimitErr("rate limit hit on dep-a")
        msg = AssistantMessage(
            role="assistant",
            content=[TextContent(type="text", text="ok from b")],
            api="openai-completions",
            provider="openai",
            model="gpt-4o",
            timestamp=1,
            usage=Usage(
                input=1_000_000,
                output=0,
                total_tokens=1_000_000,
                cost=UsageCost(input=2.0, total=2.0),
            ),
        )
        yield EventDone(reason="stop", message=msg)

    async def _run_failover() -> list[Any]:
        out: list[Any] = []
        with usage_scope(org_id="org-pool", workspace_id="ws-pool"):
            async for ev in with_credential(model, SimpleStreamOptions(), _attempt):
                if getattr(ev, "type", None) == "done":
                    evt = build_message_event(model, ev.message, session_id="s-byok")
                    assert evt is not None
                    assert evt.billing_mode == "byok"
                    assert evt.org_id == "org-pool"
                    assert evt.workspace_id == "ws-pool"
                out.append(ev)
        return out

    events = asyncio.run(_run_failover())
    assert seen_keys == ["sk-tenant-a", "sk-tenant-b"]
    done_ev = next(e for e in events if getattr(e, "type", None) == "done")
    assert done_ev.message.credential_id == "pool:byok:dep-b"

    # Verify byok_only=True fails closed when all tenant keys are blocked/missing — never falls back!
    from openprogram.models.auth.store import get_store
    from openprogram.models.auth.types import Credential, CredentialData

    get_store().add_credential(
        Credential(
            provider_id="openai",
            kind="api_key",
            id="global-platform-key",
            payload=CredentialData(kind="api_key", auth_value="sk-platform-global"),
        )
    )
    pools.set_policy("workspace", "ws-pool", "openai", byok_only=True)
    reset_tenant_resolver_state()
    vault.delete_secret("workspace", "ws-pool", "key_a")
    vault.delete_secret("workspace", "ws-pool", "key_b")

    with pytest.raises(TenantByokPolicyError):
        select_tenant_deployment("openai", workspace_id="ws-pool")

    async def _attempt_fail_closed(_opts: Any):
        yield EventDone(reason="stop", message=AssistantMessage.empty(model))

    with pytest.raises(LLMError):
        asyncio.run(_drain_byok_only(model, _attempt_fail_closed))


async def _drain_byok_only(model: Model, attempt):
    with usage_scope(org_id="org-pool", workspace_id="ws-pool"):
        return [e async for e in with_credential(model, SimpleStreamOptions(), attempt)]


def test_wave18a_dual_ledger_chargeback_budget_headers_and_threshold_alerts(tmp_path: Path):
    ledger = UsageLedger(tmp_path / "usage_chargeback.db")
    try:
        ledger.append(
            UsageEvent(
                ts=1000.0,
                provider="openai",
                model_id="gpt-4o",
                org_id="org-a",
                workspace_id="ws-a",
                billing_mode="platform",
                input_tokens=100,
                output_tokens=50,
                total_tokens=150,
                base_cost_total=1.00,
                cost_total=1.00,
                cost_source="model_catalog",
            )
        )
        ledger.append(
            UsageEvent(
                ts=1001.0,
                provider="openai",
                model_id="gpt-4o",
                org_id="org-a",
                workspace_id="ws-a",
                credential_id="byok:dep-a",
                billing_mode="byok",
                input_tokens=200,
                output_tokens=100,
                total_tokens=300,
                base_cost_total=2.00,
                cost_total=2.30,
                cost_source="model_catalog",
            )
        )
        ledger.append(
            UsageEvent(
                ts=1002.0,
                provider="anthropic",
                model_id="claude-3-7",
                org_id="org-b",
                workspace_id="ws-b",
                billing_mode="platform",
                input_tokens=50,
                output_tokens=50,
                total_tokens=100,
                base_cost_total=0.50,
                cost_total=0.50,
                cost_source="model_catalog",
            )
        )

        rep = ledger.chargeback_report(group_by="workspace")
        assert rep["platform_cost_usd"] == pytest.approx(1.50)
        assert rep["byok_passthrough_usd"] == pytest.approx(2.00)
        assert rep["markup_revenue_usd"] == pytest.approx(0.30)
        assert rep["total_cost_usd"] == pytest.approx(3.80)
        by_ws = {r["key"]: r for r in rep["rows"]}
        assert by_ws["ws-a"]["platform_cost_usd"] == pytest.approx(1.00)
        assert by_ws["ws-a"]["byok_passthrough_usd"] == pytest.approx(2.00)
        assert by_ws["ws-a"]["markup_revenue_usd"] == pytest.approx(0.30)
    finally:
        ledger.close()

    # Budget remaining headers + deduped proactive threshold alerts (50%, 80%, 95%)
    alerts: list[dict[str, Any]] = []
    register_budget_alert_hook(alerts.append)
    get_tenant_quota_store().upsert_quota("ws-finops", spend_cap_usd=10.0, window_seconds=3600.0)
    breaker = get_spend_circuit_breaker()
    breaker.record_spend(5.5, tenant_id="ws-finops", billing_mode="byok", dedupe_key="e1")
    breaker.record_spend(0.2, tenant_id="ws-finops", billing_mode="platform", dedupe_key="e2")
    breaker.record_spend(3.0, tenant_id="ws-finops", billing_mode="platform", dedupe_key="e3")
    snap = breaker.snapshot(tenant_id="ws-finops")
    assert snap["byok_spend_usd"] == pytest.approx(5.5)
    assert snap["platform_spend_usd"] == pytest.approx(3.2)
    pcts = [a["threshold_pct"] for a in alerts if a["scope"] == "tenant"]
    assert pcts == [50, 80]

    forward_usage_to_spend_breaker(
        UsageEvent(
            workspace_id="ws-finops",
            cost_total=0.9,
            billing_mode="byok",
        )
    )
    assert [a["threshold_pct"] for a in alerts if a["scope"] == "tenant"] == [50, 80, 95]

    headers, err = _routes_openai.v1_evaluate_budget_action({"workspace_id": "ws-finops"}, "main")
    assert err is None
    assert float(headers["X-OpenProgram-Budget-Remaining-USD"]) == pytest.approx(0.4, abs=1e-4)

    # /api/usage/chargeback multi-tenant ACL check
    default_ledger.append(
        UsageEvent(
            ts=2000.0,
            provider="openai",
            model_id="gpt-4o",
            org_id="org-a",
            workspace_id="ws-a",
            billing_mode="byok",
            base_cost_total=1.25,
            cost_total=1.50,
            cost_source="model_catalog",
        )
    )
    default_ledger.append(
        UsageEvent(
            ts=2001.0,
            provider="openai",
            model_id="gpt-4o",
            org_id="org-b",
            workspace_id="ws-b",
            billing_mode="platform",
            base_cost_total=0.75,
            cost_total=0.75,
            cost_source="model_catalog",
        )
    )
    orgs = get_org_hierarchy_store()
    orgs.create_org("org-a", "Org A")
    orgs.create_workspace("ws-a", "org-a", "WS A")
    orgs.create_org("org-b", "Org B")
    orgs.create_workspace("ws-b", "org-b", "WS B")

    tok_ws_a = get_api_key_store().issue_key("ws-a-reader", scopes=("usage:read",), workspace_id="ws-a")[0]
    raw_app = FastAPI()
    _routes_usage.register(raw_app)

    async def _org_overlay_app(scope, receive, send):
        if scope.get("type") == "http":
            headers_dict = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or ()}
            test_org = headers_dict.get("x-test-oidc-org")
            if test_org:
                state_map = scope.setdefault("state", {})
                state_map["authority"] = {
                    "principal_id": f"oidc/{test_org}/admin",
                    "speaker_kind": "oidc",
                    "speaker_id": f"oidc:{test_org}:admin",
                    "speaker_display": "OIDC Org Admin",
                    "authority_tier": "paired",
                    "interaction": "non-interactive",
                    "scopes": ["usage:read"],
                    "org_id": test_org,
                }
        await raw_app(scope, receive, send)

    app = OwnerAuthMiddleware(_org_overlay_app, auth_state=_auth_state())

    with TestClient(app, base_url="http://127.0.0.1:18100") as client:
        denied = client.get(
            "/api/usage/chargeback?workspace_id=ws-b",
            headers={"Authorization": f"Bearer {tok_ws_a}"},
        )
        assert denied.status_code == 403

        ok_ws = client.get(
            "/api/usage/chargeback?group_by=billing_mode",
            headers={"Authorization": f"Bearer {tok_ws_a}"},
        )
        assert ok_ws.status_code == 200
        assert ok_ws.json()["byok_passthrough_usd"] == pytest.approx(1.25)
        assert ok_ws.json()["markup_revenue_usd"] == pytest.approx(0.25)
        assert ok_ws.json()["platform_cost_usd"] == pytest.approx(0.0)

        # Authenticated OIDC org-scoped actor (via owner bearer + test OIDC overlay)
        hdr_org_a = {"Authorization": f"Bearer {tok_ws_a}", "X-Test-OIDC-Org": "org-a"}
        denied_org = client.get(
            "/api/usage/chargeback?workspace_id=ws-b",
            headers=hdr_org_a,
        )
        assert denied_org.status_code == 403

        ok_org = client.get(
            "/api/usage/chargeback?group_by=org",
            headers=hdr_org_a,
        )
        assert ok_org.status_code == 200
        assert ok_org.json()["byok_passthrough_usd"] == pytest.approx(1.25)
        assert ok_org.json()["total_events"] == 1


def test_wave18a_persistent_quantized_semantic_cache_and_isolation(tmp_path: Path):
    db_path = tmp_path / "gw_cache.sqlite"

    def _embed(txt: str) -> list[float]:
        low = txt.lower()
        if "france" in low or "paris" in low:
            return [0.95, 0.30, 0.05, 0.01]
        return [0.05, 0.05, 0.95, 0.20]

    cache1 = GatewayResponseCache(enabled=True, persist_path=db_path, embed_fn=_embed, semantic_threshold=0.90)
    payload = {"id": "c1", "choices": [{"message": {"role": "assistant", "content": "Paris"}}]}
    cache1.put(
        org_id="org-1",
        workspace_id="ws-1",
        endpoint="/v1/chat/completions",
        model="main",
        prompt_text="What is the capital of France?",
        payload=payload,
        unit_cost_usd=0.02,
    )
    cache1.close()

    # Re-open a brand new instance from disk: both exact AND quantized semantic lookup hit
    cache2 = GatewayResponseCache(enabled=True, persist_path=db_path, embed_fn=_embed, semantic_threshold=0.90)
    try:
        exact = cache2.lookup(
            org_id="org-1",
            workspace_id="ws-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="What is the capital of France?",
        )
        assert exact.hit is True and exact.kind == "exact"

        cache2._entries.clear()
        sem = cache2.lookup(
            org_id="org-1",
            workspace_id="ws-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="Name the France capital Paris?",
        )
        assert sem.hit is True and sem.kind == "semantic" and sem.similarity >= 0.90

        # Cross-tenant isolation: ws-2 must miss even on identical prompt
        cross = cache2.lookup(
            org_id="org-1",
            workspace_id="ws-2",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="What is the capital of France?",
        )
        assert cross.hit is False and cross.kind == "miss"

        assert cache2.invalidate_workspace("ws-1") >= 1
        after_inv = cache2.lookup(
            org_id="org-1",
            workspace_id="ws-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="Name the France capital Paris?",
        )
        assert after_inv.hit is False
    finally:
        cache2.close()


def test_wave18a_sse_streaming_cache_replay_with_dlp_and_guardrails(monkeypatch: pytest.MonkeyPatch):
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
        on_event = kwargs.get("on_event")
        on_done = kwargs.get("on_done")
        reply = f"Hello cached world #{turn_calls[0]}"
        if callable(on_event):
            on_event(SimpleNamespace(type="message_delta", payload={"delta": "Hello cached "}))
        if callable(on_done):
            on_done(
                SimpleNamespace(
                    final_text=reply,
                    error_message=None,
                    stop_reason="stop",
                    usage={"input_tokens": 25, "output_tokens": 12},
                )
            )
        return f"exec-{turn_calls[0]}"

    monkeypatch.setattr(conv_work_mod, "run_for_conversation", _passthrough_run_for_conv)
    monkeypatch.setattr(owner_turn_mod, "start_owner_turn", _fake_start_owner_turn)
    monkeypatch.setattr(_routes_openai, "_new_conversation", lambda agent_id, authority=None: f"sess-{turn_calls[0]}")
    monkeypatch.setattr(_routes_anthropic, "_new_conversation", lambda agent_id, authority=None: f"asess-{turn_calls[0]}")

    get_gateway_response_cache().set_enabled(True)
    get_tenant_quota_store().upsert_quota("ws-stream", spend_cap_usd=25.0)
    tok = get_api_key_store().issue_key("stream-gw", scopes=("chat:read", "chat:write"), workspace_id="ws-stream")[0]

    raw_app = FastAPI()
    _routes_anthropic.register(raw_app)
    _routes_openai.register(raw_app)
    app = OwnerAuthMiddleware(raw_app, auth_state=_auth_state())
    hdr = {"Authorization": f"Bearer {tok}"}

    with TestClient(app, base_url="http://127.0.0.1:18100") as client:
        # 1) /v1/chat/completions stream MISS -> stream HIT
        r1 = client.post(
            "/v1/chat/completions",
            headers=hdr,
            json={
                "model": "main",
                "stream": True,
                "stream_options": {"include_usage": True},
                "messages": [{"role": "user", "content": "Stream cache chat"}],
                "temperature": 0.0,
            },
        )
        assert r1.status_code == 200
        assert r1.headers.get("x-openprogram-cache") == "MISS"
        assert "x-openprogram-budget-remaining-usd" in {k.lower() for k in r1.headers}
        assert "Hello cached world #1" in r1.text
        assert turn_calls[0] == 1

        r2 = client.post(
            "/v1/chat/completions",
            headers=hdr,
            json={
                "model": "main",
                "stream": True,
                "stream_options": {"include_usage": True},
                "messages": [{"role": "user", "content": "Stream cache chat"}],
                "temperature": 0.0,
            },
        )
        assert r2.status_code == 200
        assert r2.headers.get("x-openprogram-cache") == "HIT"
        assert r2.headers.get("x-openprogram-cache-replay") == "stream"
        assert turn_calls[0] == 1
        assert "Hello cached world #1" in r2.text
        assert "[DONE]" in r2.text

        # 2) /v1/responses stream MISS -> stream HIT
        rr1 = client.post(
            "/v1/responses",
            headers=hdr,
            json={"model": "main", "stream": True, "input": "Stream cache resp", "temperature": 0.0},
        )
        assert rr1.status_code == 200
        assert rr1.headers.get("x-openprogram-cache") == "MISS"
        assert turn_calls[0] == 2

        rr2 = client.post(
            "/v1/responses",
            headers=hdr,
            json={"model": "main", "stream": True, "input": "Stream cache resp", "temperature": 0.0},
        )
        assert rr2.status_code == 200
        assert rr2.headers.get("x-openprogram-cache") == "HIT"
        assert rr2.headers.get("x-openprogram-cache-replay") == "stream"
        assert turn_calls[0] == 2
        assert "response.completed" in rr2.text
        assert "Hello cached world #2" in rr2.text

        # 3) /v1/messages stream MISS -> stream HIT
        am1 = client.post(
            "/v1/messages",
            headers=hdr,
            json={
                "model": "main",
                "stream": True,
                "messages": [{"role": "user", "content": "Stream cache msg"}],
                "temperature": 0.0,
            },
        )
        assert am1.status_code == 200
        assert am1.headers.get("x-openprogram-cache") == "MISS"
        assert turn_calls[0] == 3

        am2 = client.post(
            "/v1/messages",
            headers=hdr,
            json={
                "model": "main",
                "stream": True,
                "messages": [{"role": "user", "content": "Stream cache msg"}],
                "temperature": 0.0,
            },
        )
        assert am2.status_code == 200
        assert am2.headers.get("x-openprogram-cache") == "HIT"
        assert am2.headers.get("x-openprogram-cache-replay") == "stream"
        assert turn_calls[0] == 3
        assert "message_stop" in am2.text
        assert "Hello cached world #3" in am2.text

        # 4) Egress DLP redact active during streaming cache replay sanitizes output without re-running turn
        dlp_eng = get_dlp_engine()
        dlp_eng.set_policy(
            DLPPolicy(enabled=True, mode="redact", custom_patterns=(("phrase", r"secret-noop"),)),
            workspace_id="ws-stream",
        )
        orig_inspect = dlp_eng.inspect_text
        force_redact_word = [False]

        def _toggle_eval(text: str, **kwargs: Any):
            if force_redact_word[0] and kwargs.get("direction") == "response_egress" and "cached" in text:
                from openprogram.state.safeguards.dlp import DLPDecision

                return DLPDecision(
                    action="redact",
                    matched=True,
                    findings=("phrase",),
                    sanitized_text=text.replace("cached", "[DLP REDACTED]"),
                    blocked=False,
                    reason="DLP redacted: phrase",
                )
            return orig_inspect(text, **kwargs)

        monkeypatch.setattr(dlp_eng, "inspect_text", _toggle_eval)
        # First stream MISS populates cache; then enabling dynamic redaction sanitizes HIT replay!
        miss_dlp = client.post(
            "/v1/chat/completions",
            headers=hdr,
            json={
                "model": "main",
                "stream": True,
                "messages": [{"role": "user", "content": "Stream cache dlp"}],
                "temperature": 0.0,
            },
        )
        assert miss_dlp.status_code == 200
        assert miss_dlp.headers.get("x-openprogram-cache") == "MISS"
        assert turn_calls[0] == 4

        force_redact_word[0] = True
        redacted_hit = client.post(
            "/v1/chat/completions",
            headers=hdr,
            json={
                "model": "main",
                "stream": True,
                "messages": [{"role": "user", "content": "Stream cache dlp"}],
                "temperature": 0.0,
            },
        )
        assert redacted_hit.status_code == 200
        assert redacted_hit.headers.get("x-openprogram-cache") == "HIT"
        assert redacted_hit.headers.get("x-openprogram-cache-replay") == "stream"
        assert "[DLP REDACTED]" in redacted_hit.text
        assert turn_calls[0] == 4

        # 5) Live guardrail registered AFTER caching (same policy_epoch signature, toggled enforcement) blocks HIT replay!
        should_block = [False]

        class _ToggleBlockPipeline:
            async def aevaluate(self, text: str, **_kwargs: Any):
                return SimpleNamespace(blocked=should_block[0], sanitized_text=text)

        get_live_guardrail_registry().set_pipeline("ws-stream", _ToggleBlockPipeline(), mode="enforce", rules={})
        safe_miss = client.post(
            "/v1/chat/completions",
            headers=hdr,
            json={
                "model": "main",
                "stream": True,
                "messages": [{"role": "user", "content": "Stream cache guardrail"}],
                "temperature": 0.0,
            },
        )
        assert safe_miss.status_code == 200
        assert safe_miss.headers.get("x-openprogram-cache") == "MISS"
        assert turn_calls[0] == 5

        should_block[0] = True
        blocked_hit = client.post(
            "/v1/chat/completions",
            headers=hdr,
            json={
                "model": "main",
                "stream": True,
                "messages": [{"role": "user", "content": "Stream cache guardrail"}],
                "temperature": 0.0,
            },
        )
        assert blocked_hit.status_code == 422
        assert blocked_hit.json()["error"]["code"] == "guardrail_blocked"
        assert turn_calls[0] == 5


def test_wave18a_provider_pools_rest_api_ssrf_rbac_and_sdk_parity():
    orgs = get_org_hierarchy_store()
    orgs.create_org("org-sdk", "Org SDK")
    orgs.create_workspace("ws-a", "org-sdk", "WS A")
    orgs.create_workspace("ws-b", "org-sdk", "WS B")

    tok_ws_a = get_api_key_store().issue_key(
        "ws-a-admin",
        scopes=("secrets:read", "secrets:write", "usage:read"),
        workspace_id="ws-a",
    )[0]
    tok_owner = get_api_key_store().issue_key(
        "ws-b-admin",
        scopes=("secrets:read", "secrets:write", "usage:read"),
        workspace_id="ws-b",
    )[0]

    raw_app = FastAPI()
    _routes_pools.register(raw_app)
    _routes_usage.register(raw_app)
    app = OwnerAuthMiddleware(raw_app, auth_state=_auth_state())

    with TestClient(app, base_url="http://127.0.0.1:18100") as client:
        # SSRF metadata URL blocked (403)
        ssrf_resp = client.post(
            "/api/identity/provider-pools",
            headers={"Authorization": f"Bearer {tok_ws_a}"},
            json={
                "scope_type": "workspace",
                "scope_id": "ws-a",
                "provider": "openai",
                "api_key": "sk-secret-val",
                "base_url": "http://169.254.169.254/latest/meta-data/",
            },
        )
        assert ssrf_resp.status_code == 403

        # Cross-tenant create blocked (403)
        cross_resp = client.post(
            "/api/identity/provider-pools",
            headers={"Authorization": f"Bearer {tok_ws_a}"},
            json={
                "scope_type": "workspace",
                "scope_id": "ws-b",
                "provider": "openai",
                "api_key": "sk-secret-val",
            },
        )
        assert cross_resp.status_code == 403

    class _ASGINativeConn:
        def __init__(self, token: str) -> None:
            self._token = token

        async def close(self) -> None:
            return None

        async def http(self, method: str, path: str, body: dict | None = None) -> Any:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18100",
            ) as cli:
                resp = await cli.request(
                    method,
                    path,
                    json=body,
                    headers={"Authorization": f"Bearer {self._token}"},
                )
                if resp.status_code >= 400:
                    from openprogram.interfaces.sdk.errors import RequestError

                    payload = resp.json() if "json" in (resp.headers.get("content-type") or "") else {"error": resp.text}
                    raise RequestError(str(payload.get("error") or resp.text), status=resp.status_code, payload=payload)
                ctype = (resp.headers.get("content-type") or "").lower()
                return resp.json() if "json" in ctype else resp.text

    # Test AsyncOpenProgram and OpenProgram sync client parity over ASGI transport
    async def _run_async_sdk():
        sdk = AsyncOpenProgram(url="http://127.0.0.1:18100", token=tok_ws_a, start=False)
        sdk._connection = _ASGINativeConn(tok_ws_a)  # type: ignore[assignment]

        created = await sdk.provider_pools.add_deployment(
            scope_type="workspace",
            scope_id="ws-a",
            provider="openai",
            api_key="sk-byok-super-secret",
            deployment_id="dep-sdk-1",
            label="SDK BYOK Pool",
            base_url="https://api.openai.com/v1",
            weight=250,
            rpm_limit=120,
            billing_mode="byok",
            markup_bps=0,
        )
        assert created["ok"] is True
        assert "sk-byok-super-secret" not in json.dumps(created)
        assert created["deployment"]["weight"] == 250

        listed = await sdk.provider_pools.list()
        assert listed["ok"] is True
        assert len(listed["deployments"]) == 1
        assert "sk-byok-super-secret" not in json.dumps(listed)

        probed = await sdk.provider_pools.test_deployment("dep-sdk-1")
        assert probed["ok"] is True
        assert probed["secret_readable"] is True
        assert probed["url_valid"] is True

        updated = await sdk.provider_pools.update_deployment("dep-sdk-1", weight=400, rpm_limit=300)
        assert updated["deployment"]["weight"] == 400

        pol = await sdk.provider_pools.set_policy("workspace", "ws-a", "openai", byok_only=True)
        assert pol["policy"]["byok_only"] is True

        cb = await sdk.usage.get_chargeback(group_by="workspace")
        assert cb["ok"] is True

        deleted = await sdk.provider_pools.delete_deployment("dep-sdk-1", delete_secret=True)
        assert deleted["ok"] is True

    asyncio.run(_run_async_sdk())

    # Sync wrapper parity verification via owner token
    def _build_sync() -> OpenProgram:
        cli = OpenProgram(url="http://127.0.0.1:18100", token=tok_owner, start=False)
        cli._client._connection = _ASGINativeConn(tok_owner)  # type: ignore[assignment]
        return cli

    with _build_sync() as sync_sdk:
        c_res = sync_sdk.create_provider_pool_deployment(
            scope_type="workspace",
            scope_id="ws-b",
            provider="anthropic",
            api_key="sk-ant-sync-key",
            deployment_id="dep-sync-1",
        )
        assert c_res["ok"] is True
        assert sync_sdk.test_provider_pool_deployment("dep-sync-1")["ok"] is True
        assert sync_sdk.delete_provider_pool_deployment("dep-sync-1", delete_secret=True)["ok"] is True
