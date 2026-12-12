"""Wave 18C adversarial security, multi-tenant isolation, HA concurrency & durability tests."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import (
    get_api_key_store,
    request_usage_scope,
    reset_api_key_store,
)
from openprogram.interfaces.server.routes import openai_compatible as _routes_openai
from openprogram.interfaces.server.routes.execution import workflows as _routes_workflows
from openprogram.interfaces.server.routes.identity import provider_pools as _routes_pools
from openprogram.models.auth.store import set_store_for_testing
from openprogram.models.auth.tenant_resolver import (
    TenantByokPolicyError,
    reset_tenant_resolver_state,
    select_tenant_deployment,
)
from openprogram.models.providers.failures.errors import LLMError
from openprogram.models.providers.streaming.budget import (
    SpendCircuitBreaker,
    clear_budget_alert_hooks,
    register_budget_alert_hook,
    reset_spend_circuit_breaker,
)
from openprogram.models.providers.streaming.response_cache import (
    GatewayResponseCache,
    reset_gateway_response_cache,
    stream_replay_chunks,
)
from openprogram.models.providers.streaming.stream import _credentialed
from openprogram.models.providers.streams.stream_idle import idle_bounded
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    Model,
    SimpleStreamOptions,
    TextContent,
    Usage,
    UsageCost,
)
from openprogram.models.usage.context import call_context, usage_scope
from openprogram.models.usage.event import UsageEvent
from openprogram.models.usage.ledger import UsageLedger, default_ledger
from openprogram.models.usage.recorder import build_message_event
from openprogram.runtime.evals.live_hook import reset_live_guardrail_registry
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.recovery.effects import EffectStore
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    WorkflowEngine,
    WorkflowRegistry,
    get_workflow_engine,
    reset_workflow_engine,
)
from openprogram.runtime.execution.workflows import (
    MAX_CHILD_WORKFLOW_DEPTH,
    DurableWorkflowRuntime,
    StepDefinition,
)
from openprogram.state.safeguards.dlp import DLPPolicy, get_dlp_engine, reset_dlp_engine
from openprogram.state.org_hierarchy import get_org_hierarchy_store, reset_org_hierarchy_store
from openprogram.state.provider_pools import (
    get_tenant_provider_pool_store,
    reset_tenant_provider_pool_store,
)
from openprogram.state.secrets.vault import get_secret_vault, reset_secret_vault
from openprogram.state.step_cache import (
    WorkflowStepCacheStore,
    canonical_input_hash,
    reset_workflow_step_cache_store,
)
from openprogram.state.tenant_quotas import reset_tenant_quota_store

_OWNER_RAW = bytes(range(32))
_OWNER_TOKEN = _OWNER_RAW.hex()


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        _OWNER_RAW,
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
def _clean_wave18c_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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
    reset_workflow_step_cache_store()
    reset_workflow_engine()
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
    reset_workflow_step_cache_store()
    reset_workflow_engine()
    set_store_for_testing(None)


def test_wave18c_p0_1_idle_bounded_markup_platform_vs_byok_and_model_alias():
    vault = get_secret_vault()
    vault.set_secret("workspace", "ws-p1", "byok_k", "sk-p1-secret")
    pools = get_tenant_provider_pool_store()
    pools.upsert_deployment(
        scope_type="workspace",
        scope_id="ws-p1",
        provider="openai",
        deployment_id="dep-plat",
        secret_name="byok_k",
        billing_mode="platform",
        markup_bps=2000,
        model_alias="gpt-4o-dedicated-v2",
    )

    model = Model(
        id="gpt-4o",
        name="GPT-4o",
        api="openai-completions",
        provider="openai",
        base_url="https://api.openai.com/v1",
        cost={"input": 2.0, "output": 8.0, "cache_read": 0.0, "cache_write": 0.0, "source": "configured"},
    )
    seen_models: list[str] = []

    async def _raw_stream(eff_model: Model, _ctx: Any, _opts: SimpleStreamOptions):
        seen_models.append(eff_model.id)
        msg = AssistantMessage(
            role="assistant",
            content=[TextContent(type="text", text="hello")],
            api="openai-completions",
            provider="openai",
            model=eff_model.id,
            timestamp=1,
            usage=Usage(
                input=1_000_000,
                output=0,
                total_tokens=1_000_000,
                cost=UsageCost(input=2.0, total=2.0),
            ),
        )
        yield EventDone(reason="stop", message=msg)

    wrapped = _credentialed(_raw_stream)

    async def _run_over_idle_bounded() -> UsageEvent:
        recorded: UsageEvent | None = None
        with usage_scope(org_id="org-1", workspace_id="ws-p1"):
            events = wrapped(model, [], SimpleStreamOptions())
            async for ev in idle_bounded(events, 5.0, label="test"):
                if getattr(ev, "type", None) == "done":
                    recorded = build_message_event(model, ev.message, session_id="s-p01")
        assert recorded is not None
        return recorded

    evt = asyncio.run(_run_over_idle_bounded())
    assert seen_models == ["gpt-4o-dedicated-v2"]
    assert evt.billing_mode == "platform"
    assert evt.credential_id == "pool:platform:dep-plat"
    assert evt.base_cost_total == pytest.approx(2.0)
    assert evt.cost_total == pytest.approx(2.4)

    # Pre-populated caller opts.api_key cannot bypass byok_only policy
    pools.set_policy("workspace", "ws-p1", "openai", byok_only=True)
    with usage_scope(org_id="org-1", workspace_id="ws-p1"):
        with pytest.raises(LLMError, match="BYOK-only"):
            wrapped(model, [], SimpleStreamOptions(api_key="sk-platform-bypass"))


def test_wave18c_p0_2_p0_5_p1_8_provider_pools_ssrf_secret_exfil_markup_and_auth_order():
    orgs = get_org_hierarchy_store()
    orgs.create_org("org-sec", "Org Sec")
    orgs.create_workspace("ws-sec", "org-sec", "WS Sec")

    tok_ws = get_api_key_store().issue_key(
        "ws-sec-admin",
        scopes=("secrets:read", "secrets:write"),
        workspace_id="ws-sec",
    )[0]
    tok_org = get_api_key_store().issue_key(
        "org-sec-admin",
        scopes=("secrets:read", "secrets:write"),
        org_id="org-sec",
    )[0]

    vault = get_secret_vault()
    vault.set_secret("workspace", "ws-sec", "STRIPE_SECRET_KEY", "sk_live_do_not_exfil")

    raw_app = FastAPI()
    _routes_pools.register(raw_app)
    auth_st = _auth_state()
    app = OwnerAuthMiddleware(raw_app, auth_state=auth_st)

    with TestClient(app, base_url="http://127.0.0.1:18100") as client:
        hdr_ws = {"Authorization": f"Bearer {tok_ws}"}
        hdr_owner = {"Authorization": f"Bearer {auth_st.token}"}

        # P1-8: unauthenticated PATCH / DELETE / test returns 401 BEFORE 404 existence oracle
        assert client.patch("/api/identity/provider-pools/nonexistent", json={"weight": 10}).status_code == 401
        assert client.delete("/api/identity/provider-pools/nonexistent").status_code == 401
        assert client.post("/api/identity/provider-pools/nonexistent/test").status_code == 401

        # P0-2: plaintext http:// base_url rejected for BYOK pools
        r_http = client.post(
            "/api/identity/provider-pools",
            headers=hdr_ws,
            json={
                "scope_type": "workspace",
                "scope_id": "ws-sec",
                "provider": "openai",
                "api_key": "sk-byok",
                "base_url": "http://api.openai.com/v1",
            },
        )
        assert r_http.status_code == 403

        # P0-2: binding non-byok_ secret name rejected for scoped tenant
        r_exfil = client.post(
            "/api/identity/provider-pools",
            headers=hdr_ws,
            json={
                "scope_type": "workspace",
                "scope_id": "ws-sec",
                "provider": "openai",
                "secret_name": "STRIPE_SECRET_KEY",
            },
        )
        assert r_exfil.status_code == 403

        # P0-5: scoped actor cannot set billing_mode="platform" or markup_bps != 0
        r_plat = client.post(
            "/api/identity/provider-pools",
            headers=hdr_ws,
            json={
                "scope_type": "workspace",
                "scope_id": "ws-sec",
                "provider": "openai",
                "api_key": "sk-byok",
                "billing_mode": "platform",
            },
        )
        assert r_plat.status_code == 403
        r_mk = client.post(
            "/api/identity/provider-pools",
            headers=hdr_ws,
            json={
                "scope_type": "workspace",
                "scope_id": "ws-sec",
                "provider": "openai",
                "api_key": "sk-byok",
                "markup_bps": 500,
            },
        )
        assert r_mk.status_code == 403

        # P1-8: invalid provider cleans up freshly created vault secret cleanly
        before_names = {m.name for m in vault.list_secrets(scope_type="workspace", scope_id="ws-sec")}
        r_bad = client.post(
            "/api/identity/provider-pools",
            headers=hdr_ws,
            json={
                "scope_type": "workspace",
                "scope_id": "ws-sec",
                "provider": "bad provider!",
                "api_key": "sk-orphan-check",
            },
        )
        assert r_bad.status_code == 400
        after_names = {m.name for m in vault.list_secrets(scope_type="workspace", scope_id="ws-sec")}
        assert after_names == before_names

        # Unrestricted owner can create platform pool with markup_bps=500; scoped tenant can create BYOK without base_url
        r_ok = client.post(
            "/api/identity/provider-pools",
            headers=hdr_ws,
            json={
                "scope_type": "workspace",
                "scope_id": "ws-sec",
                "provider": "openai",
                "deployment_id": "dep-sec-ws",
                "api_key": "sk-ws-valid",
            },
        )
        assert r_ok.status_code == 201
        r_owner = client.post(
            "/api/identity/provider-pools",
            headers=hdr_owner,
            json={
                "scope_type": "workspace",
                "scope_id": "ws-sec",
                "provider": "anthropic",
                "deployment_id": "dep-sec-plat",
                "api_key": "sk-plat-managed",
                "billing_mode": "platform",
                "markup_bps": 500,
            },
        )
        assert r_owner.status_code == 201

        # P0-2: PATCH changing base_url without re-supplying api_key is rejected (even if URL valid HTTPS)
        r_patch_url = client.patch(
            "/api/identity/provider-pools/dep-sec-ws",
            headers=hdr_ws,
            json={"base_url": "https://api.openai.com/v1"},
        )
        assert r_patch_url.status_code in {400, 403}  # 400 when DNS resolves, 403 only if offline DNS blocks

        # P2-6: case-insensitive scope_type=ORG works for org-scoped OIDC actor (no workspace_id)
        oidc_app = FastAPI()

        @oidc_app.middleware("http")
        async def _inject_oidc_org(request, call_next):
            request.scope.setdefault("state", {})["authority"] = {
                "speaker_kind": "oidc",
                "speaker_id": "oidc-org-sec",
                "speaker_display": "OIDC Org Sec",
                "principal_id": "oidc/org-sec/admin",
                "authority_tier": "paired",
                "interaction": "api",
                "org_id": "org-sec",
                "workspace_id": None,
                "scopes": ["secrets:read", "secrets:write"],
            }
            return await call_next(request)

        _routes_pools.register(oidc_app)
        with TestClient(oidc_app, base_url="http://127.0.0.1:18100") as oidc_client:
            r_list_org = oidc_client.get("/api/identity/provider-pools?scope_type=ORG&scope_id=org-sec")
            assert r_list_org.status_code == 200
            ids = {d["deployment_id"] for d in r_list_org.json()["deployments"]}
            assert {"dep-sec-ws", "dep-sec-plat"} <= ids

    # P0-5: request_usage_scope binds org_id for org-scoped credentials
    auth_org = get_api_key_store().authenticate(tok_org)
    assert auth_org is not None
    scope_dict = {"state": {"authority": auth_org}}
    with request_usage_scope(scope_dict):
        ctx = call_context()
        assert ctx is not None and ctx.org_id == "org-sec"

    # P0-5: org_hierarchy lookup failure fails closed cleanly
    def _boom(_ws: str):
        raise RuntimeError("db unavailable")

    get_org_hierarchy_store().get_workspace = _boom  # type: ignore[method-assign]
    with pytest.raises(TenantByokPolicyError):
        select_tenant_deployment("openai", workspace_id="ws-sec")


def test_wave18c_p0_3_p1_6_p2_5_response_cache_dlp_responses_thinking_conv_and_kv_epoch(tmp_path: Path):
    get_dlp_engine().set_policy(
        DLPPolicy(enabled=True, mode="redact", custom_patterns=(("tok", r"TOPSECRET-\d+"),)),
        workspace_id="ws-rc",
    )

    async def _check_dlp():
        resp_payload = {
            "id": "resp_old",
            "conversation_id": "conv-private-123",
            "openprogram_conversation_id": "conv-private-123",
            "output_text": "Leak TOPSECRET-999 here",
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "Leak TOPSECRET-999 here"}],
                }
            ],
        }
        clean_r, err_r = await _routes_openai.v1_sanitize_cached_payload_async(
            "/v1/responses",
            resp_payload,
            authority={"workspace_id": "ws-rc"},
        )
        assert err_r is None
        assert "conversation_id" not in clean_r
        assert "openprogram_conversation_id" not in clean_r
        assert "TOPSECRET-999" not in clean_r["output_text"]
        assert "[DLP REDACTED]" in clean_r["output_text"]
        sse_frames = b"".join(stream_replay_chunks("/v1/responses", clean_r)).decode("utf-8")
        assert "TOPSECRET-999" not in sse_frames
        assert "[DLP REDACTED]" in sse_frames

        msg_payload = {
            "id": "msg_old",
            "conversation_id": "conv-secret-anth",
            "content": [
                {"type": "thinking", "thinking": "Internal key TOPSECRET-42"},
                {"type": "text", "text": "Answer"},
            ],
        }
        clean_m, err_m = await _routes_openai.v1_sanitize_cached_payload_async(
            "/v1/messages",
            msg_payload,
            authority={"workspace_id": "ws-rc"},
        )
        assert err_m is None
        assert "conversation_id" not in clean_m
        assert "TOPSECRET-42" not in clean_m["content"][0]["thinking"]

    asyncio.run(_check_dlp())

    # P2-5: cache key differentiation & DLP custom pattern signature
    ep1 = _routes_openai._v1_policy_epoch("ws-rc", None)
    get_dlp_engine().set_policy(
        DLPPolicy(enabled=True, mode="redact", custom_patterns=(("tok", r"DIFFERENT-\d+"),)),
        workspace_id="ws-rc",
    )
    ep2 = _routes_openai._v1_policy_epoch("ws-rc", None)
    assert ep1 != ep2

    _, _, ex_a = _routes_openai.v1_extract_cache_context({"model": "m", "top_k": 5, "thinking": {"type": "enabled"}})
    _, _, ex_b = _routes_openai.v1_extract_cache_context({"model": "m", "top_k": 20, "thinking": {"type": "disabled"}})
    assert ex_a["top_k"] == 5 and ex_b["top_k"] == 20
    assert ex_a["thinking"] != ex_b["thinking"]

    # P1-6: Shared KV epoch invalidation across workers + P2-5 persistent row bound
    class _MemKV:
        def __init__(self) -> None:
            self.data: dict[tuple[str, str], bytes] = {}

        def get(self, ns: str, key: str) -> bytes | None:
            return self.data.get((ns, key))

        def set(self, ns: str, key: str, value: bytes, *, ttl_s: float | None = None) -> None:
            _ = ttl_s
            self.data[(ns, key)] = value

    kv = _MemKV()
    c1 = GatewayResponseCache(enabled=True, adapter=kv, persist_path=tmp_path / "rc1.sqlite", max_persistent_entries=2)
    c2 = GatewayResponseCache(enabled=True, adapter=kv, persist_path=tmp_path / "rc2.sqlite", max_persistent_entries=2)
    c1.put(workspace_id="ws-ha", endpoint="/v1/chat/completions", model="m", prompt_text="p1", payload={"id": "1"}, temperature=0.0)
    c1.put(workspace_id="ws-ha", endpoint="/v1/chat/completions", model="m", prompt_text="p2", payload={"id": "2"}, temperature=0.0)
    c1.put(workspace_id="ws-ha", endpoint="/v1/chat/completions", model="m", prompt_text="p3", payload={"id": "3"}, temperature=0.0)
    assert sqlite3.connect(str(tmp_path / "rc1.sqlite")).execute("SELECT COUNT(*) FROM response_cache_entries").fetchone()[0] == 2
    assert c2.lookup(workspace_id="ws-ha", endpoint="/v1/chat/completions", model="m", prompt_text="p3", temperature=0.0).hit is True
    c1.invalidate_workspace("ws-ha")
    assert c2.lookup(workspace_id="ws-ha", endpoint="/v1/chat/completions", model="m", prompt_text="p3", temperature=0.0).hit is False


def test_wave18c_p0_4_p1_8_p2_4_p2_6_budget_global_alert_isolation_and_chargeback_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    alerts: list[dict[str, Any]] = []
    register_budget_alert_hook(alerts.append)

    monkeypatch.setenv("OPENPROGRAM_SPEND_CAP_USD", "10.0")
    sb = SpendCircuitBreaker(global_cap_usd=10.0, clock=lambda: 1000.0)
    sb.record_spend(5.5, tenant_id="ws-alpha", session_id="s-1")
    sb.record_spend(1.0, tenant_id="ws-beta", session_id="s-2")

    global_alerts = [a for a in alerts if a.get("scope") == "global"]
    assert len(global_alerts) == 1
    assert global_alerts[0]["tenant_id"] is None
    assert global_alerts[0]["threshold_pct"] == 50

    # P1-8: policy store failure must NOT drop spend accounting
    orgs = get_org_hierarchy_store()
    orgs.create_org("org-cb", "Org CB")
    orgs.create_workspace("ws-cb-1", "org-cb", "WS 1")
    orgs.create_workspace("ws-cb-2", "org-cb", "WS 2")

    def _pol_boom(**_kw: Any):
        raise RuntimeError("policy unavailable")

    orgs.resolve_policy = _pol_boom  # type: ignore[method-assign]
    sb.record_spend(2.0, tenant_id="ws-cb-1", session_id="s-3")
    assert sb.snapshot(tenant_id="ws-cb-1")["tenant_spend_usd"] == pytest.approx(2.0)

    # P2-4: chargeback_report org expansion & workspace vs tenant_id scoping & limit/truncated
    ledger = UsageLedger(tmp_path / "usage.db")
    try:
        ledger.append(
            UsageEvent(
                ts=100.0,
                provider="openai",
                model_id="m1",
                workspace_id="ws-cb-1",
                org_id=None,  # org_id was absent on older event
                billing_mode="platform",
                base_cost_total=1.25,
                cost_total=1.25,
                input_tokens=10,
                output_tokens=5,
                total_tokens=15,
            )
        )
        ledger.append(
            UsageEvent(
                ts=101.0,
                provider="openai",
                model_id="m1",
                workspace_id="ws-other",
                tenant_id="ws-cb-1",  # must NOT match ws-cb-1 query when workspace_id is ws-other
                org_id="org-other",
                billing_mode="byok",
                base_cost_total=9.0,
                cost_total=9.0,
            )
        )
        ledger.append(
            UsageEvent(
                ts=102.0,
                provider="openai",
                model_id="m2",
                workspace_id="ws-cb-2",
                org_id="org-cb",
                billing_mode="byok",
                base_cost_total=2.0,
                cost_total=2.5,
            )
        )
        rep_org = ledger.chargeback_report(group_by="workspace", org_id="org-cb")
        assert rep_org["platform_cost_usd"] == pytest.approx(1.25)
        assert rep_org["byok_passthrough_usd"] == pytest.approx(2.0)
        assert rep_org["markup_revenue_usd"] == pytest.approx(0.5)

        rep_ws1 = ledger.chargeback_report(group_by="model", workspace_id="ws-cb-1")
        assert rep_ws1["total_cost_usd"] == pytest.approx(1.25)

        rep_lim = ledger.chargeback_report(group_by="workspace", limit=1)
        assert rep_lim["truncated"] is True and len(rep_lim["rows"]) == 1
    finally:
        ledger.close()


def test_wave18c_p0_6_p2_2_workflow_routes_org_workspace_acl_body_cap_and_query_safety():
    orgs = get_org_hierarchy_store()
    orgs.create_org("org-wf", "Org WF")
    orgs.create_org("org-other", "Org Other")
    orgs.create_workspace("ws-wf-child", "org-wf", "WS WF Child")
    orgs.create_workspace("ws-wf-foreign", "org-other", "WS Foreign")

    engine = get_workflow_engine()
    engine.registry.register(
        WorkflowDefinition(
            name="acl_wf",
            mode="sequence",
            steps_factory=lambda inp: [StepDefinition(name="echo", fn=lambda _x: {"v": inp.get("v", 1)})],
            query_handlers={
                "boom": lambda _r, _a: (_ for _ in ()).throw(ValueError("bad query args")),
                "nan_val": lambda _r, _a: {"score": float("nan")},
            },
        )
    )

    raw_app = FastAPI()

    @raw_app.middleware("http")
    async def _inject_org_actor(request, call_next):
        request.scope.setdefault("state", {})["authority"] = {
            "speaker_kind": "oidc",
            "speaker_id": "oidc-org-wf",
            "speaker_display": "OIDC Org WF",
            "principal_id": "oidc/org-wf/runner",
            "authority_tier": "paired",
            "interaction": "api",
            "org_id": "org-wf",
            "workspace_id": None,
            "scopes": ["workflows:read", "workflows:run"],
        }
        return await call_next(request)

    _routes_workflows.register(raw_app)

    with TestClient(raw_app, base_url="http://127.0.0.1:18100") as client:
        hdr = {}

        # Org-scoped actor WITHOUT workspace_id must be 403 (never silently enters "default"!)
        assert client.post("/api/workflows/acl_wf/run", headers=hdr, json={"input_data": {}}).status_code == 403
        # Org-scoped key targeting foreign workspace must be 403
        assert client.post(
            "/api/workflows/acl_wf/run",
            headers=hdr,
            json={"workspace_id": "ws-wf-foreign", "input_data": {}},
        ).status_code == 403
        # Org-scoped key targeting child workspace succeeds cleanly
        ok_res = client.post(
            "/api/workflows/acl_wf/run",
            headers=hdr,
            json={"workspace_id": "ws-wf-child", "input_data": {"v": 9}},
        )
        assert ok_res.status_code == 201
        eid = ok_res.json()["run"]["execution_id"]
        assert ok_res.json()["run"]["workspace_id"] == "ws-wf-child"

        # Query errors and NaN values return structured 400 instead of crashing ASGI server
        assert client.post(f"/api/workflows/runs/{eid}/query", headers=hdr, json={"query_name": "boom"}).status_code == 400
        assert client.post(f"/api/workflows/runs/{eid}/query", headers=hdr, json={"query_name": "nan_val"}).status_code == 400

        # Oversized /run payload returns 413
        huge = {"input_data": {"pad": "x" * (300 * 1024)}}
        assert client.post("/api/workflows/acl_wf/run", headers=hdr, json=huge).status_code == 413


def test_wave18c_p1_1_p1_5_ha_cancel_non_clobber_dag_cleanup_and_async_when(tmp_path: Path):
    exec_store = ExecutionStore(tmp_path / "exec_ha.db")
    reg = WorkflowRegistry()
    engine = WorkflowEngine(registry=reg, execution_store=exec_store)
    _, state_store = engine._stores()

    # P1-1: DB cancelled state cannot be clobbered by stale upsert_run
    reg.register(WorkflowDefinition(name="slow_wf", steps_factory=lambda _i: [StepDefinition(name="s1", fn=lambda _x: 1)]))
    rec = asyncio.run(engine.start("slow_wf", {}, execution_id="ha-canc-1"))
    assert rec.status == "completed"
    # Direct state store check on active run
    from openprogram.runtime.execution.workflow_engine import WorkflowRunRecord

    active_rec = WorkflowRunRecord(
        execution_id="ha-canc-active",
        attempt_id="att-a",
        workflow_name="slow_wf",
        session_id="s1",
        status="running",
        input_data={},
        outputs={},
        suspended_signal=None,
        retry_count=0,
        max_retries=1,
        last_error=None,
        created_at=10.0,
        updated_at=10.0,
    )
    assert state_store.create_run_if_absent(active_rec) is True
    assert state_store.create_run_if_absent(active_rec) is False
    changed, canc_rec = state_store.mark_cancelled_if_active("ha-canc-active", reason="worker_b_cancel", updated_at=11.0)
    assert changed is True and canc_rec is not None and canc_rec.status == "cancelled"
    # Second cancel is idempotent (changed=False) and preserves original reason
    changed2, canc_rec2 = state_store.mark_cancelled_if_active("ha-canc-active", reason="duplicate", updated_at=12.0)
    assert changed2 is False and canc_rec2 is not None and canc_rec2.last_error == "worker_b_cancel"
    # Worker A calling upsert_run with status="completed" must NOT overwrite "cancelled"
    from dataclasses import replace

    state_store.upsert_run(replace(active_rec, status="completed", updated_at=13.0))
    final_row = state_store.get_run("ha-canc-active")
    assert final_row is not None and final_row.status == "cancelled"

    # P1-5: async when predicate + when exception cleans up sibling tasks & runs Saga compensation
    comp_log: list[str] = []
    sibling_cancelled = [False]
    sib_started = asyncio.Event()

    async def _fast_then_wait_sib(_ctx: Any):
        await sib_started.wait()
        return "committed_fast"

    async def _slow_sibling(_ctx: Any):
        sib_started.set()
        try:
            await asyncio.Event().wait()
            return "never"
        except asyncio.CancelledError:
            sibling_cancelled[0] = True
            raise

    async def _async_true(_outs: dict[str, Any]) -> bool:
        await asyncio.sleep(0)
        return True

    def _boom_when(_outs: dict[str, Any]) -> bool:
        raise RuntimeError("when exploded")

    async def _run_dag_checks():
        reg.register(
            WorkflowDefinition(
                name="dag_async_when_ok",
                mode="dag",
                steps_factory=lambda _i: [
                    StepDefinition(name="s1", fn=lambda _x: 7),
                    StepDefinition(name="s2", depends_on=("s1",), when=_async_true, fn=lambda c: c["deps"]["s1"] + 1),
                ],
            )
        )
        ok_r = await engine.start("dag_async_when_ok", {}, execution_id="dag-aw-1")
        assert ok_r.status == "completed" and ok_r.outputs["s2"] == 8

        reg.register(
            WorkflowDefinition(
                name="dag_when_boom",
                mode="dag",
                max_retries=0,
                steps_factory=lambda _i: [
                    StepDefinition(
                        name="fast",
                        fn=_fast_then_wait_sib,
                        compensate=lambda _i, o: comp_log.append(f"comp:{o}"),
                    ),
                    StepDefinition(name="sib", fn=_slow_sibling),
                    StepDefinition(name="cond", depends_on=("fast",), when=_boom_when, fn=lambda _c: "x"),
                ],
            )
        )
        bad_r = await engine.start("dag_when_boom", {}, execution_id="dag-wb-1")
        assert bad_r.status in {"dead_lettered", "compensated"}
        assert comp_log == ["comp:committed_fast"]
        assert sibling_cancelled[0] is True

    asyncio.run(_run_dag_checks())
    engine.close()


def test_wave18c_p1_2_p2_3_patched_inspect_fork_legacy_and_dag_branch_preservation(tmp_path: Path):
    exec_store = ExecutionStore(tmp_path / "exec_pf.db")
    reg = WorkflowRegistry()
    engine = WorkflowEngine(registry=reg, execution_store=exec_store)
    effects = EffectStore(exec_store)
    attempts = AttemptStore(exec_store)

    # Create pre-existing legacy execution before patch exists
    rev = exec_store.create_revision(manifest={"entrypoint": "wf:leg"})
    ex = exec_store.create_execution(execution_id="leg-noparam", run_id="r0", session_id="s0", revision_id=rev.revision_id)
    l, r = attempts.lease("leg-noparam", expected_version=ex.status_version, owner_id="test", attempt_id="att-leg")
    attempts.activate(l.attempt_id, generation=l.generation, expected_execution_version=r.status_version)
    rt_v1 = DurableWorkflowRuntime(effects, execution_id="leg-noparam", attempt_id=l.attempt_id)
    asyncio.run(rt_v1.run_step(StepDefinition(name="step_1", fn=lambda _x: "old"), {}))
    # Replaying with patched(change_id, before_step=None) returns False for legacy run!
    rt_v2 = DurableWorkflowRuntime(effects, execution_id="leg-noparam", attempt_id=l.attempt_id)
    assert rt_v2.patched("v3_upgrade") is False

    # Patched workflow: export_diagram & fork_from_step succeed without KeyError on __inspect__
    branch_c_calls = [0]

    def _branch_steps(_inp: dict[str, Any], rt: DurableWorkflowRuntime):
        use_new = rt.patched("v2_branch", before_step="b")
        return [
            StepDefinition(name="a", fn=lambda _x: "a_new" if use_new else "a_old"),
            StepDefinition(name="b", depends_on=("a",), when=lambda outs: outs["a"] == "a_new", fn=lambda c: c["deps"]["a"] + "+b"),
            StepDefinition(name="skip_me", depends_on=("a",), when=lambda _o: False, fn=lambda _c: "nope"),
            StepDefinition(name="c", fn=lambda _x: (branch_c_calls.__setitem__(0, branch_c_calls[0] + 1), "c_done")[1]),
        ]

    reg.register(WorkflowDefinition(name="patched_dag", mode="dag", steps_factory=_branch_steps))
    diag_def = engine.export_diagram("patched_dag")
    assert len(diag_def["nodes"]) == 4

    r1 = asyncio.run(engine.start("patched_dag", {}, execution_id="pdag-1"))
    assert r1.status == "completed" and branch_c_calls[0] == 1
    diag_run = engine.export_diagram("patched_dag", run_id="pdag-1")
    st_map = {n["name"]: n["status"] for n in diag_run["nodes"]}
    assert st_map["skip_me"] == "skipped"
    assert st_map["a"] == "committed"

    # Fork from "b" preserves committed sibling branch "c" and clones patch:* marker
    r2 = asyncio.run(engine.fork_from_step("pdag-1", from_step="b", new_execution_id="pdag-fork"))
    assert r2.status == "completed"
    assert branch_c_calls[0] == 1  # sibling branch "c" was cloned, NOT re-executed!
    cloned_effects = effects.list_committed_for_execution("pdag-fork")
    assert any(eff.action_id == "patch:v2_branch" for eff in cloned_effects)
    engine.close()


def test_wave18c_p1_3_p1_4_p2_1_map_compensation_child_depth_wakeup_and_step_cache_hardening(tmp_path: Path):
    # P2-1: canonical_input_hash type safety, NaN rejection, TTL validation, max_entries eviction
    assert canonical_input_hash(b"abc") != canonical_input_hash("b'abc'")
    assert canonical_input_hash({1: "a", "2": "b"}) == canonical_input_hash({"2": "b", 1: "a"})
    with pytest.raises(ValueError):
        canonical_input_hash(float("nan"))

    sc = WorkflowStepCacheStore(tmp_path / "sc.sqlite", max_entries=2)
    try:
        with pytest.raises(ValueError):
            sc.put("ws", "wf", "st", "h1", {"ok": 1}, ttl_s=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            sc.put("ws", "wf", "st", "h1", {"ok": 1}, ttl_s=float("inf"))
        sc.put("ws", "wf", "st", "h1", {"v": 1}, ttl_s=60.0, now=10.0)
        sc.put("ws", "wf", "st", "h2", {"v": 2}, ttl_s=60.0, now=20.0)
        sc.put("ws", "wf", "st", "h3", {"v": 3}, ttl_s=60.0, now=30.0)
        assert sc.stats(workspace_id="ws")["entries"] == 2
        assert sc.get("ws", "wf", "st", "h1", now=31.0)[0] is False
    finally:
        sc.close()

    # P1-3: map_step max_items + compensation on partial failure
    exec_store = ExecutionStore(tmp_path / "exec_mc.db")
    reg = WorkflowRegistry()
    engine = WorkflowEngine(registry=reg, execution_store=exec_store)
    map_comp: list[Any] = []

    def _map_fn(x: int) -> int:
        if x == 3:
            raise RuntimeError("boom on 3")
        return x * 10

    async def _run_map_tests():
        rev = exec_store.create_revision(manifest={"entrypoint": "wf:m"})
        ex = exec_store.create_execution(execution_id="map-ex", run_id="rm", session_id="sm", revision_id=rev.revision_id)
        l, r = AttemptStore(exec_store).lease("map-ex", expected_version=ex.status_version, owner_id="t", attempt_id="am")
        AttemptStore(exec_store).activate(l.attempt_id, generation=l.generation, expected_execution_version=r.status_version)
        rt = DurableWorkflowRuntime(EffectStore(exec_store), execution_id="map-ex", attempt_id=l.attempt_id)
        with pytest.raises(ValueError, match="max_items"):
            await rt.map_step("too_big", [1, 2, 3], lambda x: x, max_items=2)
        with pytest.raises(RuntimeError, match="boom on 3"):
            await rt.map_step(
                "m_fail",
                [1, 2, 3],
                _map_fn,
                max_concurrency=1,
                compensate=lambda inp, out: map_comp.append((inp, out)),
            )
        assert len(map_comp) == 2

    asyncio.run(_run_map_tests())

    # P1-4: Suspended child finishing via resume_from_signal automatically wakes parent + depth limit
    reg.register(
        WorkflowDefinition(
            name="susp_child",
            steps_factory=lambda _inp, rt: [
                StepDefinition(name="wait_sig", fn=lambda _x: rt.wait_for_signal("go_child", step_name="wait_sig")),
            ],
        )
    )

    async def _parent_step(ctx: dict[str, Any], rt: DurableWorkflowRuntime):
        _ = ctx
        return await rt.run_child_workflow("susp_child", {})

    reg.register(
        WorkflowDefinition(
            name="parent_of_susp",
            steps_factory=lambda _inp, rt: [
                StepDefinition(name="call_child", fn=lambda c: _parent_step(c, rt)),
            ],
        )
    )
    reg.register(
        WorkflowDefinition(
            name="recursive_child",
            steps_factory=lambda _inp, rt: [
                StepDefinition(name="recurse", fn=lambda _x: rt.run_child_workflow("recursive_child", {})),
            ],
        )
    )

    async def _run_child_tests():
        p_rec = await engine.start("parent_of_susp", {}, execution_id="parent-susp-1")
        assert p_rec.status == "suspended"
        children = engine._stores()[1].list_child_runs("parent-susp-1")
        assert len(children) == 1 and children[0].status == "suspended"

        resumed_child = await engine.resume_from_signal(children[0].execution_id, "go_child", payload={"ok": 42})
        assert resumed_child.status == "completed"
        # Wait briefly for parent wakeup task dispatched by notify_signal
        for _ in range(100):
            p_after = engine.get_run("parent-susp-1")
            if p_after is not None and p_after.status == "completed":
                break
            await asyncio.sleep(0)
        p_final = engine.get_run("parent-susp-1")
        assert p_final is not None and p_final.status == "completed"
        assert json.dumps(p_final.outputs).find("42") != -1

        rec_fail = await engine.start("recursive_child", {}, execution_id="rec-limit-1")
        assert rec_fail.status in {"failed", "dead_lettered"}
        assert "depth limit" in (rec_fail.last_error or "")
        assert len(engine._stores()[1].list_runs(workflow_name="recursive_child")) <= MAX_CHILD_WORKFLOW_DEPTH + 1

    asyncio.run(_run_child_tests())
    engine.close()
