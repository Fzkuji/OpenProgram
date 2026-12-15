"""Regression tests for all Wave 11F security, isolation, wiring, and contract fixes."""
from __future__ import annotations

import asyncio
import datetime as dt
import math
from pathlib import Path
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
import jwt
import pytest
from starlette.testclient import TestClient

from openprogram.host.backend.docker import DockerBackend
from openprogram.host.backend.remote_sandbox import _evaluate_sandbox_url
from openprogram.host.sandbox.network_policy import public_addresses
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.server.oidc import (
    OIDCConfig,
    OIDCVerifier,
    configure_oidc_verifier,
    reset_oidc_verifier,
)
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.replay_buffer import BroadcastTopicIndex
from openprogram.interfaces.server.routes.execution import approvals as approvals_routes
from openprogram.interfaces.server.routes.execution import events_stream as sse_routes
from openprogram.interfaces.server.routes.identity import api_keys as api_keys_routes
from openprogram.interfaces.server.routes.identity import audit as audit_routes
from openprogram.interfaces.server.routes.identity import compliance as compliance_routes
from openprogram.interfaces.server.routes.identity import orgs as orgs_routes
from openprogram.interfaces.server.routes.identity import secrets as secrets_routes
from openprogram.interfaces.server.routes.settings import analytics as analytics_routes
from openprogram.interfaces.server.routes.settings import system as system_routes
import openprogram.interfaces.server.server  # noqa: F401 - break circular import before server_runtime
from openprogram.interfaces.server.server_runtime.broadcasts import _ws_allows_broadcast
from openprogram.models.providers.failures.failover import failover_stream_fn
from openprogram.models.providers.streaming.routing import (
    get_adaptive_model_router,
    reset_adaptive_model_router,
)
from openprogram.operations.compliance import ComplianceEvidenceBuilder, verify_evidence_bundle
from openprogram.operations.telemetry.trace_store import (
    get_trace_analytics_store,
    reset_trace_analytics_store,
)
from openprogram.runtime.agent.loop.tool_cache import SessionToolResultCache
from openprogram.runtime.events.webhooks import _default_post
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.waits import DurableWaitStore
from openprogram.runtime.permissions.approvals.escalation import (
    ApprovalEscalationRouter,
    reset_approval_escalation_router,
)
from openprogram.state.audit_chain import get_audit_chain_store, reset_audit_chain_store
from openprogram.state.code_index import RepoCodeIndex
from openprogram.state.org_hierarchy import get_org_hierarchy_store, reset_org_hierarchy_store


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path))
    reset_oidc_verifier()
    reset_api_key_store()
    reset_audit_chain_store()
    reset_org_hierarchy_store()
    reset_trace_analytics_store()
    reset_approval_escalation_router()
    reset_adaptive_model_router()
    yield
    reset_oidc_verifier()
    reset_api_key_store()
    reset_audit_chain_store()
    reset_org_hierarchy_store()
    reset_trace_analytics_store()
    reset_approval_escalation_router()
    reset_adaptive_model_router()


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


def _mint_oidc_token(
    *,
    issuer: str = "https://issuer.example",
    audience: str = "openprogram",
    sub: str = "oidc_user",
    role: str = "admin",
    workspace_id: str | None = "ws_a",
    org_id: str | None = "org_a",
) -> tuple[str, dict]:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_jwk = jwt.algorithms.RSAAlgorithm.to_jwk(priv.public_key(), as_dict=True)
    pub_jwk["kid"] = "k1"
    pub_jwk["use"] = "sig"
    pub_jwk["alg"] = "RS256"
    now = dt.datetime.now(dt.timezone.utc)
    claims = {
        "iss": issuer,
        "aud": audience,
        "sub": sub,
        "role": role,
        "iat": now,
        "exp": now + dt.timedelta(minutes=10),
    }
    if workspace_id is not None:
        claims["workspace_id"] = workspace_id
    if org_id is not None:
        claims["org_id"] = org_id
    tok = jwt.encode(claims, priv, algorithm="RS256", headers={"kid": "k1"})
    return tok, {"keys": [pub_jwk]}


# ---------------------------------------------------------------------------
# P0: OIDC escalation, SSE/WS/Audit filters & cross-tenant IDOR
# ---------------------------------------------------------------------------


def test_p0_oidc_cannot_escalate_or_cross_tenant_bypass():
    tok, jwks = _mint_oidc_token(role="admin", workspace_id="ws_a", org_id="org_a")
    configure_oidc_verifier(
        OIDCConfig(issuer="https://issuer.example", audience="openprogram", jwks_data=jwks)
    )

    state = _auth_state()
    app = FastAPI()
    api_keys_routes.register(app)
    audit_routes.register(app)
    compliance_routes.register(app)
    analytics_routes.register(app)
    orgs_routes.register(app)
    secrets_routes.register(app)
    system_routes.register(app)

    org_store = get_org_hierarchy_store()
    org_store.create_org("org_a", "Org A")
    org_store.create_org("org_b", "Org B")
    org_store.create_workspace("ws_a", "org_a", "WS A")
    org_store.create_workspace("ws_b", "org_b", "WS B")
    org_store.create_project("proj_b", "ws_b", "Proj B")

    get_trace_analytics_store().record_trace(trace_id="tr_b", workspace_id="ws_b", model="m")
    get_audit_chain_store().set_retention_lock("ws_b", retain_until=9999999999.0, now=100.0)

    with TestClient(OwnerAuthMiddleware(app, auth_state=state), base_url="http://127.0.0.1:18100") as client:
        oidc_hdrs = {"Authorization": f"Bearer {tok}"}

        # 1. OIDC admin cannot mint owner / wildcard API key
        mint = client.post(
            "/api/auth/keys",
            headers=oidc_hdrs,
            json={"name": "esc", "role": "owner", "scopes": ["*"]},
        )
        assert mint.status_code == 403

        # 2. OIDC workspace-scoped key cannot verify global audit chain
        assert client.get("/api/audit/verify", headers=oidc_hdrs).status_code == 403

        # 3. Cross-tenant secrets blocked for foreign project/org
        sec_proj = client.post(
            "/api/secrets",
            headers=oidc_hdrs,
            json={"scope_type": "project", "scope_id": "proj_b", "name": "K", "value": "V"},
        )
        assert sec_proj.status_code == 403
        sec_org = client.get("/api/secrets?scope_type=org&scope_id=org_b", headers=oidc_hdrs)
        assert sec_org.status_code == 403

        # 4. Cross-tenant org/workspace creation blocked & workspace-only token blocked from SCIM
        assert client.post("/api/orgs", headers=oidc_hdrs, json={"org_id": "org_c", "name": "C"}).status_code == 403
        assert client.get("/api/orgs/org_b/workspaces", headers=oidc_hdrs).status_code == 403
        ws_only_key, _ = get_api_key_store().issue_key(
            name="ws-only-admin", principal_id="u_ws_a", workspace_id="ws_a", role="admin"
        )
        assert client.get("/api/scim/v2/Users", headers={"Authorization": f"Bearer {ws_only_key}"}).status_code == 403

        # 5. Cross-tenant analytics blocked / filtered
        assert client.get("/api/analytics/traces/tr_b", headers=oidc_hdrs).status_code == 403
        traces_a = client.get("/api/analytics/traces", headers=oidc_hdrs).json()["traces"]
        assert all(t["workspace_id"] == "ws_a" for t in traces_a)

        # 6. Cross-tenant compliance retention & evidence blocked
        assert client.get("/api/compliance/evidence?workspace_id=ws_b", headers=oidc_hdrs).status_code == 403
        assert client.post(
            "/api/compliance/retention",
            headers=oidc_hdrs,
            json={"workspace_id": "ws_b", "retain_until": 9999999999.0},
        ).status_code == 403
        locks_a = client.get("/api/compliance/retention", headers=oidc_hdrs).json()["retention_locks"]
        assert all(lk["workspace_id"] == "ws_a" for lk in locks_a)

        # 7. SSE filter & WS filter apply to OIDC speaker_kind too
        oidc_state = {"authority": {"speaker_kind": "oidc", "workspace_id": "ws_a", "scopes": ["events:read"]}}
        assert sse_routes._sse_workspace_filter(oidc_state) == "ws_a"
        fake_ws = SimpleNamespace(scope={"state": oidc_state})
        assert _ws_allows_broadcast(fake_ws, {}, "s1", workspace_id="ws_b") is False
        assert _ws_allows_broadcast(fake_ws, {}, "s1", workspace_id="ws_a") is True

        # 8. Duplicate x-api-key header on /v1 returns 401 cleanly (not 500)
        dup_resp = client.get("/v1/models", headers=[("x-api-key", "a"), ("x-api-key", "b")])
        assert dup_resp.status_code == 401

        # 9. Paired actor without read:* cannot read OpenAPI/contract bundles (P2)
        paired_key, _ = get_api_key_store().issue_key(name="paired", principal_id="p1", role="paired")
        assert client.get("/api/system/contracts/openapi", headers={"Authorization": f"Bearer {paired_key}"}).status_code == 403


def test_p0_approvals_cross_tenant_idor(monkeypatch, tmp_path):
    store = ExecutionStore(tmp_path / "exec.db")
    store.create_revision(manifest={"workflow": "w"}, revision_id="rev_1")
    ex = store.create_execution(session_id="sess_ws_b", revision_id="rev_1")
    attempts = AttemptStore(store)
    att, ex = attempts.lease(ex.execution_id, expected_version=ex.status_version, owner_id="o1")
    att, ex = attempts.activate(att.attempt_id, generation=att.generation, expected_execution_version=ex.status_version)
    wait = DurableWaitStore(store).open_wait(
        execution_id=ex.execution_id,
        attempt_id=att.attempt_id,
        generation=att.generation,
        kind="approval",
        request={"prompt": "Allow?", "workspace_id": "ws_b"},
        policy_snapshot={"version": 1, "kind": "approval", "mode": "live", "producer_id": "p1", "allowed_scopes": ["once"]},
        expires_at=9999999999.0,
    )
    import openprogram.runtime.execution as exec_pkg

    monkeypatch.setattr(exec_pkg, "default_store", lambda: store)

    key_a, _ = get_api_key_store().issue_key(
        name="a", principal_id="u_a", workspace_id="ws_a", role="admin"
    )
    app = FastAPI()
    approvals_routes.register(app)
    with TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100") as client:
        hdrs_a = {"Authorization": f"Bearer {key_a}"}
        pending = client.get("/api/approvals/pending", headers=hdrs_a).json()["approvals"]
        assert pending == []
        assert (
            client.post(f"/api/approvals/{wait.wait_id}/decide", headers=hdrs_a, json={"decision": "approve"}).status_code
            == 403
        )
        assert client.post(f"/api/approvals/{wait.wait_id}/tokens", headers=hdrs_a, json={}).status_code == 403


# ---------------------------------------------------------------------------
# P0: Docker Warm Pool key + RemoteSandbox metadata SSRF + network_policy
# ---------------------------------------------------------------------------


def test_p0_docker_warm_pool_key_and_ssrf_guards(monkeypatch):
    b1 = DockerBackend(image="py:3.12", org_id="org1", workspace_id="ws1", project_id="p1", use_warm_pool=True)
    b2 = DockerBackend(image="py:3.12", org_id="org2", workspace_id="ws1", project_id="p1", use_warm_pool=True)
    b3 = DockerBackend(image="py:3.12", org_id="org1", workspace_id="ws1", project_id="p2", use_warm_pool=True)
    assert len({b1.warm_pool_profile_key, b2.warm_pool_profile_key, b3.warm_pool_profile_key}) == 3

    # RemoteSandbox: even with allow_private=True, DNS resolving to 169.254.169.254 is blocked!
    import openprogram.host.backend.remote_sandbox as rs_mod

    monkeypatch.setattr(rs_mod, "resolve_all", lambda host, port: ["169.254.169.254"])
    with pytest.raises(ValueError, match="metadata/link-local"):
        _evaluate_sandbox_url("http://evil-rebind.internal:8080/run", allow_private=True)

    # network_policy.public_addresses blocks IPv4-mapped loopback & CGNAT
    with pytest.raises(PermissionError):
        public_addresses([(2, 1, 6, "", ("::ffff:127.0.0.1", 443))])
    with pytest.raises(PermissionError):
        public_addresses([(2, 1, 6, "", ("100.64.0.1", 443))])


# ---------------------------------------------------------------------------
# P1: JWKS fetch, Escalation audit, Compliance org count/alg/NaN, SDK integration, BroadcastTopicIndex, ToolCache, Webhooks
# ---------------------------------------------------------------------------


def test_p1_oidc_jwks_fetch_and_escalation_audit_and_compliance(monkeypatch, tmp_path):
    # OIDC remote JWKS uses valid URLTrustClass & 3-arg evaluate_url signature
    import openprogram.interfaces.server.oidc as oidc_mod

    seen = {}

    def _fake_eval(consumer, method, url, **kw):
        seen.update({"consumer": consumer, "method": method, "url": url, "schemes": kw.get("allowed_schemes")})
        raise oidc_mod.URLPolicyError("blocked_by_test", url)

    monkeypatch.setattr(oidc_mod, "evaluate_url", _fake_eval)
    v = OIDCVerifier(OIDCConfig(issuer="https://iss", audience="aud", jwks_url="https://iss/.well-known/jwks.json"))
    with pytest.raises(oidc_mod.OIDCVerificationError):
        v._fetch_jwks()
    assert seen["consumer"] == "oidc.jwks" and seen["method"] == "GET" and seen["schemes"] == frozenset({"https"})

    # Escalation writes verifiable entry into AuditChainStore
    exec_store = ExecutionStore(tmp_path / "ex2.db")
    exec_store.create_revision(manifest={"workflow": "w"}, revision_id="r1")
    ex = exec_store.create_execution(session_id="s_aud", revision_id="r1")
    attempts = AttemptStore(exec_store)
    att, ex = attempts.lease(ex.execution_id, expected_version=ex.status_version, owner_id="o1")
    att, ex = attempts.activate(att.attempt_id, generation=att.generation, expected_execution_version=ex.status_version)
    w = DurableWaitStore(exec_store).open_wait(
        execution_id=ex.execution_id,
        attempt_id=att.attempt_id,
        generation=att.generation,
        kind="approval",
        request={"prompt": "OK?"},
        policy_snapshot={"version": 1, "kind": "approval", "mode": "live", "producer_id": "p1", "allowed_scopes": ["once"]},
        expires_at=9999999999.0,
    )
    esc = ApprovalEscalationRouter(db_path=tmp_path / "esc2.db", signing_secret=b"x" * 32)
    try:
        esc.resolve_durable_wait(w.wait_id, decision="approve", scope="once", store=exec_store)
    finally:
        esc.close()
    chain = get_audit_chain_store()
    assert chain.verify_chain().valid is True
    assert any(e.action == "approval.decided" for e in chain.query(category="approval"))

    # Compliance counts 'organizations', verifies alg/key_id, and rejects NaN/bool retention
    get_org_hierarchy_store().create_org("org_real", "Real Org")
    bundle = ComplianceEvidenceBuilder(state_dir=tmp_path).build_bundle()
    assert bundle["evidence"]["access_control"]["hierarchy"]["organizations"] == 1
    assert verify_evidence_bundle(bundle, state_dir=tmp_path)["valid"] is True
    bad_alg = {**bundle, "signature": {**bundle["signature"], "alg": "none"}}
    assert verify_evidence_bundle(bad_alg, state_dir=tmp_path)["valid"] is False
    bad_kid = {**bundle, "signature": {**bundle["signature"], "key_id": "wrong"}}
    assert verify_evidence_bundle(bad_kid, state_dir=tmp_path)["valid"] is False

    with pytest.raises(ValueError, match="finite number"):
        chain.set_retention_lock("ws_nan", retain_until=float("nan"))
    with pytest.raises(ValueError, match="finite number"):
        chain.set_retention_lock("ws_bool", retain_until=True)  # type: ignore[arg-type]


def test_p1_sdk_integration_against_real_routes():
    app = FastAPI()
    orgs_routes.register(app)
    secrets_routes.register(app)
    state = _auth_state()
    with TestClient(OwnerAuthMiddleware(app, auth_state=state), base_url="http://127.0.0.1:18100") as tc:

        class _LiveTCConn:
            async def http(self, method: str, path: str, body=None, **_kw):
                resp = tc.request(method, path, headers={"Authorization": f"Bearer {state.token}"}, json=body)
                assert resp.status_code < 400, f"{method} {path} -> {resp.status_code}: {resp.text}"
                return resp.json()

            async def close(self):
                return None

        async def _run():
            sdk = AsyncOpenProgram(url="http://127.0.0.1:18100")
            sdk._connection = _LiveTCConn()
            org_res = await sdk.orgs.create("o_live", "Org Live")
            assert org_res["org"]["org_id"] == "o_live"
            ws_res = await sdk.workspaces.create("o_live", "w_live", "WS Live")
            assert ws_res["workspace"]["workspace_id"] == "w_live"
            assert any(w["workspace_id"] == "w_live" for w in await sdk.workspaces.list("o_live"))
            await sdk.secrets.set("TOK", "VAL", scope_type="workspace", scope_id="w_live")
            del_res = await sdk.secrets.delete("TOK", scope_type="workspace", scope_id="w_live")
            assert del_res.get("ok") is True

        asyncio.run(_run())


def test_p1_p2_topic_index_tool_cache_webhook_failover_and_scim(monkeypatch, tmp_path):
    # BroadcastTopicIndex fixes: global broadcast, empty subscription not wildcard, stale filtering
    idx = BroadcastTopicIndex()
    ws1 = SimpleNamespace(id=1)
    ws_empty = SimpleNamespace(id=2)
    ws_stale = SimpleNamespace(id=3)
    idx.register(ws1, {"s1"})
    idx.register(ws_empty, frozenset())
    idx.register(ws_stale, {"s1"})
    live = [ws1, ws_empty]
    assert idx.candidates(live, None) == live
    assert idx.candidates(live, "s1") == [ws1]
    assert idx.candidates(live, "s_other") == []

    # Tool cache invalidates for custom non-parallel-safe tool
    c = SessionToolResultCache()
    c.put("s1", "read", {"path": str(tmp_path / "a.txt")}, "cached")
    assert c.get("s1", "read", {"path": str(tmp_path / "a.txt")}) == "cached"
    assert c.invalidate_for_tool_call("s1", "custom_mcp_writer", {}, force=True) == 1
    assert c.get("s1", "read", {"path": str(tmp_path / "a.txt")}) is None
    assert c.get(None, "read", {}) is None

    # Webhook _default_post uses 3-arg evaluate_url signature
    import openprogram.runtime.events.webhooks as wh_mod

    called = {}

    def _wh_eval(consumer, method, url, **kw):
        called.update({"consumer": consumer, "method": method, "url": url})
        raise wh_mod.URLPolicyError("stop", url)

    monkeypatch.setattr(wh_mod, "evaluate_url", _wh_eval)
    code, err = _default_post("https://example.com/hook", {}, b"{}")
    assert code == 0 and "stop" in (err or "")
    assert called == {"consumer": "runtime.webhooks.outbound", "method": "POST", "url": "https://example.com/hook"}

    # failover_stream_fn with empty fallbacks still records router telemetry
    wrapped = failover_stream_fn(lambda m, c, o: "ok", [])
    model = SimpleNamespace(provider="openai", id="gpt-4o-mini")
    assert wrapped(model, {}, {}) == "ok"
    snap = get_adaptive_model_router().snapshot()
    assert len(snap) == 1 and snap[0]["model_id"] == "gpt-4o-mini"

    # OrgHierarchy validates SCIM group role and project/workspace consistency
    hier = get_org_hierarchy_store()
    hier.create_org("o1", "O1")
    hier.create_workspace("w1", "o1", "W1")
    hier.create_workspace("w2", "o1", "W2")
    hier.create_project("p1", "w1", "P1")
    with pytest.raises(ValueError, match="unsupported role"):
        hier.create_scim_group("g1", "Bad", role="superroot")
    with pytest.raises(ValueError, match="belongs to workspace"):
        hier.resolve_policy(workspace_id="w2", project_id="p1")

    # CodeIndex unique stems exclude colliding/init filenames
    (tmp_path / "pkg_a").mkdir()
    (tmp_path / "pkg_b").mkdir()
    (tmp_path / "pkg_a" / "shared.py").write_text("def a(): pass\n", encoding="utf-8")
    (tmp_path / "pkg_b" / "shared.py").write_text("def b(): pass\n", encoding="utf-8")
    (tmp_path / "pkg_a" / "__init__.py").write_text("from .shared import a\n", encoding="utf-8")
    ridx = RepoCodeIndex(tmp_path)
    try:
        ridx.refresh()
        rendered = ridx.render_repo_map(max_tokens=400)
        assert "shared.py" in rendered
    finally:
        ridx.close()
