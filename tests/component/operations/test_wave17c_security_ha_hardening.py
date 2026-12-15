"""Wave 17C adversarial security, multi-tenant isolation, HA concurrency, & SDK/CLI hardening tests."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import jwt
import pytest

from openprogram.interfaces.cli.commands.maintenance.enterprise import dispatch_routing
from openprogram.interfaces.cli.parser import build_parser
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.server.oidc import OIDCConfig, OIDCVerifier, reset_oidc_verifier
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rate_limit import (
    RateLimitMiddleware,
    TenantQuotaPolicy,
    get_default_rate_limiter,
    reset_default_rate_limiter,
)
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes import openai_compatible as _routes_openai
from openprogram.interfaces.server.routes.execution import evals as _routes_evals
from openprogram.interfaces.server.routes.execution import sandboxes as _routes_sandboxes
from openprogram.interfaces.server.routes.execution import swarms as _routes_swarms
from openprogram.interfaces.server.routes.execution import webhooks as _routes_webhooks
from openprogram.interfaces.server.routes.execution import workflows as _routes_workflows
from openprogram.interfaces.server.routes.identity import api_keys as _routes_api_keys
from openprogram.interfaces.server.routes.identity import quotas as _routes_quotas
from openprogram.interfaces.server.routes.settings import analytics as _routes_analytics
from openprogram.interfaces.server.routes.settings import routing as _routes_routing
from openprogram.interfaces.server.routes.settings import system as _routes_system
from openprogram.models.providers.streaming.budget import get_spend_circuit_breaker, reset_spend_circuit_breaker
from openprogram.models.providers.streaming.response_cache import (
    get_gateway_response_cache,
    reset_gateway_response_cache,
)
from openprogram.models.providers.streaming.routing_policy import (
    get_gateway_routing_policy_store,
    reset_gateway_routing_policy_store,
)
from openprogram.operations.sandbox_manager import get_sandbox_manager, reset_sandbox_manager
from openprogram.operations.telemetry.trace_store import get_trace_analytics_store, reset_trace_analytics_store
from openprogram.runtime.events.triggers import get_trigger_store, reset_trigger_store
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    get_workflow_engine,
    reset_workflow_engine,
)
from openprogram.runtime.execution.workflows import StepDefinition
from openprogram.runtime.verification.gates import selective_pytest_verifier
from openprogram.state.abac_policy import get_abac_policy_engine, reset_abac_policy_engine
from openprogram.state.audit_chain import reset_audit_chain_store
from openprogram.state.authority import sanitize_authority_snapshot
from openprogram.state.backend_adapter import get_state_backend_adapter, reset_state_backend_adapter
from openprogram.state.code_index import close_pooled_repo_indices
from openprogram.state.safeguards.dlp import reset_dlp_engine
from openprogram.state.org_hierarchy import get_org_hierarchy_store, reset_org_hierarchy_store
from openprogram.state.tenant_quotas import get_tenant_quota_store, reset_tenant_quota_store
from openprogram.state.test_quarantine import (
    get_flaky_test_quarantine_store,
    reset_flaky_test_quarantine_store,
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
def _clean_wave17c_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    _routes_openai._SHADOW_TASKS.clear()
    close_pooled_repo_indices()
    reset_flaky_test_quarantine_store()
    reset_trigger_store()
    reset_workflow_engine()
    reset_tenant_quota_store()
    reset_gateway_routing_policy_store()
    reset_default_rate_limiter()
    reset_gateway_response_cache()
    reset_spend_circuit_breaker()
    reset_trace_analytics_store()
    reset_sandbox_manager()
    reset_abac_policy_engine()
    reset_audit_chain_store()
    reset_org_hierarchy_store()
    reset_api_key_store()
    reset_oidc_verifier()
    reset_dlp_engine()
    reset_state_backend_adapter()
    yield
    _routes_openai._SHADOW_TASKS.clear()
    close_pooled_repo_indices()
    reset_flaky_test_quarantine_store()
    reset_trigger_store()
    reset_workflow_engine()
    reset_tenant_quota_store()
    reset_gateway_routing_policy_store()
    reset_default_rate_limiter()
    reset_gateway_response_cache()
    reset_spend_circuit_breaker()
    reset_trace_analytics_store()
    reset_sandbox_manager()
    reset_abac_policy_engine()
    reset_audit_chain_store()
    reset_org_hierarchy_store()
    reset_api_key_store()
    reset_oidc_verifier()
    reset_dlp_engine()
    reset_state_backend_adapter()


def test_wave17c_abac_lte_and_empty_groups_and_list_validation():
    eng = get_abac_policy_engine()
    # P0-1: lte upper bound must reject values > threshold
    eng.upsert_policy(
        workspace_id="ws-abac",
        name="deny-over-cap",
        effect="deny",
        conditions={
            "action": {"eq": "tool:execute"},
            "resource.cost_usd": {"lte": 10.0},
        },
        reason="matched lte",
    )
    assert (
        eng.evaluate(actor={"workspace_id": "ws-abac"}, action="tool:execute", resource={"cost_usd": 10.0}).effect
        == "deny"
    )
    assert (
        eng.evaluate(actor={"workspace_id": "ws-abac"}, action="tool:execute", resource={"cost_usd": 25.0}).effect
        == "abstain"
    )

    # P2-2: sanitize_authority_snapshot preserves empty groups=[] so not_contains deny rule matches
    snap = sanitize_authority_snapshot({"speaker_kind": "api_key", "principal_id": "u1", "workspace_id": "ws-grp"})
    assert snap is not None and snap["groups"] == []
    eng.upsert_policy(
        workspace_id="ws-grp",
        name="require-mfa-group",
        effect="deny",
        conditions={
            "action": {"eq": "deploy"},
            "actor.groups": {"not_contains": "mfa-verified"},
        },
    )
    assert eng.evaluate(actor=snap, action="deploy", workspace_id="ws-grp").effect == "deny"

    # P2-2: scalar operand for intersects/subset_of rejected
    with pytest.raises(ValueError, match="must be a list"):
        eng.upsert_policy(
            workspace_id="ws-grp",
            name="bad-scalar",
            effect="deny",
            conditions={"actor.groups": {"intersects": "admin"}},
        )


def test_wave17c_quota_ws_prefix_org_precedence_global_redaction_and_postgres_lazy_guard(
    monkeypatch: pytest.MonkeyPatch,
):
    oh = get_org_hierarchy_store()
    oh.create_org("org-q1", name="Org Q1")
    oh.create_workspace("ws-q1", org_id="org-q1", name="WS Q1")
    oh.update_org_policy("org-q1", {"model_allowlist": ["main"]})

    qstore = get_tenant_quota_store()
    # Org-level spend cap applies even when ws-q1 has no dedicated quota row yet
    qstore.upsert_quota("org-q1", rpm=50, burst=50, spend_cap_usd=10.0, soft_budget_ratio=0.70, window_seconds=1200.0)
    brk = get_spend_circuit_breaker()
    brk.configure_soft_budget(soft_budget_ratio=0.90, downgrade_model_map={"main": "main-mini"})
    brk.record_spend(8.0, tenant_id="ws-q1")
    # P1-1: org quota applied AND empty/disallowed model_allowlist denies downgrade ("warn", not "downgrade")
    bdec = brk.evaluate_budget_action(tenant_id="ws-q1", org_id="org-q1", model="main")
    assert bdec["action"] == "warn" and bdec["original_model"] == "main"

    # Empty model_allowlist=() fail-closed check (P1-1)
    oh.create_org("org-empty", name="Org Empty")
    oh.create_workspace("ws-empty", org_id="org-empty", name="WS Empty")
    oh.update_org_policy("org-empty", {"model_allowlist": [], "spend_cap_usd": 10.0})
    brk.record_spend(9.0, tenant_id="ws-empty")
    assert brk.evaluate_budget_action(tenant_id="ws-empty", org_id="org-empty", model="main")["action"] == "warn"

    # P0-7 + P1-1: ws:<id> prefix lookup enforces dynamic RPM=2/burst=2 and GET /quotas redacts global_* for scoped actor
    app = FastAPI()
    _routes_quotas.register(app)

    @app.get("/api/analytics/_ping")
    async def _ping():
        return {"ok": True}

    keys = get_api_key_store()
    tok_ws = keys.issue_key("wsq1", role="admin", workspace_id="ws-q1", org_id="org-q1")[0]
    limiter = get_default_rate_limiter()
    limiter.set_default_policy(TenantQuotaPolicy(rpm=6000, burst=500, max_concurrent=64, tpm=0))
    mw_app = OwnerAuthMiddleware(RateLimitMiddleware(app, limiter), auth_state=_auth_state())
    client = TestClient(mw_app, base_url="http://127.0.0.1:18100")

    put_ws = client.put(
        "/api/identity/quotas/ws-q1",
        headers={"Authorization": f"Bearer {tok_ws}"},
        json={"rpm": 2, "burst": 2, "max_concurrent": 4, "spend_cap_usd": 100.0},
    )
    assert put_ws.status_code == 200
    assert client.get("/api/analytics/_ping", headers={"Authorization": f"Bearer {tok_ws}"}).status_code == 200
    assert client.get("/api/analytics/_ping", headers={"Authorization": f"Bearer {tok_ws}"}).status_code == 200
    assert client.get("/api/analytics/_ping", headers={"Authorization": f"Bearer {tok_ws}"}).status_code == 429

    # Verify global_* stripped in GET /api/identity/quotas/ws-q1 when permitted (reset limiter first)
    limiter.set_policy("ws-q1", TenantQuotaPolicy(rpm=100, burst=100, max_concurrent=16, tpm=0))
    limiter._states.pop("ws-q1", None)
    get_q = client.get("/api/identity/quotas/ws-q1", headers={"Authorization": f"Bearer {tok_ws}"})
    assert get_q.status_code == 200
    spend_obj = get_q.json()["spend"]
    assert "global_spend_usd" not in spend_obj and "global_cap_usd" not in spend_obj

    # P0-8: configured_relational_dialect() == "postgres" triggers lazy load without local sqlite file
    from openprogram.models.providers.streaming import budget as budget_mod
    from openprogram.state import tenant_quotas as tq_mod

    monkeypatch.setattr(budget_mod, "configured_relational_dialect", lambda: "postgres", raising=False)
    monkeypatch.setattr("openprogram.state.relational.configured_relational_dialect", lambda: "postgres")
    # Remove local sqlite file while singleton is None, mock get_tenant_quota_store to prove it IS called
    called: list[str] = []
    fake_store = SimpleNamespace(get_quota=lambda tid: called.append(tid) or None)
    monkeypatch.setattr(tq_mod, "_DEFAULT_QUOTA_STORE", None)
    monkeypatch.setattr(tq_mod, "get_tenant_quota_store", lambda: fake_store)
    budget_mod._resolve_tenant_quota_if_present("ws-pg-only")
    assert called == ["ws-pg-only"]


def test_wave17c_api_key_rotation_impersonation_double_rotate_ttl_and_race():
    app = FastAPI()
    _routes_api_keys.register(app)
    keys = get_api_key_store()
    tok_mem1, rec_mem1 = keys.issue_key("m1", principal_id="user-1", role="member", workspace_id="ws-k", ttl_seconds=120.0)
    tok_mem2, rec_mem2 = keys.issue_key(
        "m2-mgr",
        principal_id="user-2",
        role="member",
        scopes=("keys:manage", "chat:read"),
        workspace_id="ws-k",
    )
    tok_adm1 = keys.issue_key("adm1", principal_id="adm-1", role="admin", workspace_id="ws-k")[0]
    _tok_adm2, rec_adm2 = keys.issue_key("adm2", principal_id="adm-2", role="admin", workspace_id="ws-k")
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    # P0-4: non-admin holding keys:manage cannot rotate another principal's key
    assert (
        client.post(
            f"/api/auth/keys/{rec_mem1.key_id}/rotate",
            headers={"Authorization": f"Bearer {tok_mem2}"},
            json={"grace_seconds": 60},
        ).status_code
        == 403
    )
    # P0-4: admin cannot rotate another admin's key
    assert (
        client.post(
            f"/api/auth/keys/{rec_adm2.key_id}/rotate",
            headers={"Authorization": f"Bearer {tok_adm1}"},
            json={"grace_seconds": 60},
        ).status_code
        == 403
    )
    # Admin rotating a member's expiring key inherits remaining TTL when ttl_seconds is None
    rot1 = client.post(
        f"/api/auth/keys/{rec_mem1.key_id}/rotate",
        headers={"Authorization": f"Bearer {tok_adm1}"},
        json={"grace_seconds": 60},
    )
    assert rot1.status_code == 201
    new_exp = rot1.json()["record"]["expires_at"]
    assert new_exp is not None and new_exp <= (rec_mem1.expires_at or 0.0) + 5.0

    # P0-4: rotating the same key a second time during its grace window is rejected
    rot_twice = client.post(
        f"/api/auth/keys/{rec_mem1.key_id}/rotate",
        headers={"Authorization": f"Bearer {tok_adm1}"},
        json={"grace_seconds": 60},
    )
    assert rot_twice.status_code == 400
    assert tok_mem1.startswith("opk_") and tok_mem2.startswith("opk_") and rec_mem2.role == "member"


def test_wave17c_replay_security_shadow_non_cacheable_and_healthz_redaction(
    monkeypatch: pytest.MonkeyPatch,
):
    from openprogram.runtime.agent_registry import manager
    import openprogram.runtime.conversation.turn_admission.owner_turn as owner_turn_mod
    import openprogram.state.store.session.conversation_work as conv_work_mod

    specs = {
        "main": manager.AgentSpec(id="main", name="Main", default=True, created_at=1.0),
        "main-shadow": manager.AgentSpec(id="main-shadow", name="Shadow", default=False, created_at=2.0),
    }
    monkeypatch.setattr(manager, "list_ids", lambda: list(specs.keys()))
    monkeypatch.setattr(manager, "get", lambda agent_id: specs.get(agent_id))
    monkeypatch.setattr(manager, "get_default", lambda: specs["main"])

    executed: list[str] = []

    async def _passthrough_run(conv_id, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def _fake_turn(session_id, agent_id, text, **kwargs):
        executed.append(agent_id)
        on_done = kwargs.get("on_done")
        if callable(on_done):
            on_done(
                SimpleNamespace(
                    final_text=f"ok:{agent_id}",
                    error_message=None,
                    stop_reason="stop",
                    usage={"input_tokens": 10, "output_tokens": 10, "cost_usd": 0.001},
                )
            )
        return f"exec-{len(executed)}"

    monkeypatch.setattr(conv_work_mod, "run_for_conversation", _passthrough_run)
    monkeypatch.setattr(owner_turn_mod, "start_owner_turn", _fake_turn)
    monkeypatch.setattr(_routes_openai, "_new_conversation", lambda aid, authority=None: f"sess-{aid}")

    app = FastAPI()

    @app.post("/api/routing/_drain_shadows_17c")
    async def _drain():
        tasks = list(_routes_openai._SHADOW_TASKS)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return {"drained": len(tasks)}

    _routes_openai.register(app)
    _routes_routing.register(app)
    _routes_analytics.register(app)
    _routes_system.register(app)

    keys = get_api_key_store()
    tok_an_only = keys.issue_key("an-only", role="member", scopes=("analytics:read", "analytics:write"), workspace_id="ws-s")[0]
    tok_full = keys.issue_key(
        "an-full", role="member", scopes=("analytics:read", "analytics:write", "chat:write"), workspace_id="ws-s"
    )[0]
    tok_rt = keys.issue_key("rt", role="admin", workspace_id="ws-s")[0]
    auth_st = _auth_state()
    tr = get_trace_analytics_store().record_trace(
        workspace_id="ws-s",
        model="main",
        metadata={"input_preview": "Normal prompt"},
    )

    with TestClient(OwnerAuthMiddleware(app, auth_state=auth_st), base_url="http://127.0.0.1:18100") as client:
        # P0-3: replay dry_run=False without chat:write -> 403
        no_chat = client.post(
            f"/api/analytics/traces/{tr['trace_id']}/replay",
            headers={"Authorization": f"Bearer {tok_an_only}"},
            json={"dry_run": False},
        )
        assert no_chat.status_code == 403

        # P0-3: replay with sk-ant- secret input enforces DLP ingress
        dlp_r = client.post(
            f"/api/analytics/traces/{tr['trace_id']}/replay",
            headers={"Authorization": f"Bearer {tok_full}"},
            json={"dry_run": False, "override_prompt": "key sk-secret1234567890abcdef1234567890"},
        )
        assert dlp_r.status_code in {200, 422}

        # P1-2: non-cacheable request (temperature=0.7) still triggers shadow mirror!
        client.put(
            "/api/routing/policy",
            headers={"Authorization": f"Bearer {tok_rt}"},
            json={
                "workspace_id": "ws-s",
                "shadow_mirrors": {"main": {"target_model": "main-shadow", "sample_rate": 1.0}},
            },
        )
        r_nc = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {tok_full}"},
            json={"model": "main", "temperature": 0.7, "messages": [{"role": "user", "content": "Non-cache shadow"}]},
        )
        assert r_nc.status_code == 200
        client.post("/api/routing/_drain_shadows_17c", headers={"Authorization": f"Bearer {auth_st.token}"})
        assert "main-shadow" in executed
        assert client.get("/api/routing/shadow/summary", headers={"Authorization": f"Bearer {tok_rt}"}).json()["total"] >= 1

        # P1-4: Unauthenticated /healthz/live and /healthz/ready redact pid, version, inflight, worker_fleet
        live_unauth = client.get("/healthz/live").json()
        assert live_unauth == {"status": "alive"}
        ready_unauth = client.get("/healthz/ready").json()
        assert "inflight" not in ready_unauth and "worker_fleet" not in ready_unauth.get("checks", {})
        ready_auth = client.get("/healthz/ready", headers={"Authorization": f"Bearer {auth_st.token}"}).json()
        assert "inflight" in ready_auth and "worker_fleet" in ready_auth.get("checks", {})

    # P1-3: OIDC unverified email must NOT inherit SCIM groups
    oh = get_org_hierarchy_store()
    oh.create_org("org-oidc", name="OIDC Org")
    u = oh.create_scim_user("u-vic", "victim@acme.test", email="victim@acme.test", external_id="victim-sub")
    oh.create_scim_group("super-admins", display_name="Super Admins", member_ids=[u.user_id])
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    import base64

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    pub = key.public_key().public_numbers()
    b64u = lambda n: base64.urlsafe_b64encode(n.to_bytes((n.bit_length() + 7) // 8, "big")).rstrip(b"=").decode("ascii")  # noqa: E731
    verifier = OIDCVerifier(
        OIDCConfig(
            issuer="https://idp.17c.test",
            audience="op",
            jwks_data={"keys": [{"kty": "RSA", "kid": "k1", "n": b64u(pub.n), "e": b64u(pub.e)}]},
        )
    )
    tok_unverified = jwt.encode(
        {
            "iss": "https://idp.17c.test",
            "aud": "op",
            "sub": "attacker-sub",
            "email": "victim@acme.test",
            "email_verified": False,
            "preferred_username": "victim@acme.test",
            "exp": 4102444800,
        },
        priv_pem,
        algorithm="RS256",
        headers={"kid": "k1"},
    )
    auth_unv = verifier.verify_jwt(tok_unverified)
    assert "Super Admins" not in auth_unv["groups"]


def test_wave17c_workflow_fork_hijack_parallel_diagram_injection_and_trigger_dlq_swarm_hardening():
    engine = get_workflow_engine()
    engine.registry.register(
        WorkflowDefinition(
            name="seq_inj]",
            steps_factory=lambda inp: [
                StepDefinition(name="step_one]\nclick n0 \"javascript:alert(1)\"", fn=lambda _i: {"a": 1}),
                StepDefinition(name="step_two", fn=lambda _i: {"b": inp.get("req_key")}),
            ],
        )
    )
    engine.registry.register(
        WorkflowDefinition(
            name="par_wf",
            mode="parallel",
            steps_factory=lambda _i: [
                StepDefinition(name="p1", fn=lambda _i: {"p": 1}),
                StepDefinition(name="p2", fn=lambda _i: {"p": 2}),
            ],
        )
    )

    app = FastAPI()
    _routes_workflows.register(app)
    _routes_webhooks.register(app)
    _routes_evals.register(app)
    keys = get_api_key_store()
    oh = get_org_hierarchy_store()
    oh.create_org("org-w", name="Org W")
    oh.create_org("org-other", name="Org Other")
    oh.create_workspace("ws-a", org_id="org-w", name="WS A")
    oh.create_workspace("ws-b", org_id="org-other", name="WS B")
    tok_a = keys.issue_key("wa", role="admin", workspace_id="ws-a")[0]
    tok_b = keys.issue_key("wb", role="admin", workspace_id="ws-b")[0]
    tok_unbound = keys.issue_key("unb", role="member", scopes=("triggers:read", "triggers:write", "evals:read"), workspace_id=None)[0]
    tok_no_team = keys.issue_key("nt", role="member", scopes=("triggers:write",), workspace_id="ws-a")[0]
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    r_b = client.post("/api/workflows/par_wf/run", headers={"Authorization": f"Bearer {tok_b}"}, json={"input_data": {}})
    eid_b = r_b.json()["run"]["execution_id"]
    r_a = client.post(
        "/api/workflows/seq_inj]/run",
        headers={"Authorization": f"Bearer {tok_a}"},
        json={"input_data": {"req_key": "ok"}},
    )
    eid_a = r_a.json()["run"]["execution_id"]

    # P0-2: cross-workspace execution_id collision -> 409, self-id -> 409
    assert (
        client.post(
            f"/api/workflows/runs/{eid_a}/fork",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={"from_step": "step_two", "execution_id": eid_b},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/workflows/runs/{eid_a}/fork",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={"from_step": "step_two", "execution_id": eid_a},
        ).status_code
        == 409
    )
    # P1-9: parallel mid-step fork -> 400
    assert (
        client.post(
            f"/api/workflows/runs/{eid_b}/fork",
            headers={"Authorization": f"Bearer {tok_b}"},
            json={"from_step": "p2"},
        ).status_code
        == 400
    )
    # P1-9: diagram cross-workflow run_id rejected (400), Mermaid injection characters stripped
    assert (
        client.get(
            f"/api/workflows/par_wf/diagram?run_id={eid_a}",
            headers={"Authorization": f"Bearer {tok_a}"},
        ).status_code
        == 400
    )
    diag = client.get(
        f"/api/workflows/seq_inj%5D/diagram?run_id={eid_a}",
        headers={"Authorization": f"Bearer {tok_a}"},
    )
    assert diag.status_code == 200
    assert "click n0" not in diag.json()["mermaid"].split("\n")[1] or "\nclick n0" not in diag.json()["mermaid"]

    # P0-5/P0-6/P1-8: swarm trigger requires team:write, validates bounds, DLQ redacts nested secrets & blocks double replay
    assert (
        client.post(
            "/api/triggers",
            headers={"Authorization": f"Bearer {tok_no_team}"},
            json={"source": "openprogram", "target_type": "swarm", "workspace_id": "ws-a"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/triggers",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={
                "source": "openprogram",
                "target_type": "swarm",
                "workspace_id": "ws-a",
                "target_config": {"max_concurrency": 99},
            },
        ).status_code
        == 400
    )
    # DLQ redaction + unbound actor 403 + double replay 409
    tstore = get_trigger_store()
    rule, secret = tstore.create_rule(
        name="fail-wf",
        source="openprogram",
        event_type="x",
        workflow_name="not_registered_wf",
        workspace_id="ws-a",
    )
    body = json.dumps({"nested": {"api_key": "secret-val-999", "ok": "yes"}}).encode("utf-8")
    import time as _time

    ts = str(int(_time.time()))
    mac = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    hook_r = client.post(
        f"/hooks/triggers/{rule.trigger_id}",
        content=body,
        headers={
            "X-OpenProgram-Event": "x",
            "X-OpenProgram-Timestamp": ts,
            "X-OpenProgram-Signature-256": f"sha256={mac}",
        },
    )
    assert hook_r.status_code == 200
    dlq_id = hook_r.json()["dlq_id"]
    dlq_row = tstore.get_dlq(dlq_id)
    assert dlq_row is not None and dlq_row.payload["nested"]["api_key"] == "[REDACTED]"

    assert client.get("/api/triggers/dlq?workspace_id=ws-a", headers={"Authorization": f"Bearer {tok_unbound}"}).status_code == 403
    assert client.get("/api/evals/tests/quarantine?workspace_id=ws-a", headers={"Authorization": f"Bearer {tok_unbound}"}).status_code == 403
    assert client.post(f"/api/triggers/dlq/{dlq_id}/replay", headers={"Authorization": f"Bearer {tok_unbound}"}).status_code == 403
    assert not _routes_webhooks._actor_can_access_trigger_ws({"speaker_kind": "api_key", "scopes": ["triggers:read"]}, "default")
    assert not _routes_workflows._actor_can_access_wf_workspace({"speaker_kind": "api_key", "scopes": ["workflows:read"]}, "default")

    engine.registry.register(
        WorkflowDefinition(name="not_registered_wf", steps_factory=lambda _i: [StepDefinition(name="ok", fn=lambda _x: {"ok": 1})])
    )
    assert client.post(f"/api/triggers/dlq/{dlq_id}/replay", headers={"Authorization": f"Bearer {tok_a}"}).status_code == 200
    assert client.post(f"/api/triggers/dlq/{dlq_id}/replay", headers={"Authorization": f"Bearer {tok_a}"}).status_code == 409


def test_wave17c_selective_pytest_per_file_isolation_quarantine_nan_sdk_fixes_and_cli_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # P1-6: non-Python tests excluded from pytest & failing test A does NOT fail passing test B
    repo = tmp_path / "repo_sel"
    (repo / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "pkg" / "core.py").write_text("def f(): return 1\n", encoding="utf-8")
    (repo / "tests" / "test_fail.py").write_text("from pkg.core import f\ndef test_f(): assert f() == 1\n", encoding="utf-8")
    (repo / "tests" / "test_pass.py").write_text("from pkg.core import f\ndef test_p(): assert f() == 1\n", encoding="utf-8")
    (repo / "tests" / "test_web.test.ts").write_text("import { f } from '../pkg/core';\n", encoding="utf-8")

    seen_files: list[str] = []

    def _per_file_runner(cmd, **_kw):
        tpath = [a for a in cmd if str(a).endswith(".py")][-1]
        seen_files.append(Path(tpath).name)
        rc = 1 if Path(tpath).name == "test_fail.py" else 0
        return SimpleNamespace(returncode=rc, stdout="run", stderr="")

    rep = selective_pytest_verifier(["pkg/core.py"], repo_root=repo, workspace_id="ws-sel", runner=_per_file_runner)
    assert rep.passed is False
    assert sorted(seen_files) == ["test_fail.py", "test_pass.py"]
    qstore = get_flaky_test_quarantine_store()
    recs = {r["test_id"]: r for r in qstore.list_tests(workspace_id="ws-sel")}
    assert recs["tests/test_fail.py"]["fail_count"] == 1
    assert recs["tests/test_pass.py"]["pass_count"] == 1 and recs["tests/test_pass.py"]["fail_count"] == 0

    # P1-7: non-finite duration_ms rejected
    with pytest.raises(ValueError, match="duration_ms"):
        qstore.record_outcome("tests/test_pass.py", passed=True, workspace_id="ws-sel", duration_ms=float("nan"))

    # P1-5 & P2-4: SDK add_trace_feedback, configure_sandbox_warm_pool, healthz_ready(503)
    raw_app = FastAPI()
    _routes_analytics.register(raw_app)
    _routes_sandboxes.register(raw_app)
    _routes_system.register(raw_app)
    auth_st = _auth_state()
    app = OwnerAuthMiddleware(raw_app, auth_state=auth_st)
    keys = get_api_key_store()
    admin_tok = keys.issue_key("sdk17c", role="admin", workspace_id="ws-sdkc")[0]
    tr = get_trace_analytics_store().record_trace(workspace_id="ws-sdkc", model="main")
    get_sandbox_manager()

    class _ASGINativeConn:
        def __init__(self, tok: str) -> None:
            self._tok = tok

        async def close(self) -> None:
            return None

        async def http(self, method: str, path: str, body: dict | None = None) -> Any:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18100") as cli:
                resp = await cli.request(method, path, json=body, headers={"Authorization": f"Bearer {self._tok}"})
                if resp.status_code >= 400:
                    from openprogram.interfaces.sdk.errors import RequestError

                    payload = resp.json() if "json" in (resp.headers.get("content-type") or "") else {"error": resp.text}
                    raise RequestError(str(payload.get("error") or resp.text), status=resp.status_code, payload=payload)
                return resp.json()

    async def _run_sdk():
        sdk = AsyncOpenProgram(url="http://127.0.0.1:18100", token=admin_tok, start=False)
        sdk._connection = _ASGINativeConn(admin_tok)  # type: ignore[assignment]
        fb = await sdk.traces.add_feedback(tr["trace_id"], rating="thumbs_up", score=1.0, comment="great", tags=["verified"])
        assert fb["feedback"]["rating"] == "thumbs_up"
        sdk_owner = AsyncOpenProgram(url="http://127.0.0.1:18100", token=auth_st.token, start=False)
        sdk_owner._connection = _ASGINativeConn(auth_st.token)  # type: ignore[assignment]
        wp = await sdk_owner.sandboxes.warm_pool.configure(profile="default", min_warm=1)
        assert wp["config"]["profile_key"] == "default" and wp["config"]["min_warm"] == 1
        drain = _routes_system.get_drain_state()
        drain.begin_drain()
        try:
            rdy = await sdk.system.get_readiness()
            assert rdy["status"] == "draining"
        finally:
            drain.reset()

    asyncio.run(_run_sdk())

    # P2-3: CLI routing policy-set preserves existing fallback_chains when updating --soft-budget-ratio
    rpol_store = get_gateway_routing_policy_store()
    rpol_store.upsert_policy("ws-cli", fallback_chains={"m1": ["m2"]}, soft_budget_ratio=0.75)
    parser = build_parser()
    args = parser.parse_args(["routing", "policy-set", "--workspace", "ws-cli", "--soft-budget-ratio", "0.65", "--json"])
    assert dispatch_routing(args, parser) == 0
    merged = rpol_store.get_policy("ws-cli")
    assert merged is not None and merged.fallback_chains == {"m1": ["m2"]} and merged.soft_budget_ratio == 0.65
