"""Wave 21F-2 adversarial hardening tests for Waves 21C, 21D, 21E, PostgreSQL HA & SDK v2 parity."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import zlib

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.host.backend.env_image_builder import (
    ContentAddressedImageBuilder,
    reset_env_image_builder,
)
from openprogram.host.backend.memory_checkpoint import (
    _sanitize_env_state,
    decompress_state_payload,
)
from openprogram.host.backend.sandbox_snapshots import reset_sandbox_snapshot_registry
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes import (
    anthropic_compatible as _routes_anthropic,
    openai_compatible as _routes_openai,
)
from openprogram.interfaces.server.routes.execution import (
    lifecycle as _routes_lifecycle,
    sandboxes as _routes_sandboxes,
    speculative as _routes_speculative,
)
from openprogram.interfaces.server.routes.identity import (
    mesh_compute as _routes_mesh_compute,
    mesh_fabric as _routes_mesh_fabric,
)
from openprogram.interfaces.server.routes.settings import routing as _routes_routing
from openprogram.models.providers.streaming.bandit_router import (
    DuplicateFeedbackError,
    get_bandit_model_router,
    reset_bandit_model_router,
)
from openprogram.models.providers.streaming.budget import (
    get_spend_circuit_breaker,
    reset_spend_circuit_breaker,
)
from openprogram.models.providers.streaming.response_cache import (
    get_gateway_response_cache,
    reset_gateway_response_cache,
)
from openprogram.models.providers.streaming.routing import reset_adaptive_model_router
from openprogram.models.providers.streaming.routing_policy import reset_gateway_routing_policy_store
from openprogram.operations.mesh.coordinator import reset_mesh_coordinator
from openprogram.operations.sandbox_hibernator import (
    get_sandbox_hibernator,
    reset_sandbox_hibernator,
)
from openprogram.operations.sandbox_manager import (
    get_sandbox_manager,
    reset_sandbox_manager,
)
from openprogram.runtime.execution.branch_selector import BranchCandidate, select_winning_branch
from openprogram.runtime.execution.speculative_search import (
    BranchExecutionResult,
    SpeculativeSearchOrchestrator,
    reset_speculative_search_orchestrator,
)
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.state.abac_policy import get_abac_policy_engine, reset_abac_policy_engine
from openprogram.state.audit_chain import reset_audit_chain_store
from openprogram.state.backend_adapter import reset_state_backend_adapter
from openprogram.state.bandit_routing import (
    _BANDIT_SQL_POSTGRES_V1,
    _BANDIT_SQL_POSTGRES_V2,
    BanditRoutingStore,
    CascadeDecisionRecord,
    CascadeTierArm,
    get_bandit_routing_store,
    reset_bandit_routing_store,
)
from openprogram.state.object_store import open_object_store, reset_default_object_store
from openprogram.state.org_hierarchy import get_org_hierarchy_store, reset_org_hierarchy_store
from openprogram.state.provider_pools import reset_tenant_provider_pool_store
from openprogram.state.relational import _translate_sql_to_postgres
from openprogram.state.sandbox.images import (
    _SQL_V1_POSTGRES as _IMG_SQL_V1_POSTGRES,
    _SQL_V2_POSTGRES as _IMG_SQL_V2_POSTGRES,
    SandboxImageStore,
    get_sandbox_image_store,
    reset_sandbox_image_store,
)
from openprogram.state.speculative_runs import SpeculativeRunStore, reset_speculative_run_store
from openprogram.state.tenant_quotas import reset_tenant_quota_store


def _auth_state(port: int = 18100) -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=port,
        allowed_origins=frozenset({f"http://127.0.0.1:{port}"}),
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(state))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    return state


@pytest.fixture(autouse=True)
def _clean_wave21f2_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    resets = (
        reset_sandbox_hibernator,
        reset_sandbox_manager,
        reset_env_image_builder,
        reset_sandbox_image_store,
        reset_sandbox_snapshot_registry,
        reset_default_object_store,
        reset_abac_policy_engine,
        reset_api_key_store,
        reset_speculative_search_orchestrator,
        reset_speculative_run_store,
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
        reset_state_backend_adapter,
        reset_mesh_coordinator,
    )
    for fn in resets:
        fn()
    yield
    for fn in resets:
        fn()


def test_wave21f_2_sandbox_images_cas_isolation_and_secret_redaction(tmp_path: Path):
    # 1. Cross-workspace CAS layer isolation + zero secret leakage in spec/sbom/layers/tarball
    builder = ContentAddressedImageBuilder()
    secret_val = "sk-super-secret-value-999"
    spec = {
        "base": "python:3.12-slim",
        "pip_packages": ["pydantic==2.9.0"],
        "env_vars": {"MY_API_SECRET": secret_val, "APP_ENV": "staging"},
    }
    res_a = builder.build(name="img-a", spec=spec, workspace_id="ws-alpha")
    assert res_a["steps_executed"] == 3
    img_a = res_a["image"]
    assert "env_vars" not in img_a["spec"]
    assert img_a["spec"]["env_var_keys"] == ["APP_ENV", "MY_API_SECRET"]
    assert secret_val not in json.dumps(img_a)

    # Layer artifact tarball & SQLite layer row must contain zero plaintext secret values
    st = get_sandbox_image_store()
    layers_a = st.list_layers(workspace_id="ws-alpha")
    assert len(layers_a) == 3
    assert secret_val not in json.dumps(layers_a)
    obj = open_object_store()
    last_blob = obj.get(img_a["rootfs_artifact_ref"])
    assert last_blob is not None
    assert "sandbox_images/layers/ws-alpha/" in img_a["rootfs_artifact_ref"]

    # Workspace-B building identical spec MUST NOT get CAS hit from Workspace-A
    res_b = builder.build(name="img-b", spec=spec, workspace_id="ws-beta")
    assert res_b["cache_hits"] == 0
    assert res_b["steps_executed"] == 3
    assert "sandbox_images/layers/ws-beta/" in res_b["image"]["rootfs_artifact_ref"]

    # Internal runtime env decrypts cleanly for owning workspace, empty across tenants
    assert st.get_image_runtime_env(img_a["image_id"], workspace_id="ws-alpha") == {
        "APP_ENV": "staging",
        "MY_API_SECRET": secret_val,
    }
    assert st.get_image_runtime_env(img_a["image_id"], workspace_id="ws-beta") == {}

    # 2. Expanded checkpoint env denylist + 64 MiB decompression bomb guard
    clean_env = _sanitize_env_state({
        "NO_PROXY": "*",
        "HTTP_PROXY": "http://evil:8080",
        "HTTPS_PROXY": "http://evil:8080",
        "ALL_PROXY": "socks5://evil:1080",
        "PATH": "/tmp/hijack",
        "HOME": "/tmp/hijack",
        "SHELL": "/bin/evil",
        "LD_AUDIT": "/tmp/evil.so",
        "DYLD_FORCE_FLAT_NAMESPACE": "1",
        "BASH_ENV": "/tmp/evil.sh",
        "PROMPT_COMMAND": "id",
        "PYTHONPATH": "/tmp/evil_py",
        "PYTHONSTARTUP": "/tmp/evil.py",
        "NODE_OPTIONS": "--require=/tmp/evil.js",
        "SSL_CERT_FILE": "/tmp/evil.pem",
        "REQUESTS_CA_BUNDLE": "/tmp/evil.pem",
        "CURL_CA_BUNDLE": "/tmp/evil.pem",
        "GIT_SSH_COMMAND": "id",
        "GIT_EXEC_PATH": "/tmp/evil",
        "SAFE_APP_VAR": "ok-value",
    })
    assert clean_env == {"SAFE_APP_VAR": "ok-value"}

    bomb_payload = zlib.compress(b"A" * (65 * 1024 * 1024), level=1)
    with pytest.raises(ValueError, match="64 MiB"):
        decompress_state_payload(bomb_payload)

    # 3. network_enabled=False forces NO_PROXY="", and cross-sandbox checkpoint hijack fails
    mgr = get_sandbox_manager()
    sbx1 = mgr.create_sandbox(driver="local_cow", workspace_id="ws-alpha", network_enabled=False)
    sbx2 = mgr.create_sandbox(driver="local_cow", workspace_id="ws-alpha", network_enabled=False)
    _, _, exec_env, _, _ = mgr._prepare_local_exec(sbx1, "echo hi", str(sbx1["workdir"]))
    if "HTTP_PROXY" in exec_env:
        assert exec_env.get("NO_PROXY") == ""
        assert exec_env.get("no_proxy") == ""

    # Write initial marker -> hibernate cp1 -> mutate marker -> hibernate cp2 -> resume(cp1) atomically rolls back
    Path(sbx1["workdir"], "state.txt").write_text("v1", encoding="utf-8")
    hib1 = mgr.hibernate_sandbox(sbx1["sandbox_id"], workspace_id="ws-alpha")
    cp1_id = str(hib1["checkpoint"]["checkpoint_id"])
    mgr.resume_sandbox(sbx1["sandbox_id"], workspace_id="ws-alpha")
    Path(sbx1["workdir"], "state.txt").write_text("v2-dirty", encoding="utf-8")
    mgr.hibernate_sandbox(sbx1["sandbox_id"], workspace_id="ws-alpha")
    mgr.resume_sandbox(sbx1["sandbox_id"], workspace_id="ws-alpha", checkpoint_id=cp1_id)
    assert Path(sbx1["workdir"], "state.txt").read_text(encoding="utf-8") == "v1"

    # Using sbx1 checkpoint to resume sbx2 (same workspace) must be rejected
    with pytest.raises(FileNotFoundError, match="does not belong"):
        mgr.resume_sandbox(sbx2["sandbox_id"], workspace_id="ws-alpha", checkpoint_id=cp1_id)


def test_wave21f_2_sandbox_abac_resume_hibernator_and_fork_cleanup(monkeypatch: pytest.MonkeyPatch):
    # 1. ABAC denies sandbox:resume with 403 while other workspace actions work
    keys = get_api_key_store()
    tok = keys.issue_key("sbx-adm", role="admin", workspace_id="ws-abac")[0]
    mgr = get_sandbox_manager()
    sbx = mgr.create_sandbox(driver="local_cow", workspace_id="ws-abac", idle_hibernate_s=10.0)
    mgr.hibernate_sandbox(sbx["sandbox_id"], workspace_id="ws-abac")

    get_abac_policy_engine().upsert_policy(
        workspace_id="ws-abac",
        name="deny-resume",
        effect="deny",
        conditions={"action": "sandbox:resume"},
    )

    # Also test list_idle_hibernate_candidates SQL query + Hibernator distributed wake lock
    sbx_idle = mgr.create_sandbox(driver="local_cow", workspace_id="ws-abac", idle_hibernate_s=5.0)
    future_ts = float(sbx_idle["last_activity_at"]) + 6.0
    cands = mgr.list_idle_hibernate_candidates(now=future_ts)
    assert any(c["sandbox_id"] == sbx_idle["sandbox_id"] for c in cands)
    hib_list = get_sandbox_hibernator().hibernate_idle_sandboxes(now=future_ts)
    assert any(h["sandbox_id"] == sbx_idle["sandbox_id"] for h in hib_list)

    # Distributed lock acquisition on ensure_awake
    lock_calls: list[tuple[str, str]] = []

    class _FakeAdapter:
        def acquire(self, name: str, *, owner: str, ttl_s: float = 30.0) -> bool:
            lock_calls.append(("acquire", name))
            return True

        def release(self, name: str, *, owner: str) -> bool:
            lock_calls.append(("release", name))
            return True

    import openprogram.state.backend_adapter as ba_mod

    monkeypatch.setattr(ba_mod, "distributed_coordination_enabled", lambda: True)
    monkeypatch.setattr(ba_mod, "get_state_backend_adapter", lambda: _FakeAdapter())
    woke = get_sandbox_hibernator().ensure_awake(sbx_idle["sandbox_id"], workspace_id="ws-abac")
    assert woke["woke"] is True
    assert lock_calls == [
        ("acquire", f"sandbox:wake:{sbx_idle['sandbox_id']}"),
        ("release", f"sandbox:wake:{sbx_idle['sandbox_id']}"),
    ]

    # Route tests: ABAC 403 on resume + orphan forked sandbox cleanup on fork_execution_live error
    app = FastAPI()
    exec_store = ExecutionStore(mgr._store.db_path.parent / "exec_21f2.sqlite")
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: exec_store)
    _routes_sandboxes.register(app)
    _routes_lifecycle.register(app)
    hdrs = {"Authorization": f"Bearer {tok}", "Host": "127.0.0.1:18100"}

    # Capture checkpoint before testing fork-live cleanup against nonexistent execution
    hib_res = mgr.hibernate_sandbox(sbx_idle["sandbox_id"], workspace_id="ws-abac")
    ckpt_id = str(hib_res["checkpoint"]["checkpoint_id"])

    with TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100") as client:
        r_res = client.post(f"/api/sandboxes/{sbx['sandbox_id']}/resume", headers=hdrs, json={})
        assert r_res.status_code == 403

        before_ids = {s["sandbox_id"] for s in mgr.list_sandboxes(workspace_id="ws-abac", limit=500) if s["status"] != "deleted"}
        r_fork = client.post(
            "/api/executions/missing-exec-id/fork-live",
            headers=hdrs,
            json={"fork_at_step": 0, "sandbox_checkpoint_id": ckpt_id},
        )
        assert r_fork.status_code == 404
        after_ids = {s["sandbox_id"] for s in mgr.list_sandboxes(workspace_id="ws-abac", limit=500) if s["status"] != "deleted"}
        assert after_ids == before_ids


def test_wave21f_2_speculative_search_no_failed_winner_cleanup_budget_and_auth():
    # 1. branch_selector NEVER promotes failed/pruned/cancelled branches
    rep = select_winning_branch(
        "fix tests",
        [
            BranchCandidate(branch_id="b1", model_id="m1", output_text="bad", status="failed", verifier_passed=True, verifier_score=1.0),
            BranchCandidate(branch_id="b2", model_id="m2", output_text="", status="pruned", verifier_score=0.9),
            BranchCandidate(branch_id="b3", model_id="m3", output_text="", status="cancelled", verifier_score=0.8),
        ],
    )
    assert rep.winning_branch_id is None
    assert rep.reason == "no_surviving_branches"
    assert len(rep.rankings) == 3

    # 2. Orchestrator: sandbox_deleter cleans non-promoted sandboxes + budget overrun cancels siblings + cross-worker DB cancel stops beam
    orch = SpeculativeSearchOrchestrator(store=SpeculativeRunStore())
    deleted: list[tuple[str, str]] = []

    async def _run_orch() -> None:
        counter = {"i": 0}
        hold_ev = asyncio.Event()

        async def _forker(ctx: dict[str, Any]) -> dict[str, Any]:
            counter["i"] += 1
            return {"sandbox": {"sandbox_id": f"sbx_br_{counter['i']}", "workspace_id": ctx["workspace_id"]}}

        async def _exec(ctx: dict[str, Any]) -> BranchExecutionResult:
            if ctx["branch_index"] == 0:
                await asyncio.sleep(0)
                return BranchExecutionResult(
                    output_text="winner",
                    verifier_passed=True,
                    verifier_score=0.95,
                    cost_usd=2.0,
                )
            await hold_ev.wait()
            return BranchExecutionResult(
                output_text="slow",
                verifier_passed=True,
                verifier_score=0.5,
                cost_usd=2.0,
            )

        out = await orch.run_search(
            {
                "prompt": "budget test",
                "strategy": "best_of_n",
                "n_branches": 3,
                "max_concurrency": 3,
                "max_budget_usd": 1.0,
                "auto_apply_winner": True,
                "base_sandbox_id": "sbx_root",
            },
            workspace_id="ws-spec",
            executor=_exec,
            sandbox_forker=_forker,
            sandbox_deleter=lambda sbx_id, ws: deleted.append((sbx_id, ws)),
        )
        win_id = out["run"]["winning_branch_id"]
        assert win_id is not None
        win_sbx = next(b["sandbox_id"] for b in out["branches"] if b["branch_id"] == win_id)
        assert all(sid != win_sbx for sid, _ in deleted)
        assert len(deleted) >= 1
        assert any(b["status"] == "pruned" and b["prune_reason"] == "budget_exceeded" for b in out["branches"])

        # Cross-worker DB cancel stops depth-2 beam expansion
        async def _cancel_beam_exec(ctx: dict[str, Any]) -> BranchExecutionResult:
            if ctx["depth"] == 0 and ctx["branch_index"] == 0:
                orch.store().update_run(ctx["search_id"], status="cancelled")
            return BranchExecutionResult(output_text="d0", verifier_passed=True, verifier_score=0.8, cost_usd=0.01)

        out_beam = await orch.run_search(
            {
                "prompt": "cross worker cancel",
                "strategy": "beam_tree_search",
                "n_branches": 2,
                "beam_width": 1,
                "max_depth": 3,
            },
            workspace_id="ws-spec",
            executor=_cancel_beam_exec,
        )
        assert out_beam["run"]["status"] == "cancelled"
        assert all(b["depth"] == 0 for b in out_beam["branches"])
        assert out_beam["run"]["winning_branch_id"] is None

    asyncio.run(_run_orch())

    # 3. Route scope & 413 checks: executions:write alone cannot fork sandbox or claim mesh placement
    keys = get_api_key_store()
    tok_exec_only = keys.issue_key("exec-only", role="member", scopes=["executions:write", "executions:read"], workspace_id="ws-spec")[0]
    tok_exec_sbx = keys.issue_key("exec-sbx", role="member", scopes=["executions:write", "executions:read", "sandboxes:write"], workspace_id="ws-spec")[0]
    app = FastAPI()
    _routes_speculative.register(app)

    with TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100") as client:
        r_no_sbx = client.post(
            "/api/executions/speculative",
            headers={"Authorization": f"Bearer {tok_exec_only}", "Host": "127.0.0.1:18100"},
            json={"prompt": "hi", "base_sandbox_id": "sbx_secret"},
        )
        assert r_no_sbx.status_code == 403

        r_no_mesh = client.post(
            "/api/executions/speculative",
            headers={"Authorization": f"Bearer {tok_exec_sbx}", "Host": "127.0.0.1:18100"},
            json={"prompt": "hi", "placement": {"min_gpu_count": 1}},
        )
        assert r_no_mesh.status_code == 403

        oversized = "x" * (260 * 1024)
        r_big = client.post(
            "/api/executions/speculative",
            headers={"Authorization": f"Bearer {tok_exec_only}", "Host": "127.0.0.1:18100", "Content-Type": "application/json"},
            content=json.dumps({"prompt": oversized}).encode("utf-8"),
        )
        assert r_big.status_code == 413


def test_wave21f_2_bandit_disabled_policy_oneshot_feedback_and_sql_savings(monkeypatch: pytest.MonkeyPatch):
    # 1. Explicitly disabled workspace policy disables bandit selection
    st = get_bandit_routing_store()
    st.upsert_policy("ws-dis", enabled=False)
    router = get_bandit_model_router()
    assert router.select_route(workspace_id="ws-dis", prompt_text="hello") is None

    # 2. One-shot feedback preserves true tier & credits escalated final_model arm; duplicate raises 409
    st.upsert_policy(
        "ws-fb",
        enabled=True,
        tiers=[
            CascadeTierArm(arm_id="free:local", model="local-7b", tier="free_mesh", unit_cost_per_1k=0.0, quality_prior=0.7, max_complexity=0.5, is_mesh_gpu=True),
            CascadeTierArm(arm_id="front:pro", model="pro-1", tier="frontier", unit_cost_per_1k=0.015, quality_prior=0.95, max_complexity=1.0),
        ],
    )
    st.get_or_init_arm("ws-fb", "free:local", model="local-7b", tier="free_mesh")
    st.get_or_init_arm("ws-fb", "front:pro", model="pro-1", tier="frontier")
    rec = st.record_decision(
        CascadeDecisionRecord(
            decision_id="crd_fb_1",
            workspace_id="ws-fb",
            endpoint="/v1/chat/completions",
            requested_model="auto",
            selected_arm_id="free:local",
            selected_model="local-7b",
            final_model="pro-1",
            escalated=True,
            escalation_reason="low_confidence",
            complexity_score=0.4,
            complexity_bucket="moderate",
            features=[0.2] * 8,
            actual_cost_usd=0.015,
            baseline_cost_usd=0.015,
            cost_saved_usd=0.0,
            latency_ms=120.0,
        )
    )
    st.record_decision(
        CascadeDecisionRecord(
            decision_id="crd_fb_2",
            workspace_id="ws-fb",
            endpoint="/v1/chat/completions",
            requested_model="auto",
            selected_arm_id="free:local",
            selected_model="local-7b",
            final_model="local-7b",
            escalated=False,
            escalation_reason="",
            complexity_score=0.1,
            complexity_bucket="trivial",
            features=[0.1] * 8,
            actual_cost_usd=0.0,
            baseline_cost_usd=0.01,
            cost_saved_usd=0.01,
            latency_ms=40.0,
        )
    )
    fb_out = router.submit_feedback(rec.decision_id, workspace_id="ws-fb", quality_score=0.9, accepted=True)
    assert fb_out is not None
    assert fb_out.feedback_submitted_at is not None
    arms = {a.arm_id: a for a in st.list_arms("ws-fb")}
    assert arms["front:pro"].pulls == 1
    assert arms["front:pro"].tier == "frontier"
    assert arms["free:local"].pulls == 0
    with pytest.raises(DuplicateFeedbackError):
        router.submit_feedback(rec.decision_id, workspace_id="ws-fb", quality_score=0.5)

    # SQL savings_summary matches exact totals & breakdowns
    sav = st.savings_summary("ws-fb")
    assert sav["total_decisions"] == 2
    assert sav["escalated_count"] == 1
    assert sav["by_complexity_bucket"]["moderate"]["escalated"] == 1
    assert sav["by_final_model"]["pro-1"]["count"] == 1
    assert sav["by_final_model"]["local-7b"]["cost_saved_usd"] == pytest.approx(0.01)

    # Simulate rejects >50 prompts even with policy_override & NaN/bad fields return 400
    keys = get_api_key_store()
    tok = keys.issue_key("fb-adm", role="admin", workspace_id="ws-fb")[0]
    app = FastAPI()
    _routes_routing.register(app)
    hdrs = {"Authorization": f"Bearer {tok}", "Host": "127.0.0.1:18100"}
    with TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100") as client:
        # Duplicate via HTTP returns 409
        r_dup = client.post(
            "/api/routing/cascade/feedback",
            headers=hdrs,
            json={"workspace_id": "ws-fb", "decision_id": rec.decision_id, "quality_score": 0.8},
        )
        assert r_dup.status_code == 409
        r_sim_bad = client.post(
            "/api/routing/cascade/simulate",
            headers=hdrs,
            json={"workspace_id": "ws-fb", "prompts": ["hi"], "policy": {"alpha": -5.0, "tiers": [{"arm_id": "a", "model": "m", "tier": "fast"}]}},
        )
        assert r_sim_bad.status_code == 400
    with pytest.raises(ValueError, match="at most 50"):
        router.simulate("ws-fb", ["p"] * 51, policy_override=st.get_policy("ws-fb"))

    # 3. Cache hit finalization + soft-budget downgrade sync on /v1/chat/completions
    from openprogram.runtime.agent_registry import manager
    import openprogram.runtime.conversation.turn_admission.owner_turn as owner_turn_mod
    import openprogram.state.store.session.conversation_work as conv_work_mod

    specs = {
        "fast-agent": manager.AgentSpec(id="fast-agent", name="Fast", default=True, created_at=1.0),
        "cheap-agent": manager.AgentSpec(id="cheap-agent", name="Cheap", default=False, created_at=2.0),
        "frontier-agent": manager.AgentSpec(id="frontier-agent", name="Frontier", default=False, created_at=3.0),
    }
    monkeypatch.setattr(manager, "list_ids", lambda: list(specs.keys()))
    monkeypatch.setattr(manager, "get", lambda aid: specs.get(aid))
    monkeypatch.setattr(manager, "get_default", lambda: specs["fast-agent"])

    async def _pass_run(conv_id, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def _turn(session_id, agent_id, text, **kwargs):
        on_done = kwargs.get("on_done")
        if callable(on_done):
            on_done(SimpleNamespace(final_text="not-json", error_message=None, stop_reason="stop", usage={"cost_usd": 0.001}))
        return "exec-sync-1"

    monkeypatch.setattr(conv_work_mod, "run_for_conversation", _pass_run)
    monkeypatch.setattr(owner_turn_mod, "start_owner_turn", _turn)
    monkeypatch.setattr(_routes_openai, "_new_conversation", lambda ag, authority=None: f"sess-{ag}")

    oh = get_org_hierarchy_store()
    oh.create_org("org-sync", "Org Sync")
    oh.create_workspace("ws-sync", "org-sync", "Workspace Sync")
    st.upsert_policy(
        "ws-sync",
        enabled=True,
        max_cascades=2,
        tiers=[
            CascadeTierArm(arm_id="fast:fast-agent", model="fast-agent", tier="fast", unit_cost_per_1k=0.002, quality_prior=0.8, max_complexity=0.8),
            CascadeTierArm(arm_id="frontier:frontier-agent", model="frontier-agent", tier="frontier", unit_cost_per_1k=0.02, quality_prior=0.95, max_complexity=1.0),
        ],
        frontier_baseline_model="frontier-agent",
        frontier_baseline_cost_per_1k=0.02,
    )
    gw_tok = keys.issue_key("sync-mem", role="member", org_id="org-sync", workspace_id="ws-sync")[0]
    gw_hdrs = {"Authorization": f"Bearer {gw_tok}"}

    gw_app = FastAPI()
    _routes_anthropic.register(gw_app)
    _routes_openai.register(gw_app)

    # First check cache hit finalizes decision outcome
    get_gateway_response_cache().set_enabled(True)
    with TestClient(OwnerAuthMiddleware(gw_app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100") as client:
        r_miss = client.post(
            "/v1/chat/completions",
            headers=gw_hdrs,
            json={"model": "auto", "messages": [{"role": "user", "content": "Cacheable greeting"}]},
        )
        assert r_miss.status_code == 200
        r_hit = client.post(
            "/v1/chat/completions",
            headers=gw_hdrs,
            json={"model": "auto", "messages": [{"role": "user", "content": "Cacheable greeting"}]},
        )
        assert r_hit.status_code == 200
        assert r_hit.headers.get("x-openprogram-cache") == "HIT"
        hit_did = r_hit.headers["x-openprogram-routing-decision"]
        hit_dec = st.get_decision(hit_did, workspace_id="ws-sync")
        assert hit_dec is not None and hit_dec.escalation_reason == "cache_hit" and hit_dec.quality_score == 1.0

        # Next simulate soft-budget downgrade to cheap-agent -> no escalation even with json_object & header synced
        monkeypatch.setattr(
            get_spend_circuit_breaker(),
            "evaluate_budget_action",
            lambda **kw: {"action": "downgrade", "target_model": "cheap-agent", "remaining_usd": 0.25},
        )
        r_dg = client.post(
            "/v1/chat/completions",
            headers={**gw_hdrs, "Cache-Control": "no-cache"},
            json={
                "model": "auto",
                "response_format": {"type": "json_object"},
                "messages": [{"role": "user", "content": "Soft budget test"}],
            },
        )
        assert r_dg.status_code == 200
        assert r_dg.headers["x-openprogram-routing-budget-downgraded"] == "1"
        assert r_dg.headers["x-openprogram-routing-model"] == "cheap-agent"
        assert r_dg.headers["x-openprogram-routing-escalated"] == "false"


def test_wave21f_2_sdk_v2_parity_and_postgres_ddl():
    # 1. PostgreSQL DDL validation across SandboxImageStore & BanditRoutingStore
    for ddl in (_IMG_SQL_V1_POSTGRES, _IMG_SQL_V2_POSTGRES, _BANDIT_SQL_POSTGRES_V1, _BANDIT_SQL_POSTGRES_V2):
        assert " REAL " not in ddl and " REAL," not in ddl and " REAL;" not in ddl
        if "CREATE TABLE" in ddl:
            assert "DOUBLE PRECISION" in ddl
    assert "IF NOT EXISTS" in _IMG_SQL_V2_POSTGRES
    assert "IF NOT EXISTS" in _BANDIT_SQL_POSTGRES_V2

    pg_for_update = _translate_sql_to_postgres(
        "SELECT * FROM routing_bandit_arms WHERE workspace_id = ? AND arm_id = ? FOR UPDATE"
    )
    assert "FOR UPDATE" in pg_for_update and "%s" in pg_for_update

    # 2. AsyncOpenProgram & OpenProgram parity across all 6 new methods + updated params
    auth = _auth_state()
    tok = auth.token
    mgr = get_sandbox_manager()
    sbx = mgr.create_sandbox(driver="local_cow", workspace_id="ws-sdk")
    hib = mgr.hibernate_sandbox(sbx["sandbox_id"], workspace_id="ws-sdk")
    ckpt_id = str(hib["checkpoint"]["checkpoint_id"])

    app = FastAPI()
    _routes_sandboxes.register(app)
    _routes_mesh_compute.register(app)
    _routes_mesh_fabric.register(app)
    wrapped = OwnerAuthMiddleware(app, auth_state=auth)
    hdrs = {"Authorization": f"Bearer {tok}", "Host": "127.0.0.1:18100"}

    class _Conn:
        async def http(self, method: str, path: str, body: dict[str, Any] | None = None):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=wrapped),
                base_url="http://127.0.0.1:18100",
            ) as hx:
                res = await hx.request(method, path, json=body, headers=hdrs)
                assert 200 <= res.status_code < 300, f"{method} {path} -> {res.status_code}: {res.text}"
                return res.json()

    async def _run_async() -> str:
        sdk = AsyncOpenProgram(url="http://127.0.0.1:18100", token=tok)
        sdk._connected = lambda: asyncio.sleep(0, result=_Conn())  # type: ignore[method-assign]

        ckpts = await sdk.list_sandbox_checkpoints(sbx["sandbox_id"])
        assert any(c["checkpoint_id"] == ckpt_id for c in ckpts)

        resumed = await sdk.resume_sandbox(sbx["sandbox_id"], checkpoint_id=ckpt_id)
        assert resumed["woke"] is True

        built = await sdk.build_sandbox_image("sdk-img", {"base": "python:3.12-slim"}, workspace_id="ws-sdk")
        iid = built["image"]["image_id"]
        fetched = await sdk.get_sandbox_image(iid)
        assert fetched["image_id"] == iid

        push = await sdk.mesh_compute_telemetry_push({"cpu_cores": 8, "ram_total_mb": 16384, "ram_free_mb": 8192})
        assert push["telemetry"]["cpu_cores"] == 8

        leases = await sdk.mesh_compute_leases(workspace_id="ws-sdk")
        assert isinstance(leases, list)

        reg = await sdk.mesh_relay_register("https://relay.example.com:8443", region="us-west", rtt_ms=12.5)
        assert reg["relay"]["region"] == "us-west"
        rlys = await sdk.mesh_relays()
        assert any(r["region"] == "us-west" for r in rlys["relays"])
        return iid

    iid = asyncio.run(_run_async())

    sync_sdk = OpenProgram(url="http://127.0.0.1:18100", token=tok)
    sync_sdk._client._connected = lambda: asyncio.sleep(0, result=_Conn())  # type: ignore[method-assign]
    try:
        assert len(sync_sdk.sandboxes.list_checkpoints(sbx["sandbox_id"])) >= 1
        assert sync_sdk.sandboxes.images.get(iid)["image_id"] == iid
        assert sync_sdk.sandboxes.images.build("sdk-img", {"base": "python:3.12-slim"}, workspace_id="ws-sdk")["deduplicated"] is True
        assert sync_sdk.sandboxes.resume(sbx["sandbox_id"], checkpoint_id=ckpt_id)["sandbox"]["sandbox_id"] == sbx["sandbox_id"]
        assert isinstance(sync_sdk.mesh.compute.list_leases(), list)
        assert sync_sdk.mesh.compute.push_telemetry({"cpu_cores": 8})["telemetry"]["cpu_cores"] == 8
        assert sync_sdk.mesh.relays.register("https://relay2.example.com:8443", region="eu")["relay"]["region"] == "eu"
        assert len(sync_sdk.mesh.relays.list()["relays"]) >= 2
    finally:
        sync_sdk.close()
