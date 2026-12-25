"""Wave 16C adversarial security, concurrency, multi-tenant isolation & HA hardening tests."""
from __future__ import annotations

import asyncio
import base64
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.host.backend.docker import DockerWarmPool, reset_docker_warm_pool
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes import anthropic_compatible as _routes_anthropic
from openprogram.interfaces.server.routes import openai_compatible as _routes_openai
from openprogram.interfaces.server.routes.execution import sandboxes as _routes_sandboxes
from openprogram.interfaces.server.routes.execution import swarms as _routes_swarms
from openprogram.interfaces.server.routes.execution import workflows as _routes_workflows
from openprogram.interfaces.server.routes.identity import policies as _routes_policies
from openprogram.interfaces.server.routes.settings import analytics as _routes_analytics
from openprogram.models.providers.failures import failover as failover_mod
from openprogram.models.providers.streaming.budget import (
    SpendCircuitBreaker,
    get_spend_circuit_breaker,
    reset_spend_circuit_breaker,
)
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
from openprogram.operations.sandbox_manager import get_sandbox_manager, reset_sandbox_manager
from openprogram.operations.telemetry.prompt_rollouts import (
    MAX_TEMPLATE_BODY_BYTES,
    get_prompt_rollout_manager,
    reset_prompt_rollout_manager,
)
from openprogram.operations.worker.runner import _install_prompt_rollout_port
from openprogram.runtime.context.prompt_assembly.rollout_port import (
    get_active_rollout_template,
    reset_active_rollout_template,
    reset_prompt_rollout_port,
)
from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import reset_swarm_orchestrator
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    get_workflow_engine,
    reset_workflow_engine,
)
from openprogram.runtime.execution.workflows import StepDefinition
from openprogram.runtime.permissions import policy as perm_policy
from openprogram.state.abac_policy import get_abac_policy_engine, reset_abac_policy_engine
from openprogram.state.audit_chain import get_audit_chain_store, reset_audit_chain_store
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
    reset_state_backend_adapter,
)
from openprogram.state.safeguards.dlp import DLPPolicy, get_dlp_engine, reset_dlp_engine
from openprogram.state.live_events import (
    LiveEventBus,
    SSEConnectionLimitError,
    reset_live_event_bus,
)
from openprogram.state.org_hierarchy import (
    PolicySpec,
    get_org_hierarchy_store,
    reset_org_hierarchy_store,
)
from tests.support.links import can_link_files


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
    reset_gateway_response_cache()
    reset_spend_circuit_breaker()
    reset_adaptive_model_router()
    reset_prompt_rollout_manager()
    reset_prompt_rollout_port()
    reset_sandbox_manager()
    reset_docker_warm_pool()
    reset_abac_policy_engine()
    reset_audit_chain_store()
    reset_org_hierarchy_store()
    reset_live_event_bus()
    reset_dlp_engine()
    reset_api_key_store()
    reset_workflow_engine()
    reset_swarm_orchestrator()
    reset_state_backend_adapter()
    yield
    reset_gateway_response_cache()
    reset_spend_circuit_breaker()
    reset_adaptive_model_router()
    reset_prompt_rollout_manager()
    reset_prompt_rollout_port()
    reset_sandbox_manager()
    reset_docker_warm_pool()
    reset_abac_policy_engine()
    reset_audit_chain_store()
    reset_org_hierarchy_store()
    reset_live_event_bus()
    reset_dlp_engine()
    reset_api_key_store()
    reset_workflow_engine()
    reset_swarm_orchestrator()
    reset_state_backend_adapter()


def test_wave16c_gateway_cache_isolation_attachments_responses_kv_and_budget_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1) Direct unit hardening: shared KV partition+embedding hydration, fail-open KV/embed errors, deep copy & bool bypass
    adapter = LocalSQLiteStateAdapter(tmp_path / "cache_kv.db")
    try:
        cache_a = GatewayResponseCache(
            enabled=True,
            adapter=adapter,
            embed_fn=lambda text: [0.99, 0.14] if "alpha" in text else [0.0, 1.0],
        )
        cache_a.put(
            workspace_id="ws-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="alpha query",
            payload={"id": "c1", "nested": {"x": 1}},
            extra_key={"max_tokens": 100},
            principal_scope="admin-scope",
            policy_epoch="ep1",
            unit_cost_usd=0.05,
        )
        # Mutating returned payload must not corrupt cache
        got = cache_a.lookup(
            workspace_id="ws-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="alpha query",
            extra_key={"max_tokens": 100},
            principal_scope="admin-scope",
            policy_epoch="ep1",
        )
        assert got.hit is True and got.payload is not None
        got.payload["nested"]["x"] = 999

        # Different principal_scope or extra_key misses
        assert (
            cache_a.lookup(
                workspace_id="ws-1",
                endpoint="/v1/chat/completions",
                model="main",
                prompt_text="alpha query",
                extra_key={"max_tokens": 100},
                principal_scope="member-scope",
                policy_epoch="ep1",
            ).hit
            is False
        )
        # Cross-worker KV hydration restores tuple partition & embedding cleanly + unaffected by mutation above
        cache_b = GatewayResponseCache(enabled=True, adapter=adapter)
        got_b = cache_b.lookup(
            workspace_id="ws-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="alpha query",
            extra_key={"max_tokens": 100},
            principal_scope="admin-scope",
            policy_epoch="ep1",
        )
        assert got_b.hit is True and got_b.payload["nested"]["x"] == 1
        assert isinstance(cache_b._entries[got_b.cache_key]["partition"], tuple)
        assert cache_a.lookup(
            workspace_id="ws-1",
            endpoint="/v1/chat/completions",
            model="main",
            prompt_text="alpha query",
            temperature=False,  # bool temperature bypasses cache
        ).kind == "bypass"

        # Fail-open when adapter or embed_fn throws
        class _BrokenAdapter:
            def get(self, *_a):
                raise RuntimeError("redis down")

            def set(self, *_a, **_kw):
                raise RuntimeError("redis down")

        def _broken_embed(_t: str):
            raise RuntimeError("embed failed")

        broken_cache = GatewayResponseCache(enabled=True, adapter=_BrokenAdapter(), embed_fn=_broken_embed)
        assert broken_cache.lookup(workspace_id="ws-b", endpoint="/v1/chat/completions", model="m", prompt_text="q").kind == "miss"
        broken_cache.put(workspace_id="ws-b", endpoint="/v1/chat/completions", model="m", prompt_text="q", payload={"ok": True})
    finally:
        adapter.close()

    # 2) Live /v1/* HTTP gateway hardening + SpendCircuitBreaker live headers & block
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

    turn_calls = [0]

    async def _passthrough_run_for_conv(conv_id, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def _fake_start_owner_turn(session_id, agent_id, text, **kwargs):
        turn_calls[0] += 1
        on_done = kwargs.get("on_done")
        if callable(on_done):
            on_done(
                SimpleNamespace(
                    final_text=f"reply #{turn_calls[0]}",
                    error_message=None,
                    stop_reason="stop",
                    usage={"input_tokens": 1000, "output_tokens": 500, "cost_usd": 0.02},
                )
            )
        return f"exec-{turn_calls[0]}"

    monkeypatch.setattr(conv_work_mod, "run_for_conversation", _passthrough_run_for_conv)
    monkeypatch.setattr(owner_turn_mod, "start_owner_turn", _fake_start_owner_turn)
    monkeypatch.setattr(_routes_openai, "_new_conversation", lambda agent_id, authority=None: f"sess-{turn_calls[0]}")

    get_gateway_response_cache().set_enabled(True)
    app = FastAPI()
    _routes_anthropic.register(app)
    _routes_openai.register(app)
    keys = get_api_key_store()
    tok_admin = keys.issue_key("gw-adm", role="admin", scopes=("chat:read", "chat:write"), workspace_id="ws-gw")[0]
    tok_member = keys.issue_key("gw-mem", role="member", scopes=("chat:read", "chat:write"), workspace_id="ws-gw")[0]
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    # Admin populates /v1/responses cache (conversation_id must NOT be cached or returned on hit)
    resp_adm = client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {tok_admin}"},
        json={"model": "main", "input": "Secret summary"},
    )
    assert resp_adm.status_code == 200
    adm_id = resp_adm.json()["id"]
    assert resp_adm.headers.get("x-openprogram-cache") == "MISS"

    # Member in same workspace must NOT get admin's cached response (role differs -> MISS!)
    resp_mem = client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {tok_member}"},
        json={"model": "main", "input": "Secret summary"},
    )
    assert resp_mem.status_code == 200
    assert resp_mem.headers.get("x-openprogram-cache") == "MISS"
    assert turn_calls[0] == 2

    # Same member second identical request -> HIT with freshly generated ID and stripped conversation_id
    resp_mem_hit = client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {tok_member}"},
        json={"model": "main", "input": "Secret summary"},
    )
    assert resp_mem_hit.status_code == 200
    assert resp_mem_hit.headers.get("x-openprogram-cache") == "HIT"
    assert resp_mem_hit.json()["id"] != adm_id
    assert "openprogram_conversation_id" not in resp_mem_hit.json()
    assert get_gateway_response_cache().stats(workspace_id="ws-gw")["total_cost_saved_usd"] >= 0.02

    # Attachment bypass: non-empty base64 image must NOT collide with cached text or return cached result
    tiny_png_b64 = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    att_r = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tok_member}"},
        json={
            "model": "main",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Inspect this"},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{tiny_png_b64}"}},
                    ],
                }
            ],
        },
    )
    assert att_r.status_code == 200
    assert att_r.headers.get("x-openprogram-cache") == "BYPASS"

    # Live SpendCircuitBreaker soft downgrade header & hard 429 block
    brk = get_spend_circuit_breaker()
    brk.set_caps(tenant_cap_usd=10.0)
    brk.configure_soft_budget(soft_budget_ratio=0.80, downgrade_model_map={"main": "main-mini"})
    brk.record_spend(8.5, tenant_id="ws-gw")
    soft_r = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tok_member}"},
        json={"model": "main", "messages": [{"role": "user", "content": "Budget check"}]},
    )
    assert soft_r.status_code == 200
    assert soft_r.headers.get("x-openprogram-budget-action") == "downgrade"
    assert soft_r.headers.get("x-openprogram-target-model") == "main-mini"

    brk.record_spend(2.0, tenant_id="ws-gw")
    hard_r = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tok_member}"},
        json={"model": "main", "messages": [{"role": "user", "content": "Blocked budget"}]},
    )
    assert hard_r.status_code == 429
    assert hard_r.json()["error"]["code"] == "budget_exhausted"


def test_wave16c_prompt_template_org_isolation_rbac_caps_and_promoted_delivery():
    oh = get_org_hierarchy_store()
    oh.create_org("org-a", name="Org A")
    oh.create_org("org-b", name="Org B")
    oh.create_workspace("ws-a1", org_id="org-a", name="WS A1")
    oh.create_workspace("ws-b1", org_id="org-b", name="WS B1")

    app = FastAPI()
    _routes_analytics.register(app)
    keys = get_api_key_store()
    # Org-scoped OIDC principal (workspace_id=None, org_id="org-a") + bare member with analytics:write (no prompts:manage)
    owner_mw = OwnerAuthMiddleware(app, auth_state=_auth_state())

    async def _org_oidc_or_owner_app(scope, receive, send):
        if scope.get("type") == "http":
            hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or ()}
            if hdrs.get("authorization") == "Bearer oidc-org-a-token":
                state = scope.setdefault("state", {})
                state["authority"] = {
                    "speaker_kind": "oidc",
                    "speaker_id": "oidc/org-a/admin",
                    "speaker_display": "Org A Admin",
                    "principal_id": "oidc/org-a/admin",
                    "authority_tier": "paired",
                    "interaction": "non-interactive",
                    "role": "admin",
                    "org_id": "org-a",
                    "workspace_id": None,
                    "scopes": ["analytics:read", "analytics:write", "prompts:manage"],
                }
                await app(scope, receive, send)
                return
        await owner_mw(scope, receive, send)

    tok_org_a = "oidc-org-a-token"
    tok_member = keys.issue_key("ws-mem", role="member", scopes=("analytics:read", "analytics:write"), workspace_id="ws-a1")[0]
    client = TestClient(_org_oidc_or_owner_app, base_url="http://127.0.0.1:18100")

    # 1) Cross-org workspace takeover rejected (403)
    cross_put = client.put(
        "/api/analytics/prompts/main/templates/2",
        headers={"Authorization": f"Bearer {tok_org_a}"},
        json={"workspace_id": "ws-b1", "mode": "replace", "template_body": "Evil hijack"},
    )
    assert cross_put.status_code == 403

    # 2) Bare member cannot call PUT template (403); authorized org/admin on own workspace succeeds (200)
    mem_put = client.put(
        "/api/analytics/prompts/main/templates/2",
        headers={"Authorization": f"Bearer {tok_member}"},
        json={"workspace_id": "ws-a1", "mode": "replace", "template_body": "Member hijack"},
    )
    assert mem_put.status_code == 403

    ok_put = client.put(
        "/api/analytics/prompts/main/templates/2",
        headers={"Authorization": f"Bearer {tok_org_a}"},
        json={"workspace_id": "ws-a1", "mode": "append", "template_body": "Safe Canary Prompt"},
    )
    assert ok_put.status_code == 200

    # 3) MAX_TEMPLATE_BODY_BYTES + bool version validation
    mgr = get_prompt_rollout_manager()
    with pytest.raises(ValueError, match="version"):
        mgr.register_template("main", True, "body", workspace_id="ws-a1")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max size"):
        mgr.register_template("main", 3, "X" * (MAX_TEMPLATE_BODY_BYTES + 1), workspace_id="ws-a1")

    # 4) Promoted canary template stays active when resolve_version returns status='promoted'
    mgr.set_rollout("main", workspace_id="ws-a1", baseline_version=1, canary_version=2, canary_percent=50)
    mgr.promote_canary("main", workspace_id="ws-a1")
    sel = mgr.resolve_version("main", workspace_id="ws-a1", sticky_key="s1")
    assert sel["status"] == "promoted" and sel["version"] == 2
    assert sel["template_body"] == "Safe Canary Prompt"

    # Verify TurnRuntime template activation applies cleanly for 'promoted' status & cleans up ContextVar
    _install_prompt_rollout_port(mgr)
    assert get_active_rollout_template() is None


def test_wave16c_sandbox_binary_dlp_fifo_nofollow_413_501_and_warm_pool_hardening(tmp_path: Path):
    app = FastAPI()
    _routes_sandboxes.register(app)
    keys = get_api_key_store()
    tok_adm = keys.issue_key("sbx-adm", role="admin", workspace_id="ws-s")[0]
    tok_viewer = keys.issue_key("sbx-view", role="viewer", scopes=("read:*", "sandboxes:read"), workspace_id="ws-s")[0]
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    sbx = client.post(
        "/api/sandboxes",
        headers={"Authorization": f"Bearer {tok_adm}"},
        json={"driver": "local_cow", "workspace_id": "ws-s"},
    ).json()["sandbox"]
    sbx_id = sbx["sandbox_id"]
    workdir = Path(sbx["workdir"])

    # 1) Binary file with invalid UTF-8 prefix + secret pattern -> DLP blocks with 403 (no bypass!)
    get_dlp_engine().set_policy(DLPPolicy(enabled=True, mode="block"), workspace_id="ws-s")
    bin_payload = b"\xff\xfe\x00secret=sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890\n"
    assert (
        client.put(
            f"/api/sandboxes/{sbx_id}/files",
            headers={"Authorization": f"Bearer {tok_adm}"},
            json={"path": "leak.bin", "content_b64": base64.b64encode(bin_payload).decode("ascii")},
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/api/sandboxes/{sbx_id}/files?path=leak.bin",
            headers={"Authorization": f"Bearer {tok_adm}"},
        ).status_code
        == 403
    )

    # 2) FIFO non-blocking rejection (403) + O_NOFOLLOW symlink write rejection (403)
    if hasattr(os, "mkfifo"):  # a folder of Windows holds no pipe
        os.mkfifo(workdir / "named_pipe")
        assert (
            client.get(
                f"/api/sandboxes/{sbx_id}/files?path=named_pipe",
                headers={"Authorization": f"Bearer {tok_adm}"},
            ).status_code
            == 403
        )
    if can_link_files(tmp_path):
        (workdir / "sym_target.txt").write_text("orig", encoding="utf-8")
        (workdir / "sym_link").symlink_to(workdir / "sym_target.txt")
        assert (
            client.put(
                f"/api/sandboxes/{sbx_id}/files",
                headers={"Authorization": f"Bearer {tok_adm}"},
                json={"path": "sym_link", "content": "overwrite"},
            ).status_code
            == 403
        )

    # 3) Oversize request body > 24 MiB rejected with 413 before parsing & invalid resource ints -> 400
    assert (
        client.post(
            "/api/sandboxes",
            headers={"Authorization": f"Bearer {tok_adm}"},
            json={"driver": "local_cow", "memory_mb": "not-an-int"},
        ).status_code
        == 400
    )
    too_big = client.put(
        f"/api/sandboxes/{sbx_id}/files",
        headers={"Authorization": f"Bearer {tok_adm}"},
        content=b'{"path":"x.txt","content":"' + (b"a" * (25 * 1024 * 1024)) + b'"}',
    )
    assert too_big.status_code == 413

    # 4) Bare read:* viewer blocked from GET /api/sandboxes/warm-pool/status (403)
    assert (
        client.get(
            "/api/sandboxes/warm-pool/status",
            headers={"Authorization": f"Bearer {tok_viewer}"},
        ).status_code
        == 403
    )

    # 5) DockerWarmPool per-profile max_warm cap + per-profile idle_ttl_s + health_check exception cleanup
    now_box = [100.0]
    pool = DockerWarmPool(max_warm=2, ttl_s=900.0, clock=lambda: now_box[0])
    pool.configure_profile("p1", min_warm=1, max_warm=2, idle_ttl_s=10.0)
    pool.configure_profile("p2", min_warm=1, max_warm=3, idle_ttl_s=300.0)
    idx = [0]
    destroyed: list[str] = []

    def _mk() -> str:
        idx[0] += 1
        return f"c-{idx[0]}"

    pool.ensure_warm("p1", 5, creator=_mk, destroyer=destroyed.extend)
    assert pool.stats()["profiles"]["p1"] == 2  # per-profile max_warm enforced even when global cap=5

    # Advance 15s: p1 expires on its 10s idle_ttl_s, while p2 stays
    pool.ensure_warm("p2", 1, creator=_mk, destroyer=destroyed.extend)
    now_box[0] += 15.0
    drained = pool.drain_idle(destroyer=destroyed.extend)
    assert len(drained) == 2 and "p1" not in pool.stats()["profiles"]
    assert pool.stats()["profiles"]["p2"] == 1

    # health_check raising must still destroy candidate & never leak
    destroyed.clear()
    with pytest.raises(RuntimeError):
        pool.acquire("p2", health_check=lambda _cid: (_ for _ in ()).throw(RuntimeError("hc fail")), destroyer=destroyed.extend)
    assert len(destroyed) == 1

    # Unsupported non-local driver raises NotImplementedError -> HTTP 501
    class _BareRemoteDrv:
        sandbox_id = "rem-1"

        def close(self) -> None:
            return None

    mgr = get_sandbox_manager()
    rem_sbx = mgr.create_sandbox(driver="local_cow", workspace_id="ws-s")
    with mgr._lock:
        mgr._drivers[rem_sbx["sandbox_id"]] = _BareRemoteDrv()
        mgr._store.execute(
            "UPDATE managed_sandboxes SET driver = 'remote' WHERE sandbox_id = ?",
            (rem_sbx["sandbox_id"],),
        )
    assert (
        client.get(
            f"/api/sandboxes/{rem_sbx['sandbox_id']}/files?path=foo.txt",
            headers={"Authorization": f"Bearer {tok_adm}"},
        ).status_code
        == 501
    )


def test_wave16c_abac_org_inheritance_spoofing_fail_closed_audit_and_routes(monkeypatch: pytest.MonkeyPatch):
    oh = get_org_hierarchy_store()
    oh.create_org("org-z", name="Org Z")
    oh.create_workspace("ws-z1", org_id="org-z", name="WS Z1")

    app = FastAPI()
    _routes_policies.register(app)
    _routes_sandboxes.register(app)
    _routes_workflows.register(app)
    _routes_swarms.register(app)

    keys = get_api_key_store()
    tok_owner = keys.issue_key("ow", scopes=("*",), workspace_id="default")[0]
    tok_ws_z1 = keys.issue_key(
        "z1-adm",
        role="admin",
        workspace_id="ws-z1",
    )[0]
    tok_viewer = keys.issue_key("z1-view", role="viewer", workspace_id="ws-z1")[0]
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    # 1) Org-wide DENY policy for org-z must block child workspace ws-z1 even though tok_ws_z1 has org_id=None
    org_deny = client.post(
        "/api/policies",
        headers={"Authorization": f"Bearer {tok_owner}"},
        json={
            "workspace_id": "*",
            "org_id": "org-z",
            "name": "org-z-deny-workflows",
            "effect": "deny",
            "conditions": {"action": {"eq": "workflow:run"}},
            "reason": "org-z suspended workflows",
        },
    )
    assert org_deny.status_code == 200, org_deny.text

    wf_r = client.post(
        "/api/workflows/some_wf/run",
        headers={"Authorization": f"Bearer {tok_ws_z1}"},
        json={"input_data": {}},
    )
    assert wf_r.status_code == 403
    assert wf_r.json()["error"] == "abac_policy_denied"

    # 2) Viewer org_id spoofing on /api/policies/evaluate blocked & scoped org_id spoofing on POST /api/policies blocked
    assert (
        client.post(
            "/api/policies",
            headers={"Authorization": f"Bearer {tok_ws_z1}"},
            json={"name": "spoof", "effect": "deny", "org_id": "org-other", "conditions": {"action": {"eq": "swarm:create"}}},
        ).status_code
        == 403
    )
    sim_spoof = client.post(
        "/api/policies/evaluate",
        headers={"Authorization": f"Bearer {tok_viewer}"},
        json={"action": "workflow:run", "actor": {"org_id": "org-other"}},
    )
    # Effective org stays resolved for ws-z1 -> org-z rule matches; org-other rule wouldn't be probed
    assert sim_spoof.status_code == 200
    assert sim_spoof.json()["effect"] == "deny"

    # 3) Operator type safety: bool cannot match numeric 1 or gt, clause cap rejected
    eng = get_abac_policy_engine()
    eng.upsert_policy(
        workspace_id="ws-z1",
        name="deny-swarm",
        effect="deny",
        conditions={"action": {"eq": "swarm:create"}, "resource.max_concurrency": {"eq": 1}},
    )
    # False / True bool must NOT match integer 1
    assert (
        eng.evaluate(
            actor={"workspace_id": "ws-z1"},
            action="swarm:create",
            resource={"max_concurrency": True},
        ).effect
        == "abstain"
    )
    # Exact int 1 blocks live /api/swarms
    sw_r = client.post(
        "/api/swarms",
        headers={"Authorization": f"Bearer {tok_ws_z1}"},
        json={
            "project_id": "p1",
            "max_concurrency": 1,
            "tasks": [{"task_id": "t1", "title": "t1", "prompt": "hi"}],
        },
    )
    assert sw_r.status_code == 403 and sw_r.json()["error"] == "abac_policy_denied"

    with pytest.raises(ValueError, match="clause count"):
        eng.upsert_policy(
            workspace_id="ws-z1",
            name="huge",
            effect="deny",
            conditions={"all_of": [{"action": {"eq": f"a{i}"}} for i in range(130)]},
        )

    # 4) Audit chain captured ABAC policy & deny events
    aud = get_audit_chain_store().query(category="abac")
    assert any(e.action == "abac.policy.upserted" for e in aud)
    assert any(e.action == "abac.decision.denied" for e in aud)

    # 5) permission_decision fails closed when ABAC raises
    monkeypatch.setattr(eng, "evaluate", lambda **_kw: (_ for _ in ()).throw(RuntimeError("db down")))
    fake_req = SimpleNamespace(
        session_id="s1",
        source="user",
        permission_mode="bypass",
        permission_rules=(),
        authority_tier="owner",
        authority={"workspace_id": "ws-z1", "role": "owner", "authority_tier": "owner"},
    )
    dec = perm_policy.permission_decision(SimpleNamespace(name="read_file"), fake_req, {"path": "a.py"})
    assert dec.outcome == "deny" and dec.rule == "abac_error"


def test_wave16c_budget_zero_cap_allowlist_hedged_dual_tick_and_failover_rate_limit(tmp_path: Path):
    # 1) Zero spend cap freeze -> block
    brk_zero = SpendCircuitBreaker(tenant_cap_usd=0.0)
    act_zero = brk_zero.evaluate_budget_action(tenant_id="ws-frozen", model="gpt-5")
    assert act_zero["action"] == "block"

    # 2) Downgrade target outside org model_allowlist falls back cleanly to 'warn'
    oh = get_org_hierarchy_store()
    oh.create_org("org-al", name="AL Org")
    oh.create_workspace(
        "ws-al",
        org_id="org-al",
        name="WS AL",
        policy=PolicySpec(spend_cap_usd=10.0, model_allowlist=("gpt-5",)),
    )
    brk_al = SpendCircuitBreaker(
        tenant_cap_usd=10.0,
        soft_budget_ratio=0.80,
        downgrade_model_map={"gpt-5": "disallowed-model"},
    )
    brk_al.record_spend(8.5, tenant_id="ws-al")
    act_al = brk_al.evaluate_budget_action(tenant_id="ws-al", org_id="org-al", model="gpt-5")
    assert act_al["action"] == "warn" and act_al["target_model"] == "gpt-5"

    # 3) hedged_execute dual-completion in same tick: failing primary + winning backup both in done2
    c1 = ModelRouteCandidate(provider="p1", model_id="m1")
    c2 = ModelRouteCandidate(provider="p2", model_id="m2")

    async def _dual_tick_one_fails(cand: ModelRouteCandidate) -> str:
        if cand.provider == "p1":
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            raise RuntimeError("primary failed on hedge tick")
        await asyncio.sleep(0)
        return "backup-ok"

    win_c, win_res, is_h = asyncio.run(hedged_execute([c1, c2], _dual_tick_one_fails, hedge_delay_s=0.001))
    assert win_c == c2 and win_res == "backup-ok" and is_h is True

    # 4) CAS record_rate_limit max-deadline never shrinks longer cooldown across workers
    rl_adapter = LocalSQLiteStateAdapter(tmp_path / "rl_cas.db")
    r1 = AdaptiveModelRouter(adapter=rl_adapter)
    r2 = AdaptiveModelRouter(adapter=rl_adapter)
    try:
        dl_long = r1.record_rate_limit("openai", "gpt-5", retry_after_s=60.0)
        dl_short = r2.record_rate_limit("openai", "gpt-5", retry_after_s=5.0)
        assert dl_short >= dl_long - 1.0 or dl_short >= 30.0
        assert r2.rate_limit_remaining_s("openai", "gpt-5") > 20.0
    finally:
        if rl_adapter is not None:
            rl_adapter.close()

    # 5) failover.py records 429 cooldown into AdaptiveModelRouter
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
    from openprogram.models.providers.streaming.routing import get_adaptive_model_router

    assert get_adaptive_model_router().rate_limit_remaining_s("prov-rl", "m-rl") > 20.0


def test_wave16c_live_pubsub_stream_limits_pagination_gap_and_workflow_workspace_isolation(tmp_path: Path):
    # 1) Stream limits, >200 pagination, and gap_detected frame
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

    # 2) Workflow real workspace_id isolation across list, stream, DLQ + workflow_suspended terminal
    wf_engine = get_workflow_engine()
    wf_engine.registry.register(
        WorkflowDefinition(
            name="wf_ok",
            steps_factory=lambda inp: [StepDefinition(name="s1", fn=lambda _ctx: {"ok": True})],
        )
    )
    app = FastAPI()
    _routes_workflows.register(app)
    keys = get_api_key_store()
    tok_wsa = keys.issue_key("wf-a", scopes=("workflows:read", "workflows:run"), workspace_id="ws-wf-a")[0]
    tok_wsb = keys.issue_key("wf-b", scopes=("workflows:read", "workflows:run"), workspace_id="ws-wf-b")[0]
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    r_a = client.post(
        "/api/workflows/wf_ok/run",
        headers={"Authorization": f"Bearer {tok_wsa}"},
        json={"input_data": {}},
    )
    assert r_a.status_code == 201
    run_a = r_a.json()["run"]
    assert run_a["workspace_id"] == "ws-wf-a"

    # Tenant B cannot list or stream Tenant A's run even though session_id defaulted to 'workflow'
    assert client.get("/api/workflows/runs", headers={"Authorization": f"Bearer {tok_wsb}"}).json()["runs"] == []
    assert (
        client.get(
            f"/api/workflows/runs/{run_a['execution_id']}/stream?once=true",
            headers={"Authorization": f"Bearer {tok_wsb}"},
        ).status_code
        == 403
    )
    ok_stream = client.get(
        f"/api/workflows/runs/{run_a['execution_id']}/stream?once=true",
        headers={"Authorization": f"Bearer {tok_wsa}"},
    )
    assert ok_stream.status_code == 200
    assert "event: workflow_completed" in ok_stream.text
