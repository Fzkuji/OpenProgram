"""Wave 21E tests: semantic complexity classifier, LinUCB/Thompson bandit router, cascade executor, /v1/* auto-routing & REST/SDK parity."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes import (
    anthropic_compatible as _routes_anthropic,
    openai_compatible as _routes_openai,
)
from openprogram.interfaces.server.routes.settings import routing as _routes_routing
from openprogram.models.providers.streaming.bandit_router import (
    BanditModelRouter,
    get_bandit_model_router,
    reset_bandit_model_router,
)
from openprogram.models.providers.streaming.budget import reset_spend_circuit_breaker
from openprogram.models.providers.streaming.cascade_executor import CascadeExecutor
from openprogram.models.providers.streaming.complexity_classifier import classify_prompt_complexity
from openprogram.models.providers.streaming.response_cache import reset_gateway_response_cache
from openprogram.models.providers.streaming.routing import (
    get_adaptive_model_router,
    reset_adaptive_model_router,
)
from openprogram.models.providers.streaming.routing_policy import reset_gateway_routing_policy_store
from openprogram.state.audit_chain import reset_audit_chain_store
from openprogram.state.backend_adapter import reset_state_backend_adapter
from openprogram.state.bandit_routing import (
    BanditRoutingStore,
    CascadeTierArm,
    get_bandit_routing_store,
    reset_bandit_routing_store,
)
from openprogram.state.org_hierarchy import (
    get_org_hierarchy_store,
    reset_org_hierarchy_store,
)
from openprogram.state.provider_pools import (
    get_tenant_provider_pool_store,
    reset_tenant_provider_pool_store,
)
from openprogram.state.relational import _translate_sql_to_postgres
from openprogram.state.tenant_quotas import (
    reset_tenant_quota_store,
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
def _clean_wave21e_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    for fn in (
        reset_bandit_model_router,
        reset_bandit_routing_store,
        reset_tenant_provider_pool_store,
        reset_adaptive_model_router,
        reset_gateway_routing_policy_store,
        reset_gateway_response_cache,
        reset_spend_circuit_breaker,
        reset_tenant_quota_store,
        reset_org_hierarchy_store,
        reset_audit_chain_store,
        reset_api_key_store,
        reset_state_backend_adapter,
    ):
        fn()
    yield
    for fn in (
        reset_bandit_model_router,
        reset_bandit_routing_store,
        reset_tenant_provider_pool_store,
        reset_adaptive_model_router,
        reset_gateway_routing_policy_store,
        reset_gateway_response_cache,
        reset_spend_circuit_breaker,
        reset_tenant_quota_store,
        reset_org_hierarchy_store,
        reset_audit_chain_store,
        reset_api_key_store,
        reset_state_backend_adapter,
    ):
        fn()


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=frozenset({"http://127.0.0.1:18100"}),
    )


def test_complexity_classifier_and_linucb_thompson_convergence():
    # Verify PostgreSQL DDL portability on the Wave 21E schema migration
    from openprogram.state.bandit_routing import _BANDIT_SQL_POSTGRES_V1, _BANDIT_SQL_SQLITE_V1

    pg_ddl = _translate_sql_to_postgres(_BANDIT_SQL_POSTGRES_V1)
    assert "DOUBLE PRECISION NOT NULL" in pg_ddl
    assert "routing_bandit_arms" in pg_ddl
    assert "routing_cascade_decisions" in pg_ddl
    assert " REAL NOT NULL" not in _BANDIT_SQL_POSTGRES_V1
    assert " REAL NOT NULL" in _BANDIT_SQL_SQLITE_V1

    trivial = classify_prompt_complexity("Hi, what is 2+2?")
    assert trivial.bucket == "trivial"
    assert trivial.score < 0.25
    assert len(trivial.vector) == 8

    frontier = classify_prompt_complexity(
        "Design a distributed Raft consensus + HKDF cryptography protocol in Python.\n"
        "```python\nasync def raft_append_entries(ctx):\n    pass\n```\n"
        "1. Prove linearizability under network partitions?\n"
        "2. Audit deadlock freedom and postgres MVCC WAL replay?\n",
        tools_count=4,
        has_structured_output=True,
        attachments_count=2,
        conversation_turns=5,
    )
    assert frontier.bucket == "frontier"
    assert frontier.score >= 0.75

    store = BanditRoutingStore()
    try:
        tiers = [
            CascadeTierArm(
                arm_id="fast:haiku",
                model="haiku",
                tier="fast",
                unit_cost_per_1k=0.0008,
                quality_prior=0.68,
                max_complexity=0.50,
            ),
            CascadeTierArm(
                arm_id="frontier:opus",
                model="opus",
                tier="frontier",
                unit_cost_per_1k=0.015,
                quality_prior=0.94,
                max_complexity=1.0,
            ),
        ]
        store.upsert_policy(
            "ws-conv",
            algorithm="linucb",
            alpha=0.5,
            cost_weight=0.45,
            tiers=tiers,
            frontier_baseline_model="opus",
            frontier_baseline_cost_per_1k=0.015,
        )
        router = BanditModelRouter(store=store)

        # Cold-start: trivial -> fast arm, frontier -> frontier arm
        d_triv = router.select_route(workspace_id="ws-conv", prompt_text="Say hello")
        assert d_triv is not None and d_triv.selected_arm.model == "haiku"

        frontier_text = (
            "Prove deadlock freedom and distributed consensus for Raft + PostgreSQL MVCC "
            "with formal crypto audit.\n```python\nasync def solve(): pass\n```"
        )
        d_front = router.select_route(
            workspace_id="ws-conv",
            prompt_text=frontier_text,
            tools_count=5,
            has_structured_output=True,
        )
        assert d_front is not None and d_front.selected_arm.model == "opus"

        # Train bandit strongly toward haiku on simple prompts and opus on hard prompts
        for _ in range(8):
            dec = router.select_route(workspace_id="ws-conv", prompt_text="Format date YYYY-MM-DD", dry_run=True)
            assert dec is not None
            store.update_arm_posterior(
                "ws-conv",
                "fast:haiku",
                model="haiku",
                tier="fast",
                features=dec.complexity.vector,
                reward=0.96,
                success=True,
                cost_usd=0.0005,
                latency_ms=120.0,
            )
            store.update_arm_posterior(
                "ws-conv",
                "frontier:opus",
                model="opus",
                tier="frontier",
                features=d_front.complexity.vector,
                reward=0.95,
                success=True,
                cost_usd=0.02,
                latency_ms=800.0,
            )

        learned_triv = router.select_route(workspace_id="ws-conv", prompt_text="Format date YYYY-MM-DD")
        assert learned_triv is not None and learned_triv.selected_arm.model == "haiku"

        # Thompson sampling deterministic seed support
        store.upsert_policy(
            "ws-conv",
            algorithm="thompson",
            tiers=tiers,
            frontier_baseline_model="opus",
            frontier_baseline_cost_per_1k=0.015,
        )
        t1 = router.select_route(workspace_id="ws-conv", prompt_text="Quick summary", seed=123, dry_run=True)
        t2 = router.select_route(workspace_id="ws-conv", prompt_text="Quick summary", seed=123, dry_run=True)
        assert t1 is not None and t2 is not None
        assert t1.selected_arm.arm_id == t2.selected_arm.arm_id
        assert frontier_text
    finally:
        store.close()


def test_mesh_gpu_pool_integration_rate_limit_and_allowlist():
    pool = get_tenant_provider_pool_store()
    pool.upsert_deployment(
        deployment_id="mesh_inf_peer2_ollama_qwen2_5_1234",
        scope_type="workspace",
        scope_id="ws-mesh",
        provider="ollama",
        secret_name="MESH_LOCAL_INFERENCE",
        base_url="http://127.0.0.1:18200/api/mesh/inference/proxy/ollama/qwen2.5",
        model_alias="qwen2.5-local",
        headers={"X-OpenProgram-Mesh-Node": "peer-2", "X-OpenProgram-Mesh-Inference": "1"},
        billing_mode="byok",
        enabled=True,
    )
    # Deployment in another workspace must not leak into ws-mesh
    pool.upsert_deployment(
        deployment_id="mesh_inf_other_ollama_secret_9999",
        scope_type="workspace",
        scope_id="ws-other",
        provider="ollama",
        secret_name="MESH_LOCAL_INFERENCE",
        base_url="http://127.0.0.1:18300/api/mesh/inference/proxy/ollama/other",
        model_alias="other-private-gpu",
        headers={"X-OpenProgram-Mesh-Node": "peer-9", "X-OpenProgram-Mesh-Inference": "1"},
        billing_mode="byok",
        enabled=True,
    )

    st = get_bandit_routing_store()
    st.upsert_policy(
        "ws-mesh",
        prefer_mesh_gpu=True,
        cost_weight=0.5,
        tiers=[
            CascadeTierArm(
                arm_id="fast:cloud-mini",
                model="cloud-mini",
                tier="fast",
                unit_cost_per_1k=0.002,
                quality_prior=0.63,
                max_complexity=0.55,
                provider="openai",
            ),
            CascadeTierArm(
                arm_id="frontier:cloud-pro",
                model="cloud-pro",
                tier="frontier",
                unit_cost_per_1k=0.02,
                quality_prior=0.92,
                max_complexity=1.0,
                provider="anthropic",
            ),
        ],
    )
    router = get_bandit_model_router()

    dec = router.select_route(
        workspace_id="ws-mesh",
        prompt_text="Summarize hello world",
        available_models=["qwen2.5-local", "cloud-mini", "cloud-pro", "other-private-gpu"],
    )
    assert dec is not None
    assert dec.selected_arm.model == "qwen2.5-local"
    assert dec.selected_arm.tier == "free_mesh"
    assert dec.selected_arm.is_mesh_gpu is True
    assert all(c["model"] != "other-private-gpu" for c in dec.scored_candidates)

    # Rate-limiting ollama demotes the mesh arm in favor of healthy cloud-mini
    get_adaptive_model_router().record_rate_limit("ollama", "qwen2.5-local", retry_after_s=60.0)
    dec_rl = router.select_route(
        workspace_id="ws-mesh",
        prompt_text="Summarize hello world",
        available_models=["qwen2.5-local", "cloud-mini", "cloud-pro"],
        dry_run=True,
    )
    assert dec_rl is not None
    assert dec_rl.selected_arm.model == "cloud-mini"

    # Org allowlist exclusion removes cloud-mini & qwen2.5-local -> selects only allowed cloud-pro
    dec_acl = router.select_route(
        workspace_id="ws-mesh",
        prompt_text="Summarize hello world",
        available_models=["qwen2.5-local", "cloud-mini", "cloud-pro"],
        allow_model_fn=lambda m: m == "cloud-pro",
        dry_run=True,
    )
    assert dec_acl is not None
    assert dec_acl.selected_arm.model == "cloud-pro"


def test_cascade_executor_draft_accept_and_escalation():
    st = get_bandit_routing_store()
    st.upsert_policy(
        "ws-exec",
        escalation_confidence_threshold=0.65,
        max_cascades=2,
        tiers=[
            CascadeTierArm(
                arm_id="fast:draft",
                model="draft-small",
                tier="fast",
                unit_cost_per_1k=0.001,
                quality_prior=0.75,
                max_complexity=0.55,
            ),
            CascadeTierArm(
                arm_id="frontier:pro",
                model="frontier-pro",
                tier="frontier",
                unit_cost_per_1k=0.020,
                quality_prior=0.94,
                max_complexity=1.0,
            ),
        ],
        frontier_baseline_model="frontier-pro",
        frontier_baseline_cost_per_1k=0.020,
    )
    router = get_bandit_model_router()
    executor = CascadeExecutor(router=router)

    async def _run_cases():
        # 1) Passing draft accepts immediately with 0 escalations and real cost savings
        dec_ok = router.select_route(workspace_id="ws-exec", prompt_text="Return greeting JSON", has_structured_output=False)
        assert dec_ok is not None and dec_ok.selected_arm.model == "draft-small"

        async def _good_runner(arm: CascadeTierArm, _attempt: int):
            return True, "Hello! Everything is working smoothly.", 0.0005, {"text": "ok"}

        res_ok = await executor.execute(dec_ok, _good_runner)
        assert not res_ok.escalated
        assert len(res_ok.attempts) == 1
        assert res_ok.final_attempt.arm.model == "draft-small"
        assert res_ok.routing_headers()["X-OpenProgram-Routing-Escalated"] == "false"

        # 2) Failing draft (invalid JSON / hedging) escalates cleanly to frontier-pro
        dec_esc = router.select_route(workspace_id="ws-exec", prompt_text="Produce JSON schema")
        assert dec_esc is not None and dec_esc.selected_arm.model == "draft-small"

        called: list[str] = []

        async def _esc_runner(arm: CascadeTierArm, _attempt: int):
            called.append(arm.model)
            if arm.model == "draft-small":
                return True, "I cannot produce valid JSON right now", 0.0004, {"bad": True}
            return True, '{"answer": "verified"}', 0.008, {"answer": "verified"}

        res_esc = await executor.execute(
            dec_esc,
            _esc_runner,
            expect_json=True,
            required_json_keys=["answer"],
        )
        assert called == ["draft-small", "frontier-pro"]
        assert res_esc.escalated is True
        assert res_esc.escalation_reason == "invalid_structured_json"
        assert res_esc.final_attempt.arm.model == "frontier-pro"
        assert len(res_esc.attempts) == 2

    asyncio.run(_run_cases())

    arms = {a.arm_id: a for a in st.list_arms("ws-exec")}
    assert arms["fast:draft"].pulls == 2
    assert arms["fast:draft"].escalations == 1
    assert arms["frontier:pro"].pulls == 1
    assert arms["frontier:pro"].successes == 1


def test_v1_gateway_auto_model_cascade_and_escalation(monkeypatch: pytest.MonkeyPatch):
    from openprogram.runtime.agent_registry import manager
    import openprogram.runtime.conversation.turn_admission.owner_turn as owner_turn_mod
    import openprogram.state.store.session.conversation_work as conv_work_mod

    specs = {
        "fast-agent": manager.AgentSpec(id="fast-agent", name="Fast", default=True, created_at=1.0),
        "frontier-agent": manager.AgentSpec(id="frontier-agent", name="Frontier", default=False, created_at=2.0),
        "blocked-agent": manager.AgentSpec(id="blocked-agent", name="Blocked", default=False, created_at=3.0),
    }
    monkeypatch.setattr(manager, "list_ids", lambda: list(specs.keys()))
    monkeypatch.setattr(manager, "get", lambda agent_id: specs.get(agent_id))
    monkeypatch.setattr(manager, "get_default", lambda: specs["fast-agent"])

    executed: list[str] = []

    async def _passthrough_run(conv_id, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def _fake_turn(session_id, agent_id, text, **kwargs):
        executed.append(agent_id)
        on_done = kwargs.get("on_done")
        if callable(on_done):
            if agent_id == "fast-agent" and "FAIL_JSON" in text:
                reply = "not-json-draft"
                cost = 0.0005
            elif agent_id == "fast-agent":
                reply = f"fast answer for: {text}"
                cost = 0.0005
            else:
                reply = json.dumps({"status": "ok", "agent": agent_id})
                cost = 0.012
            on_done(
                SimpleNamespace(
                    final_text=reply,
                    error_message=None,
                    stop_reason="stop",
                    usage={"input_tokens": 200, "output_tokens": 100, "cost_usd": cost},
                )
            )
        return f"exec-{len(executed)}"

    monkeypatch.setattr(conv_work_mod, "run_for_conversation", _passthrough_run)
    monkeypatch.setattr(owner_turn_mod, "start_owner_turn", _fake_turn)
    monkeypatch.setattr(_routes_openai, "_new_conversation", lambda ag, authority=None: f"sess-{ag}-{len(executed)}")

    # Configure org allowlist excluding blocked-agent
    oh = get_org_hierarchy_store()
    oh.create_org("org-1", "Org One", policy={"model_allowlist": ["fast-agent", "frontier-agent"]})
    oh.create_workspace("ws-gw", "org-1", "Workspace GW")
    get_bandit_routing_store().upsert_policy(
        "ws-gw",
        escalation_confidence_threshold=0.65,
        max_cascades=2,
        tiers=[
            CascadeTierArm(arm_id="fast:blocked", model="blocked-agent", tier="fast", unit_cost_per_1k=0.0001, quality_prior=0.99, max_complexity=1.0),
            CascadeTierArm(arm_id="fast:fast-agent", model="fast-agent", tier="fast", unit_cost_per_1k=0.0008, quality_prior=0.72, max_complexity=0.60),
            CascadeTierArm(arm_id="frontier:frontier-agent", model="frontier-agent", tier="frontier", unit_cost_per_1k=0.015, quality_prior=0.94, max_complexity=1.0),
        ],
        frontier_baseline_model="frontier-agent",
        frontier_baseline_cost_per_1k=0.015,
    )

    tok = get_api_key_store().issue_key("gw-key", role="member", org_id="org-1", workspace_id="ws-gw")[0]
    hdrs = {"Authorization": f"Bearer {tok}"}

    app = FastAPI()
    _routes_anthropic.register(app)
    _routes_openai.register(app)
    _routes_routing.register(app)

    with TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100") as client:
        # 1) /v1/chat/completions model="auto" picks fast-agent and blocks blocked-agent
        r1 = client.post(
            "/v1/chat/completions",
            headers=hdrs,
            json={"model": "auto", "messages": [{"role": "user", "content": "Say hi"}]},
        )
        assert r1.status_code == 200, r1.text
        assert r1.headers["x-openprogram-routing-model"] == "fast-agent"
        assert r1.headers["x-openprogram-routing-escalated"] == "false"
        assert r1.headers["x-openprogram-routing-decision"].startswith("crd_")

        # 2) /v1/chat/completions with FAIL_JSON triggers invalid_structured_json -> escalates to frontier-agent
        r2 = client.post(
            "/v1/chat/completions",
            headers={**hdrs, "Cache-Control": "no-cache"},
            json={
                "model": "auto",
                "response_format": {"type": "json_object"},
                "messages": [{"role": "user", "content": "FAIL_JSON simple task"}],
            },
        )
        assert r2.status_code == 200, r2.text
        assert r2.headers["x-openprogram-routing-escalated"] == "true"
        assert r2.headers["x-openprogram-routing-model"] == "frontier-agent"
        assert json.loads(r2.json()["choices"][0]["message"]["content"])["agent"] == "frontier-agent"

        # 3) /v1/responses with model="auto"
        r3 = client.post(
            "/v1/responses",
            headers={**hdrs, "Cache-Control": "no-cache"},
            json={"model": "auto", "input": "Explain Python list comprehensions briefly"},
        )
        assert r3.status_code == 200, r3.text
        assert r3.headers["x-openprogram-routing-model"] == "fast-agent"

        # 4) /v1/messages with model="auto"
        r4 = client.post(
            "/v1/messages",
            headers={**hdrs, "Cache-Control": "no-cache"},
            json={"model": "auto", "max_tokens": 128, "messages": [{"role": "user", "content": "Hello Anthropic auto"}]},
        )
        assert r4.status_code == 200, r4.text
        assert r4.headers["x-openprogram-routing-model"] == "fast-agent"
        assert r4.json()["model"] == "fast-agent"

        # Verify savings accumulated in ws-gw
        sav = client.get("/api/routing/cascade/savings?workspace_id=ws-gw", headers=hdrs)
        assert sav.status_code == 200
        assert sav.json()["total_decisions"] == 4
        assert sav.json()["escalated_count"] == 1


def test_cascade_rest_api_tenant_isolation_and_sdk_parity():
    keys = get_api_key_store()
    tok_adm = keys.issue_key("adm-a", role="admin", workspace_id="ws-a")[0]
    tok_mem = keys.issue_key("mem-a", role="member", workspace_id="ws-a")[0]
    tok_b = keys.issue_key("adm-b", role="admin", workspace_id="ws-b")[0]

    app = FastAPI()
    _routes_routing.register(app)
    wrapped = OwnerAuthMiddleware(app, auth_state=_auth_state())

    hdrs_a = {"Authorization": f"Bearer {tok_adm}", "Host": "127.0.0.1:18100"}
    hdrs_mem = {"Authorization": f"Bearer {tok_mem}", "Host": "127.0.0.1:18100"}
    hdrs_b = {"Authorization": f"Bearer {tok_b}", "Host": "127.0.0.1:18100"}

    with TestClient(wrapped, base_url="http://127.0.0.1:18100") as client:
        # Scoped member cannot mutate cascade policy (403)
        assert client.put("/api/routing/cascade/policy", headers=hdrs_mem, json={"workspace_id": "ws-a"}).status_code == 403

        # Scoped admin-b cannot read/mutate ws-a (403)
        assert client.get("/api/routing/cascade/savings?workspace_id=ws-a", headers=hdrs_b).status_code == 403

        tiers = [
            {"arm_id": "fast:m1", "model": "m1", "tier": "fast", "unit_cost_per_1k": 0.001, "quality_prior": 0.72, "max_complexity": 0.55},
            {"arm_id": "frontier:m2", "model": "m2", "tier": "frontier", "unit_cost_per_1k": 0.015, "quality_prior": 0.94, "max_complexity": 1.0},
        ]

        # Async SDK v2 full round-trip against ASGI
        class _Conn:
            async def http(self, method: str, path: str, body: dict[str, Any] | None = None):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=wrapped),
                    base_url="http://127.0.0.1:18100",
                ) as hx:
                    res = await hx.request(method, path, json=body, headers=hdrs_a)
                    assert 200 <= res.status_code < 300, f"{method} {path} -> {res.status_code}: {res.text}"
                    return res.json()

        async def _verify_sdk() -> str:
            sdk = AsyncOpenProgram(url="http://127.0.0.1:18100", token=tok_adm)
            sdk._connected = lambda: asyncio.sleep(0, result=_Conn())  # type: ignore[method-assign]

            set_res = await sdk.set_cascade_routing_policy(
                workspace_id="ws-a",
                enabled=True,
                algorithm="linucb",
                tiers=tiers,
                frontier_baseline_model="m2",
                frontier_baseline_cost_per_1k=0.015,
            )
            assert set_res["ok"] is True
            got_res = await sdk.get_cascade_routing_policy(workspace_id="ws-a")
            assert got_res["policy"]["algorithm"] == "linucb"

            sim_res = await sdk.simulate_routing_cascade(
                [
                    "Hi!",
                    {
                        "prompt": (
                            "Prove linearizability, analyze deadlock freedom, optimize MVCC WAL replay, "
                            "and audit HKDF cryptography in distributed Raft + PostgreSQL:\n"
                            "```python\nasync def raft_append_entries(ctx):\n"
                            "    return await ctx.commit()\n```\n"
                            "1. Verify safety invariants?\n2. Compare quorum trade-offs?"
                        ),
                        "tools_count": 4,
                        "has_structured_output": True,
                        "conversation_turns": 4,
                    },
                ],
                workspace_id="ws-a",
            )
            assert sim_res["prompt_count"] == 2
            assert sim_res["selections"][0]["selected_model"] == "m1"
            assert sim_res["selections"][1]["selected_model"] == "m2"

            # Record one live decision directly in ws-a and submit feedback via SDK
            dec = get_bandit_model_router().select_route(workspace_id="ws-a", prompt_text="Ping")
            assert dec is not None
            fb_res = await sdk.submit_routing_cascade_feedback(
                dec.decision_id,
                quality_score=0.95,
                accepted=True,
                feedback_note="snappy and accurate",
                workspace_id="ws-a",
            )
            assert fb_res["decision"]["feedback_note"] == "snappy and accurate"

            sav_res = await sdk.routing_cascade_savings(workspace_id="ws-a", window_hours=24.0)
            assert sav_res["total_decisions"] >= 1

            del_res = await sdk.delete_cascade_routing_policy(workspace_id="ws-a")
            assert del_res["deleted"] is True
            return dec.decision_id

        did = asyncio.run(_verify_sdk())

        # Cross-workspace feedback from ws-b on ws-a decision returns 404 (not found / isolated)
        r_cross = client.post(
            "/api/routing/cascade/feedback",
            headers=hdrs_b,
            json={"workspace_id": "ws-b", "decision_id": did, "quality_score": 0.0, "accepted": False},
        )
        assert r_cross.status_code == 404

        from openprogram.interfaces.sdk.sync import OpenProgram as SyncOpenProgram

        for method_name in (
            "get_cascade_routing_policy",
            "set_cascade_routing_policy",
            "delete_cascade_routing_policy",
            "routing_cascade_savings",
            "submit_routing_cascade_feedback",
            "simulate_routing_cascade",
        ):
            assert callable(getattr(SyncOpenProgram, method_name))
