"""Wave 17A tests: dynamic routing, K8s probes, tenant quotas, API key grace rotation & group ABAC federation."""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import time

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
import jwt
from jwt.algorithms import RSAAlgorithm
import pytest

from openprogram.interfaces.server.oidc import OIDCConfig, OIDCVerifier, reset_oidc_verifier
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rate_limit import (
    TenantQuotaPolicy,
    TenantRateLimiter,
    get_default_rate_limiter,
    reset_default_rate_limiter,
)
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes import openai_compatible as _routes_openai
from openprogram.interfaces.server.routes.execution import sandboxes as _routes_sandboxes
from openprogram.interfaces.server.routes.execution import workflows as _routes_workflows
from openprogram.interfaces.server.routes.identity import api_keys as _routes_api_keys
from openprogram.interfaces.server.routes.identity import policies as _routes_policies
from openprogram.interfaces.server.routes.identity import quotas as _routes_quotas
from openprogram.interfaces.server.routes.settings import analytics as _routes_analytics
from openprogram.interfaces.server.routes.settings import routing as _routes_routing
from openprogram.interfaces.server.routes.settings import system as _routes_system
from openprogram.interfaces.server.saml import (
    SAMLConfig,
    SAMLServiceProvider,
    reset_saml_config_store,
    sign_saml_xml,
)
from openprogram.models.providers.streaming.budget import (
    SpendCircuitBreaker,
    get_spend_circuit_breaker,
    reset_spend_circuit_breaker,
)
from openprogram.models.providers.streaming.response_cache import (
    get_gateway_response_cache,
    reset_gateway_response_cache,
)
from openprogram.models.providers.streaming.routing import reset_adaptive_model_router
from openprogram.models.providers.streaming.routing_policy import (
    GatewayRoutingPolicyStore,
    get_gateway_routing_policy_store,
    reset_gateway_routing_policy_store,
)
from openprogram.operations.sandbox_manager import reset_sandbox_manager
from openprogram.operations.telemetry.prompt_rollouts import (
    get_prompt_rollout_manager,
    reset_prompt_rollout_manager,
)
from openprogram.operations.telemetry.trace_store import (
    get_trace_analytics_store,
    reset_trace_analytics_store,
)
from openprogram.operations.worker.runner import _install_prompt_rollout_port
from openprogram.runtime.context.prompt_assembly.rollout_port import reset_prompt_rollout_port
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    get_workflow_engine,
    reset_workflow_engine,
)
from openprogram.runtime.execution.workflows import StepDefinition
from openprogram.runtime.permissions import policy as perm_policy
from openprogram.state.abac_policy import get_abac_policy_engine, reset_abac_policy_engine
from openprogram.state.audit_chain import get_audit_chain_store, reset_audit_chain_store
from openprogram.state.backend_adapter import get_state_backend_adapter, reset_state_backend_adapter
from openprogram.state.org_hierarchy import get_org_hierarchy_store, reset_org_hierarchy_store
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
def _clean_wave17a_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    _routes_openai._SHADOW_TASKS.clear()
    reset_tenant_quota_store()
    reset_gateway_routing_policy_store()
    reset_default_rate_limiter()
    reset_gateway_response_cache()
    reset_spend_circuit_breaker()
    reset_adaptive_model_router()
    reset_prompt_rollout_manager()
    reset_prompt_rollout_port()
    reset_trace_analytics_store()
    reset_sandbox_manager()
    reset_abac_policy_engine()
    reset_audit_chain_store()
    reset_org_hierarchy_store()
    reset_api_key_store()
    reset_oidc_verifier()
    reset_saml_config_store()
    reset_workflow_engine()
    reset_state_backend_adapter()
    yield
    _routes_openai._SHADOW_TASKS.clear()
    reset_tenant_quota_store()
    reset_gateway_routing_policy_store()
    reset_default_rate_limiter()
    reset_gateway_response_cache()
    reset_spend_circuit_breaker()
    reset_adaptive_model_router()
    reset_prompt_rollout_manager()
    reset_prompt_rollout_port()
    reset_trace_analytics_store()
    reset_sandbox_manager()
    reset_abac_policy_engine()
    reset_audit_chain_store()
    reset_org_hierarchy_store()
    reset_api_key_store()
    reset_oidc_verifier()
    reset_saml_config_store()
    reset_workflow_engine()
    reset_state_backend_adapter()


def _generate_rsa_jwk(kid: str = "kid-wave17a"):
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_jwk = json.loads(RSAAlgorithm.to_jwk(priv.public_key()))
    pub_jwk["kid"] = kid
    pub_jwk["use"] = "sig"
    pub_jwk["alg"] = "RS256"
    return priv, {"keys": [pub_jwk]}


def _generate_rsa_cert_and_key() -> tuple[str, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp.wave17a.test")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    return cert_pem, key_pem


def _build_saml_response_xml(
    *,
    response_id: str,
    assertion_id: str,
    in_response_to: str,
    issuer: str,
    sp_entity_id: str,
    acs_url: str,
    name_id: str,
    groups: list[str],
    workspace_id: str,
) -> str:
    now = datetime.now(timezone.utc)
    nb = (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    noa = (now + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    inst = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    group_xml = "".join(f"<saml:AttributeValue>{g}</saml:AttributeValue>" for g in groups)
    irt_attr = f' InResponseTo="{in_response_to}"' if in_response_to else ""
    return (
        '<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" '
        'xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" '
        f'ID="{response_id}" Version="2.0" IssueInstant="{inst}" '
        f'Destination="{acs_url}"{irt_attr}>'
        f"<saml:Issuer>{issuer}</saml:Issuer>"
        '<samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>'
        f'<saml:Assertion ID="{assertion_id}" Version="2.0" IssueInstant="{inst}">'
        f"<saml:Issuer>{issuer}</saml:Issuer>"
        "<saml:Subject>"
        f"<saml:NameID>{name_id}</saml:NameID>"
        '<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
        f'<saml:SubjectConfirmationData NotOnOrAfter="{noa}" Recipient="{acs_url}"{irt_attr}/>'
        "</saml:SubjectConfirmation>"
        "</saml:Subject>"
        f'<saml:Conditions NotBefore="{nb}" NotOnOrAfter="{noa}">'
        f"<saml:AudienceRestriction><saml:Audience>{sp_entity_id}</saml:Audience></saml:AudienceRestriction>"
        "</saml:Conditions>"
        "<saml:AttributeStatement>"
        f'<saml:Attribute Name="groups">{group_xml}</saml:Attribute>'
        f'<saml:Attribute Name="workspace_id"><saml:AttributeValue>{workspace_id}</saml:AttributeValue></saml:Attribute>'
        f'<saml:Attribute Name="email"><saml:AttributeValue>{name_id}</saml:AttributeValue></saml:Attribute>'
        "</saml:AttributeStatement>"
        "</saml:Assertion>"
        "</samlp:Response>"
    )


def test_wave17a_dynamic_routing_soft_budget_downgrade_shadow_mirror_cache_admin_and_trace_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1) Direct store validation (self-referential fallback/downgrade & bool sample_rate rejected)
    pol_store = GatewayRoutingPolicyStore(tmp_path / "rpol.sqlite")
    try:
        with pytest.raises(ValueError, match="self-referential"):
            pol_store.upsert_policy("ws-rt", fallback_chains={"m1": ["m1"]})
        with pytest.raises(ValueError, match="different target_model"):
            pol_store.upsert_policy("ws-rt", downgrade_model_map={"m1": "m1"})
        with pytest.raises(ValueError, match="sample_rate"):
            pol_store.upsert_policy("ws-rt", shadow_mirrors={"m1": {"target_model": "m2", "sample_rate": True}})
    finally:
        pol_store.close()

    from openprogram.runtime.agent_registry import manager
    import openprogram.runtime.conversation.turn_admission.owner_turn as owner_turn_mod
    import openprogram.state.store.session.conversation_work as conv_work_mod

    specs = {
        "main": manager.AgentSpec(id="main", name="Main", default=True, created_at=1.0),
        "main-mini": manager.AgentSpec(id="main-mini", name="Mini", default=False, created_at=2.0),
        "main-shadow": manager.AgentSpec(id="main-shadow", name="Shadow", default=False, created_at=3.0),
    }
    monkeypatch.setattr(manager, "list_ids", lambda: list(specs.keys()))
    monkeypatch.setattr(manager, "get", lambda agent_id: specs.get(agent_id))
    monkeypatch.setattr(manager, "get_default", lambda: specs["main"])

    executed_agents: list[str] = []

    async def _passthrough_run(conv_id, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def _fake_turn(session_id, agent_id, text, **kwargs):
        executed_agents.append(agent_id)
        on_done = kwargs.get("on_done")
        if callable(on_done):
            reply = "shadow verified answer" if agent_id == "main-shadow" else f"{agent_id} reply for {text}"
            on_done(
                SimpleNamespace(
                    final_text=reply,
                    error_message=None,
                    stop_reason="stop",
                    usage={"input_tokens": 500, "output_tokens": 200, "cost_usd": 0.01},
                )
            )
        return f"exec-{len(executed_agents)}"

    monkeypatch.setattr(conv_work_mod, "run_for_conversation", _passthrough_run)
    monkeypatch.setattr(owner_turn_mod, "start_owner_turn", _fake_turn)
    monkeypatch.setattr(_routes_openai, "_new_conversation", lambda agent_id, authority=None: f"sess-{agent_id}-{len(executed_agents)}")

    app = FastAPI()

    @app.post("/api/routing/_drain_shadows_test")
    async def _drain_shadows():
        pending = list(_routes_openai._SHADOW_TASKS)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return {"drained": len(pending)}

    _routes_openai.register(app)
    _routes_routing.register(app)
    _routes_analytics.register(app)

    keys = get_api_key_store()
    tok_rt_admin = keys.issue_key("rt-adm", role="admin", workspace_id="ws-rt")[0]
    tok_rt_mem = keys.issue_key("rt-mem", role="member", workspace_id="ws-rt")[0]
    tok_other_adm = keys.issue_key("rt-oth", role="admin", workspace_id="ws-other")[0]
    auth_st = _auth_state()
    with TestClient(OwnerAuthMiddleware(app, auth_state=auth_st), base_url="http://127.0.0.1:18100") as client:
        # 2) RBAC & workspace isolation on /api/routing/policy
        assert (
            client.put(
                "/api/routing/policy",
                headers={"Authorization": f"Bearer {tok_rt_mem}"},
                json={"workspace_id": "ws-rt", "downgrade_model_map": {"main": "main-mini"}},
            ).status_code
            == 403
        )
        assert (
            client.put(
                "/api/routing/policy",
                headers={"Authorization": f"Bearer {tok_other_adm}"},
                json={"workspace_id": "ws-rt", "downgrade_model_map": {"main": "main-mini"}},
            ).status_code
            == 403
        )
        put_pol = client.put(
            "/api/routing/policy",
            headers={"Authorization": f"Bearer {tok_rt_admin}"},
            json={
                "workspace_id": "ws-rt",
                "fallback_chains": {"main": ["main-mini"]},
                "hedged_models": {"main": {"backups": ["main-mini"], "hedge_delay_s": 0.5}},
                "shadow_mirrors": {"main-mini": {"target_model": "main-shadow", "sample_rate": 1.0}},
                "soft_budget_ratio": 0.80,
                "downgrade_model_map": {"main": "main-mini"},
            },
        )
        assert put_pol.status_code == 200 and put_pol.json()["policy"]["version"] == 1
        assert client.get("/api/routing/policy", headers={"Authorization": f"Bearer {tok_rt_admin}"}).json()["policy"]["downgrade_model_map"] == {"main": "main-mini"}

        # 3) Live /v1/chat/completions hits soft budget -> downgrades live turn to main-mini + spawns non-recursive shadow
        brk = get_spend_circuit_breaker()
        brk.set_caps(tenant_cap_usd=10.0)
        brk.record_spend(8.5, tenant_id="ws-rt")
        get_gateway_response_cache().set_enabled(True)

        r1 = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {tok_rt_admin}"},
            json={"model": "main", "messages": [{"role": "user", "content": "Compare architectures"}]},
        )
        assert r1.status_code == 200
        assert r1.headers.get("x-openprogram-budget-action") == "downgrade"
        assert r1.headers.get("x-openprogram-effective-model") == "main-mini"
        assert executed_agents[0] == "main-mini"

        drain_r = client.post("/api/routing/_drain_shadows_test", headers={"Authorization": f"Bearer {auth_st.token}"})
        assert drain_r.status_code == 200
        assert "main-shadow" in executed_agents

        sh_sum = client.get("/api/routing/shadow/summary", headers={"Authorization": f"Bearer {tok_rt_admin}"})
        assert sh_sum.status_code == 200
        assert sh_sum.json()["total"] >= 1 and sh_sum.json()["success_count"] >= 1
        assert sh_sum.json()["avg_diff_ratio"] is not None

        # X-OpenProgram-Shadow-Origin suppresses recursive shadow mirroring
        before_shadow_total = sh_sum.json()["total"]
        r_nested_shadow = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {tok_rt_admin}", "X-OpenProgram-Shadow-Origin": "main-mini"},
            json={"model": "main", "messages": [{"role": "user", "content": "No recursive shadow"}]},
        )
        assert r_nested_shadow.status_code == 200
        client.post("/api/routing/_drain_shadows_test", headers={"Authorization": f"Bearer {auth_st.token}"})
        assert client.get("/api/routing/shadow/summary", headers={"Authorization": f"Bearer {tok_rt_admin}"}).json()["total"] == before_shadow_total

        # 4) Cache stats + workspace invalidation
        cstats = client.get("/api/routing/cache/stats", headers={"Authorization": f"Bearer {tok_rt_admin}"})
        assert cstats.status_code == 200 and cstats.json()["enabled"] is True
        assert cstats.json()["misses"] >= 1
        cinv = client.post(
            "/api/routing/cache/invalidate",
            headers={"Authorization": f"Bearer {tok_rt_admin}"},
            json={"workspace_id": "ws-rt"},
        )
        assert cinv.status_code == 200 and cinv.json()["removed"] >= 1
        r_after_inv = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {tok_rt_admin}", "X-OpenProgram-Shadow-Origin": "1"},
            json={"model": "main", "messages": [{"role": "user", "content": "Compare architectures"}]},
        )
        assert r_after_inv.status_code == 200 and r_after_inv.headers.get("x-openprogram-cache") == "MISS"

        # 5) Trace replay (dry-run, live replay + cross-workspace 404 anti-oracle)
        prm = get_prompt_rollout_manager()
        prm.register_template("main-mini", 2, "Replay Guard Prompt", workspace_id="ws-rt", mode="append")
        _install_prompt_rollout_port(prm)
        tr = get_trace_analytics_store().record_trace(
            workspace_id="ws-rt",
            model="main",
            metadata={"input_preview": "Replay hello", "output_preview": "main-mini reply for Replay hello"},
        )
        tr_id = tr["trace_id"]

        # Cross-workspace caller cannot probe or replay ws-rt trace
        assert (
            client.post(
                f"/api/analytics/traces/{tr_id}/replay",
                headers={"Authorization": f"Bearer {tok_other_adm}"},
                json={"dry_run": True},
            ).status_code
            == 404
        )
        dry_r = client.post(
            f"/api/analytics/traces/{tr_id}/replay",
            headers={"Authorization": f"Bearer {tok_rt_admin}"},
            json={"dry_run": True, "prompt_name": "main-mini", "prompt_version": 2},
        )
        assert dry_r.status_code == 200 and dry_r.json()["dry_run"] is True
        assert dry_r.json()["template"]["template_body"] == "Replay Guard Prompt"

        live_r = client.post(
            f"/api/analytics/traces/{tr_id}/replay",
            headers={"Authorization": f"Bearer {tok_rt_admin}"},
            json={"dry_run": False, "model": "main-mini", "prompt_name": "main-mini", "prompt_version": 2},
        )
        assert live_r.status_code == 200 and live_r.json()["ok"] is True
        assert live_r.json()["replay_model"] == "main-mini"
        assert live_r.json()["diff_ratio"] == 1.0
        assert any(e.action == "trace.replayed" for e in get_audit_chain_store().query(category="analytics"))


def test_wave17a_k8s_live_and_deep_ready_probes(monkeypatch: pytest.MonkeyPatch):
    app = FastAPI()
    _routes_system.register(app)
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    live_r = client.get("/healthz/live")
    assert live_r.status_code == 200 and live_r.json()["status"] == "alive"
    assert live_r.headers.get("cache-control") == "no-store"

    for ep in ("/healthz/ready", "/readyz"):
        ready_r = client.get(ep)
        assert ready_r.status_code == 200 and ready_r.json()["status"] == "ready"
        assert ready_r.json()["checks"]["relational_db"] is True
        assert ready_r.json()["checks"]["state_backend"] is True

    # Relational DB outage -> 503 on readiness without leaking internal error/DSN, while /healthz/live stays 200
    org_store = get_org_hierarchy_store()
    monkeypatch.setattr(
        org_store,
        "_conn",
        SimpleNamespace(execute=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("secret://dsn:pwd@db"))),
    )
    fail_ready = client.get("/healthz/ready")
    assert fail_ready.status_code == 503
    assert fail_ready.json()["checks"]["relational_db"] is False
    assert "secret://" not in fail_ready.text
    assert client.get("/healthz/live").status_code == 200

    # State backend outage -> 503
    monkeypatch.undo()
    adapter = get_state_backend_adapter()
    monkeypatch.setattr(adapter, "get", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("redis-down")))
    fail_kv = client.get("/readyz")
    assert fail_kv.status_code == 503 and fail_kv.json()["checks"]["state_backend"] is False

    # Drain state -> 503 status == draining
    monkeypatch.undo()
    drain = _routes_system.get_drain_state()
    drain.begin_drain()
    try:
        dr_r = client.get("/healthz/ready")
        assert dr_r.status_code == 503 and dr_r.json()["status"] == "draining"
    finally:
        drain.reset()


def test_wave17a_dynamic_tenant_quotas_live_rate_limiter_spend_breaker_and_cross_worker_kv():
    app = FastAPI()
    _routes_quotas.register(app)
    keys = get_api_key_store()
    tok_q_adm = keys.issue_key("q-adm", role="admin", workspace_id="ws-q1")[0]
    tok_other = keys.issue_key("q-oth", role="admin", workspace_id="ws-q2")[0]
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    # Cross-workspace scoped key cannot touch ws-q1
    assert (
        client.put(
            "/api/identity/quotas/ws-q1",
            headers={"Authorization": f"Bearer {tok_other}"},
            json={"rpm": 2, "burst": 2},
        ).status_code
        == 403
    )

    # Admin updates ws-q1 dynamic quota
    put_q = client.put(
        "/api/identity/quotas/ws-q1",
        headers={"Authorization": f"Bearer {tok_q_adm}"},
        json={
            "rpm": 2,
            "burst": 2,
            "max_concurrent": 4,
            "tpm": 500,
            "spend_cap_usd": 5.0,
            "soft_budget_ratio": 0.70,
        },
    )
    assert put_q.status_code == 200 and put_q.json()["quota"]["rpm"] == 2

    # Active rate limiter enforces burst=2 immediately
    lim = get_default_rate_limiter()
    assert lim.acquire("ws-q1").allowed is True
    assert lim.acquire("ws-q1").allowed is True
    blocked = lim.acquire("ws-q1")
    assert blocked.allowed is False and blocked.reason == "rpm_exceeded"

    # Simulated Worker B sharing SQLite + KV picks up persisted quota dynamically
    worker_b_limiter = TenantRateLimiter(default_policy=TenantQuotaPolicy(rpm=100, burst=100))
    worker_b_limiter.sync_from_quota_store(force=True)
    assert worker_b_limiter.acquire("ws-q1").allowed is True
    assert worker_b_limiter.acquire("ws-q1").allowed is True
    assert worker_b_limiter.acquire("ws-q1").allowed is False

    # SpendCircuitBreaker picks up persisted spend_cap_usd=5.0 & soft_budget_ratio=0.70
    brk = SpendCircuitBreaker()
    brk.record_spend(3.8, tenant_id="ws-q1")
    assert brk.evaluate_budget_action(tenant_id="ws-q1", model="gpt-5")["action"] == "warn"
    brk.record_spend(1.5, tenant_id="ws-q1")
    assert brk.evaluate_budget_action(tenant_id="ws-q1", model="gpt-5")["action"] == "block"

    get_q = client.get("/api/identity/quotas/ws-q1", headers={"Authorization": f"Bearer {tok_q_adm}"})
    assert get_q.status_code == 200 and get_q.json()["quota"]["spend_cap_usd"] == 5.0

    del_q = client.delete("/api/identity/quotas/ws-q1", headers={"Authorization": f"Bearer {tok_q_adm}"})
    assert del_q.status_code == 200 and del_q.json()["deleted"] is True
    aud_actions = [e.action for e in get_audit_chain_store().query(category="quota")]
    assert "quota.updated" in aud_actions and "quota.deleted" in aud_actions


def test_wave17a_api_key_grace_rotation_security_and_expiry_bounds():
    app = FastAPI()
    _routes_api_keys.register(app)

    @app.get("/api/analytics/_ping")
    async def _ping():
        return {"ok": True}

    keys = get_api_key_store()
    t_now = time.time()
    tok_mgr = keys.issue_key("mgr", role="admin", workspace_id="ws-k1")[0]
    tok_other = keys.issue_key("oth", role="admin", workspace_id="ws-k2")[0]
    tok_limited_mgr = keys.issue_key(
        "lim-mgr",
        role="member",
        scopes=("keys:manage", "chat:read"),
        workspace_id="ws-k1",
    )[0]
    tok_old, rec_old = keys.issue_key(
        "svc-a",
        role="member",
        scopes=("chat:read", "analytics:read"),
        workspace_id="ws-k1",
        ttl_seconds=200.0,
    )
    tok_owner_key, rec_owner_key = keys.issue_key("ow-k", role="owner", workspace_id="ws-k1")
    auth_st = _auth_state()
    client = TestClient(OwnerAuthMiddleware(app, auth_state=auth_st), base_url="http://127.0.0.1:18100")

    # Security boundaries: cross-workspace, owner key, and scope-escalation denied (403)
    assert (
        client.post(
            f"/api/auth/keys/{rec_old.key_id}/rotate",
            headers={"Authorization": f"Bearer {tok_other}"},
            json={"grace_seconds": 60},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/auth/keys/{rec_owner_key.key_id}/rotate",
            headers={"Authorization": f"Bearer {tok_mgr}"},
            json={"grace_seconds": 60},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/auth/keys/{rec_old.key_id}/rotate",
            headers={"Authorization": f"Bearer {tok_limited_mgr}"},
            json={"grace_seconds": 60},
        ).status_code
        == 403
    )

    # Rotate svc-a with 60s grace window -> both keys authenticate concurrently
    rot = client.post(
        f"/api/auth/keys/{rec_old.key_id}/rotate",
        headers={"Authorization": f"Bearer {tok_mgr}"},
        json={"grace_seconds": 60, "name": "svc-a-v2"},
    )
    assert rot.status_code == 201
    tok_new = rot.json()["key"]
    new_kid = rot.json()["record"]["key_id"]
    assert tok_new.startswith("opk_") and tok_new != tok_old
    assert keys.authenticate(tok_old, now=t_now + 10.0) is not None
    assert keys.authenticate(tok_new, now=t_now + 10.0) is not None
    assert keys.authenticate(tok_old, now=t_now + 120.0) is None
    assert keys.authenticate(tok_new, now=t_now + 120.0) is not None

    # Rotating short-TTL key with large grace never extends expiry beyond original deadline
    tok_short, rec_short = keys.issue_key("short", role="member", workspace_id="ws-k1", ttl_seconds=30.0)
    assert rec_short.expires_at is not None
    _, _, upd_short = keys.rotate_key(rec_short.key_id, grace_seconds=3600.0)  # type: ignore[misc]
    assert upd_short.expires_at is not None and upd_short.expires_at <= rec_short.expires_at + 1.0
    assert tok_short.startswith("opk_")

    # grace_seconds=0 revokes immediately, and rotating revoked key returns 400
    rot0 = client.post(
        f"/api/auth/keys/{new_kid}/rotate",
        headers={"Authorization": f"Bearer {tok_mgr}"},
        json={"grace_seconds": 0},
    )
    assert rot0.status_code == 201 and rot0.json()["previous_record"]["revoked_at"] is not None
    assert keys.authenticate(tok_new) is None
    assert (
        client.post(
            f"/api/auth/keys/{new_kid}/rotate",
            headers={"Authorization": f"Bearer {tok_mgr}"},
            json={"grace_seconds": 30},
        ).status_code
        == 400
    )
    assert any(e.action == "api_key.rotated" for e in get_audit_chain_store().query(category="auth"))


def test_wave17a_oidc_saml_scim_groups_federation_and_abac_enforcement():
    # 1) Create SCIM user + group in OrgHierarchyStore, in the org the tokens below name
    # (each org has its own SCIM directory)
    oh = get_org_hierarchy_store()
    oh.create_org("org-fed", name="Fed Org")
    oh.create_workspace("ws-fed", org_id="org-fed", name="WS Fed")
    scim_u = oh.create_scim_user(
        "u-alice",
        "alice@acme.test",
        display_name="Alice",
        email="alice@acme.test",
        external_id="alice-sub",
        org_id="org-fed",
    )
    oh.create_scim_group(
        "platform-sre", display_name="Platform SRE", role="admin", member_ids=[scim_u.user_id], org_id="org-fed"
    )

    # 2) OIDC RS256 JWT merges token groups + SCIM groups into authority["groups"]
    priv, jwks = _generate_rsa_jwk("kid-fed")
    verifier = OIDCVerifier(
        OIDCConfig(
            issuer="https://idp.wave17a.test",
            audience="openprogram",
            jwks_data=jwks,
            role_map={"sec-ops": "member"},
        )
    )
    now = int(time.time())
    oidc_jwt = jwt.encode(
        {
            "iss": "https://idp.wave17a.test",
            "aud": "openprogram",
            "sub": "alice-sub",
            "email": "alice@acme.test",
            "groups": ["sec-ops"],
            "workspace_id": "ws-fed",
            "org_id": "org-fed",
            "exp": now + 300,
            "iat": now,
        },
        priv,
        algorithm="RS256",
        headers={"kid": "kid-fed"},
    )
    oidc_auth = verifier.verify_jwt(oidc_jwt)
    assert set(oidc_auth["groups"]) >= {"sec-ops", "Platform SRE", "platform-sre"}

    # 3) SAML signed Assertion merges assertion groups + SCIM groups and survives mint/verify session token
    cert_pem, key_pem = _generate_rsa_cert_and_key()
    sp = SAMLServiceProvider()
    cfg = SAMLConfig(
        org_id="org-fed",
        idp_entity_id="https://saml.wave17a.test/idp",
        idp_sso_url="https://saml.wave17a.test/sso",
        sp_entity_id="https://app.openprogram.test/sp/org-fed",
        acs_url="https://app.openprogram.test/api/auth/saml/org-fed/acs",
        idp_certificate_pem=cert_pem,
        role_map={"release-eng": "member"},
        allow_unsolicited=True,
    )
    xml = _build_saml_response_xml(
        response_id="resp-fed-1",
        assertion_id="assert-fed-1",
        in_response_to="",
        issuer=cfg.idp_entity_id,
        sp_entity_id=cfg.sp_entity_id,
        acs_url=cfg.acs_url,
        name_id="alice@acme.test",
        groups=["release-eng"],
        workspace_id="ws-fed",
    )
    signed_xml = sign_saml_xml(xml, reference_id="assert-fed-1", private_key_pem=key_pem)
    saml_auth = sp.verify_response(cfg, base64.b64encode(signed_xml.encode("utf-8")).decode("ascii"))
    assert set(saml_auth["groups"]) >= {"release-eng", "Platform SRE", "platform-sre"}
    sess_tok = sp.mint_session_token(saml_auth)
    roundtrip = sp.verify_session_token(sess_tok)
    assert roundtrip is not None and set(roundtrip["groups"]) >= {"release-eng", "Platform SRE"}

    # 4) ABAC set operators (contains, not_contains, intersects, subset_of) + live route & permission_decision enforcement
    eng = get_abac_policy_engine()
    eng.upsert_policy(
        workspace_id="ws-fed",
        name="deny-non-release-workflow",
        effect="deny",
        conditions={
            "action": {"eq": "workflow:run"},
            "actor.groups": {"not_contains": "release-eng"},
        },
        reason="release-eng group required",
    )
    eng.upsert_policy(
        workspace_id="ws-fed",
        name="deny-restricted-tool-sre",
        effect="deny",
        conditions={
            "action": {"eq": "tool:execute"},
            "resource.tool": {"eq": "deploy_prod"},
            "actor.groups": {"intersects": ["sec-ops", "Platform SRE"]},
        },
        reason="sre group blocked in sandbox",
    )
    assert (
        eng.evaluate(actor={"workspace_id": "ws-fed", "groups": ["sec-ops"]}, action="workflow:run").effect
        == "deny"
    )
    assert (
        eng.evaluate(actor={"workspace_id": "ws-fed", "groups": ["release-eng"]}, action="workflow:run").effect
        == "abstain"
    )
    # Strict bool vs int safety in contains/intersects
    eng.upsert_policy(
        workspace_id="ws-fed",
        name="int-group-test",
        effect="deny",
        conditions={"action": {"eq": "sandbox:create"}, "resource.flags": {"contains": 1}},
    )
    assert eng.evaluate(actor={"workspace_id": "ws-fed"}, action="sandbox:create", resource={"flags": [True]}).effect == "abstain"
    assert eng.evaluate(actor={"workspace_id": "ws-fed"}, action="sandbox:create", resource={"flags": [1]}).effect == "deny"

    # permission_decision propagates groups from req.authority
    fake_req = SimpleNamespace(
        session_id="s-fed",
        source="user",
        permission_mode="bypass",
        permission_rules=(),
        authority_tier="owner",
        authority=oidc_auth,
    )
    dec = perm_policy.permission_decision(SimpleNamespace(name="deploy_prod"), fake_req, {})
    assert dec.outcome == "deny"

    # Live FastAPI /api/workflows/{id}/run honors SAML opsaml_ groups via ABAC
    wf_app = FastAPI()
    _routes_workflows.register(wf_app)
    _routes_sandboxes.register(wf_app)
    _routes_policies.register(wf_app)
    get_workflow_engine().registry.register(
        WorkflowDefinition(
            name="fed_wf",
            steps_factory=lambda _inp: [StepDefinition(name="s1", fn=lambda _ctx: {"ok": True})],
        )
    )
    # Attach SAML SP singleton keyring & run workflow with OIDC (lacks release-eng -> 403)
    async def _oidc_mw(scope, receive, send):
        if scope.get("type") == "http":
            scope.setdefault("state", {})["authority"] = oidc_auth
        await wf_app(scope, receive, send)

    wf_client = TestClient(_oidc_mw, base_url="http://127.0.0.1:18100")
    denied_wf = wf_client.post("/api/workflows/fed_wf/run", json={"input_data": {}})
    assert denied_wf.status_code == 403 and denied_wf.json()["error"] == "abac_policy_denied"
