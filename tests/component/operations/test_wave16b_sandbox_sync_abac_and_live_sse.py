"""Wave 16B tests: Sandbox File Sync + Warm-Pool Auto-Scaler, ABAC Policy Engine & Cross-Worker Live SSE."""
from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.host.backend.docker import DockerWarmPool, reset_docker_warm_pool
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.execution import sandboxes as _routes_sandboxes
from openprogram.interfaces.server.routes.execution import swarms as _routes_swarms
from openprogram.interfaces.server.routes.execution import workflows as _routes_workflows
from openprogram.interfaces.server.routes.identity import policies as _routes_policies
from openprogram.operations.sandbox_manager import reset_sandbox_manager
from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import (
    SwarmTaskOutcome,
    SwarmTaskSpec,
    get_swarm_orchestrator,
    reset_swarm_orchestrator,
)
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    get_workflow_engine,
    reset_workflow_engine,
)
from openprogram.runtime.execution.workflows import StepDefinition
from openprogram.runtime.permissions import policy as perm_policy
from openprogram.state.abac_policy import (
    get_abac_policy_engine,
    reset_abac_policy_engine,
)
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
    reset_state_backend_adapter,
)
from openprogram.state.safeguards.dlp import DLPPolicy, get_dlp_engine, reset_dlp_engine
from openprogram.state.live_events import (
    LiveEventBus,
    reset_live_event_bus,
)
from openprogram.state.secrets.vault import reset_secret_vault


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
def _clean_wave16b_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_sandbox_manager()
    reset_docker_warm_pool()
    reset_abac_policy_engine()
    reset_live_event_bus()
    reset_dlp_engine()
    reset_secret_vault()
    reset_api_key_store()
    reset_swarm_orchestrator()
    reset_workflow_engine()
    reset_state_backend_adapter()
    yield
    reset_sandbox_manager()
    reset_docker_warm_pool()
    reset_abac_policy_engine()
    reset_live_event_bus()
    reset_dlp_engine()
    reset_secret_vault()
    reset_api_key_store()
    reset_swarm_orchestrator()
    reset_workflow_engine()
    reset_state_backend_adapter()


def test_sandbox_file_sync_traversal_symlink_isolation_and_secret_dlp_scrubbing(tmp_path: Path):
    app = FastAPI()
    _routes_sandboxes.register(app)
    keys = get_api_key_store()
    tok_a = keys.issue_key(
        "sbx-a", scopes=("sandboxes:read", "sandboxes:write", "sandboxes:manage"), workspace_id="ws-a"
    )[0]
    tok_b = keys.issue_key(
        "sbx-b", scopes=("sandboxes:read", "sandboxes:write", "sandboxes:manage"), workspace_id="ws-b"
    )[0]
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    sbx = client.post(
        "/api/sandboxes",
        headers={"Authorization": f"Bearer {tok_a}"},
        json={"driver": "local_cow", "workspace_id": "ws-a"},
    ).json()["sandbox"]
    sbx_id = sbx["sandbox_id"]
    workdir = Path(sbx["workdir"])

    # Enable redact DLP policy for ws-a and register a real secret binding
    dlp = get_dlp_engine()
    dlp.set_policy(
        DLPPolicy(enabled=True, mode="redact"),
        workspace_id="ws-a",
    )
    from openprogram.operations.sandbox_manager import get_sandbox_manager

    real_secret = "ghp_Wave16bVerySecretToken9876543210"
    placeholders = get_sandbox_manager().register_sandbox_credentials(
        sbx_id,
        [{"name": "GH_TOKEN", "value": real_secret, "allowed_hosts": ["api.github.com"]}],
        workspace_id="ws-a",
    )
    assert "GH_TOKEN" in placeholders

    # 1) Write & list & read normal file containing both secret + API key pattern
    content = f"token={real_secret}\nopenai=sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890\n"
    wr = client.put(
        f"/api/sandboxes/{sbx_id}/files",
        headers={"Authorization": f"Bearer {tok_a}"},
        json={"path": "src/config.env", "content": content},
    )
    assert wr.status_code == 200, wr.text
    assert wr.json()["path"] == "src/config.env"

    lst = client.get(
        f"/api/sandboxes/{sbx_id}/files/list?path=src",
        headers={"Authorization": f"Bearer {tok_a}"},
    )
    assert lst.status_code == 200, lst.text
    assert [e["path"] for e in lst.json()["entries"]] == ["src/config.env"]

    rd = client.get(
        f"/api/sandboxes/{sbx_id}/files?path=src/config.env",
        headers={"Authorization": f"Bearer {tok_a}"},
    )
    assert rd.status_code == 200, rd.text
    body = rd.json()
    assert body["credential_redacted"] is True
    assert real_secret not in (body["text"] or "")
    decoded_b64 = base64.b64decode(body["content_b64"]).decode("utf-8")
    assert real_secret not in decoded_b64
    assert "sk-proj-" not in decoded_b64

    # 2) Traversal and symlink escape rejection
    assert (
        client.put(
            f"/api/sandboxes/{sbx_id}/files",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={"path": "../../etc/passwd", "content": "bad"},
        ).status_code
        == 403
    )
    outside = tmp_path / "outside.txt"
    outside.write_text("host-secret", encoding="utf-8")
    (workdir / "escape_link.txt").symlink_to(outside)
    assert (
        client.get(
            f"/api/sandboxes/{sbx_id}/files?path=escape_link.txt",
            headers={"Authorization": f"Bearer {tok_a}"},
        ).status_code
        == 403
    )

    # 3) Cross-workspace isolation
    assert (
        client.get(
            f"/api/sandboxes/{sbx_id}/files?path=src/config.env",
            headers={"Authorization": f"Bearer {tok_b}"},
        ).status_code
        == 404
    )


def test_docker_warm_pool_autoscaler_and_owner_only_rest_routes():
    now_box = [100.0]
    pool = DockerWarmPool(max_warm=2, ttl_s=60.0, clock=lambda: now_box[0])
    cfg = pool.configure_profile("py312", min_warm=1, max_warm=5, idle_ttl_s=30.0)
    assert cfg["max_warm"] == 5

    counter = [0]
    destroyed: list[str] = []

    def _create() -> str:
        counter[0] += 1
        return f"cid-{counter[0]}"

    def _destroy(ids: list[str]) -> None:
        destroyed.extend(ids)

    # 1) Scale up to min_warm=1
    rec1 = pool.reconcile_pool("py312", creator=_create, destroyer=_destroy)
    assert rec1["desired"] == 1 and rec1["after"] == 1

    # 2) Simulate burst of 4 acquisitions -> desired rises to min(5, 1 + ceil(4*0.5)) = 3
    for _ in range(4):
        cid = pool.acquire("py312", creator=_create, destroyer=_destroy)
        assert cid is not None
    assert pool.desired_warm_count("py312") == 3
    rec2 = pool.reconcile_pool("py312", creator=_create, destroyer=_destroy)
    assert rec2["after"] == 3

    # 3) Advance past 60s window + 30s idle TTL -> scale back down to min_warm=1
    now_box[0] += 65.0
    assert pool.desired_warm_count("py312") == 1
    rec3 = pool.reconcile_pool("py312", creator=_create, destroyer=_destroy)
    assert rec3["after"] == 1
    assert len(rec3["evicted"]) == 2
    assert len(destroyed) == 2

    # 4) REST routes: owner can configure warm pool, scoped workspace caller gets 403
    state = _auth_state()
    app = FastAPI()
    _routes_sandboxes.register(app)
    tok_owner = get_api_key_store().issue_key("owner-wp", scopes=("*",), workspace_id="default")[0]
    tok_scoped = get_api_key_store().issue_key("sc", scopes=("sandboxes:write", "sandboxes:read"), workspace_id="ws-1")[0]
    client = TestClient(OwnerAuthMiddleware(app, auth_state=state), base_url="http://127.0.0.1:18100")

    assert (
        client.put(
            "/api/sandboxes/warm-pool/config",
            headers={"Authorization": f"Bearer {tok_scoped}"},
            json={"profile_key": "node22", "min_warm": 1, "max_warm": 3},
        ).status_code
        == 403
    )
    ok_cfg = client.put(
        "/api/sandboxes/warm-pool/config",
        headers={"Authorization": f"Bearer {tok_owner}"},
        json={"profile_key": "node22", "min_warm": 1, "max_warm": 3, "idle_ttl_s": 120.0},
    )
    assert ok_cfg.status_code == 200, ok_cfg.text
    assert (
        client.get("/api/sandboxes/warm-pool/status", headers={"Authorization": f"Bearer {tok_scoped}"}).status_code
        == 403
    )
    st = client.get("/api/sandboxes/warm-pool/status", headers={"Authorization": f"Bearer {tok_owner}"})
    assert st.status_code == 200
    assert "node22" in st.json()["configs"]


def test_abac_policy_engine_rest_and_live_enforcement_in_tools_and_sandboxes():
    app = FastAPI()
    _routes_policies.register(app)
    _routes_sandboxes.register(app)
    keys = get_api_key_store()
    tok_admin = keys.issue_key(
        "pol-admin",
        scopes=("policies:read", "policies:write", "sandboxes:write", "sandboxes:manage"),
        workspace_id="ws-abac",
    )[0]
    tok_other = keys.issue_key("pol-other", scopes=("policies:read", "policies:write"), workspace_id="ws-other")[0]
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    # 1) Create deny rule for heavy docker sandboxes (> 2048 MB) and require_approval rule for bash glob
    r1 = client.post(
        "/api/policies",
        headers={"Authorization": f"Bearer {tok_admin}"},
        json={
            "name": "deny-oversize-docker",
            "effect": "deny",
            "priority": 200,
            "reason": "memory_mb cap for ws-abac",
            "conditions": {
                "all_of": [
                    {"action": {"eq": "sandbox:create"}},
                    {"resource.driver": {"eq": "docker"}},
                    {"resource.memory_mb": {"gt": 2048}},
                ]
            },
        },
    )
    assert r1.status_code == 200, r1.text

    # Explicit-deny-wins over higher-priority allow rule
    client.post(
        "/api/policies",
        headers={"Authorization": f"Bearer {tok_admin}"},
        json={
            "name": "allow-docker",
            "effect": "allow",
            "priority": 900,
            "conditions": {"action": {"eq": "sandbox:create"}, "resource.driver": {"eq": "docker"}},
        },
    )

    sim = client.post(
        "/api/policies/evaluate",
        headers={"Authorization": f"Bearer {tok_admin}"},
        json={"action": "sandbox:create", "resource": {"driver": "docker", "memory_mb": 4096}},
    )
    assert sim.status_code == 200
    assert sim.json()["effect"] == "deny"
    assert sim.json()["matched_rule_name"] == "deny-oversize-docker"

    # Cross-workspace isolation on /api/policies GET & DELETE
    assert client.get("/api/policies", headers={"Authorization": f"Bearer {tok_other}"}).json()["policies"] == []
    pol_id = r1.json()["policy"]["policy_id"]
    assert client.delete(f"/api/policies/{pol_id}", headers={"Authorization": f"Bearer {tok_other}"}).status_code == 404

    # Live POST /api/sandboxes blocked by ABAC (403 abac_policy_denied)
    blocked_sbx = client.post(
        "/api/sandboxes",
        headers={"Authorization": f"Bearer {tok_admin}"},
        json={"driver": "docker", "memory_mb": 4096},
    )
    assert blocked_sbx.status_code == 403
    assert blocked_sbx.json()["error"] == "abac_policy_denied"

    # 2) Live permission_decision enforcement (require_approval & deny)
    eng = get_abac_policy_engine()
    eng.upsert_policy(
        workspace_id="ws-abac",
        name="approve-shell-tools",
        effect="require_approval",
        priority=150,
        conditions={"action": {"eq": "tool:execute"}, "resource.tool": {"glob": "bash*"}},
        reason="ABAC requires manual approval for bash tools",
    )
    eng.upsert_policy(
        workspace_id="ws-abac",
        name="deny-rm-write",
        effect="deny",
        priority=300,
        conditions={"action": {"eq": "tool:execute"}, "resource.tool": {"eq": "delete_file"}},
        reason="delete_file forbidden by ABAC",
    )

    fake_req = SimpleNamespace(
        session_id="sess-abac",
        source="user",
        permission_mode="acceptEdits",
        permission_rules=(),
        authority={"workspace_id": "ws-abac", "role": "member", "principal_id": "u1"},
    )
    dec_bash = perm_policy.permission_decision(SimpleNamespace(name="bash_exec"), fake_req, {"cmd": "ls"})
    assert dec_bash.outcome in {"ask", "deny"}

    dec_del = perm_policy.permission_decision(SimpleNamespace(name="delete_file"), fake_req, {"path": "x"})
    assert dec_del.outcome == "deny"


def test_cross_worker_live_pubsub_and_workflow_swarm_sse_streams(tmp_path: Path):
    # 1) Cross-worker LiveEventBus sharing LocalSQLiteStateAdapter
    shared_adapter = LocalSQLiteStateAdapter(tmp_path / "shared_pubsub.db")
    try:
        bus_w1 = LiveEventBus(adapter=shared_adapter)
        bus_w2 = LiveEventBus(adapter=shared_adapter)

        seq1 = bus_w1.publish("chan:1", "step.started", {"step": "a"}, workspace_id="ws-sse")
        seq2 = bus_w1.publish("chan:1", "step.completed", {"step": "a", "done": True}, workspace_id="ws-sse")
        assert seq2 > seq1

        async def _consume_worker2_resume() -> list[str]:
            frames: list[str] = []
            async for frame in bus_w2.stream_sse("chan:1", after_seq=seq1, once=True):
                frames.append(frame)
            return frames

        resumed = asyncio.run(_consume_worker2_resume())
        assert len(resumed) == 1
        assert f"id: {seq2}" in resumed[0]
        assert "event: step.completed" in resumed[0]
    finally:
        shared_adapter.close()

    # 2) Live workflow & swarm SSE routes with real execution events & cursor resume
    app = FastAPI()
    _routes_workflows.register(app)
    _routes_swarms.register(app)
    keys = get_api_key_store()
    tok_ws = keys.issue_key(
        "sse-ws",
        scopes=("workflows:read", "workflows:run", "chat:read", "chat:write", "read:*"),
        workspace_id="ws-sse",
    )[0]
    tok_other = keys.issue_key(
        "sse-other",
        scopes=("workflows:read", "chat:read", "read:*"),
        workspace_id="ws-other",
    )[0]
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    # Run a real workflow
    wf_engine = get_workflow_engine()
    wf_engine.registry.register(
        WorkflowDefinition(
            name="echo_wf",
            steps_factory=lambda inp: [
                StepDefinition(name="s1", fn=lambda ctx: {"echo": ctx["msg"]}),
            ],
        )
    )
    run_rec = asyncio.run(
        wf_engine.start("echo_wf", input_data={"msg": "hi"}, session_id="sess-sse", workspace_id="ws-sse")
    )
    assert run_rec.status == "completed"

    wf_sse = client.get(
        f"/api/workflows/runs/{run_rec.execution_id}/stream?once=true",
        headers={"Authorization": f"Bearer {tok_ws}"},
    )
    assert wf_sse.status_code == 200, wf_sse.text
    assert "event: workflow_started" in wf_sse.text
    assert "event: workflow_completed" in wf_sse.text

    # Resume with Last-Event-ID: 1 -> skips seq 1 ("workflow_started") and yields "workflow_completed"
    wf_resumed = client.get(
        f"/api/workflows/runs/{run_rec.execution_id}/stream?once=true",
        headers={"Authorization": f"Bearer {tok_ws}", "Last-Event-ID": "1"},
    )
    assert wf_resumed.status_code == 200
    assert "event: workflow_started" not in wf_resumed.text
    assert "event: workflow_completed" in wf_resumed.text

    # Cross-session isolation -> 403
    assert (
        client.get(
            f"/api/workflows/runs/{run_rec.execution_id}/stream?once=true",
            headers={"Authorization": f"Bearer {tok_other}"},
        ).status_code
        == 403
    )

    # Run a real swarm
    orch = get_swarm_orchestrator()
    sw_rec = orch.create_swarm(
        project_id="proj-1",
        workspace_id="ws-sse",
        tasks=[SwarmTaskSpec(task_id="t1", title="Do work", prompt="Run step")],
    )

    async def _sw_exec(spec: SwarmTaskSpec, _ctx: dict[str, Any]) -> SwarmTaskOutcome:
        return SwarmTaskOutcome(task_id=spec.task_id, status="completed", output="done", cost_usd=0.01)

    done_sw = asyncio.run(orch.run_swarm(sw_rec.swarm_id, executor=_sw_exec))
    assert done_sw.status == "completed"

    sw_sse = client.get(
        f"/api/swarms/{sw_rec.swarm_id}/stream?once=true",
        headers={"Authorization": f"Bearer {tok_ws}"},
    )
    assert sw_sse.status_code == 200, sw_sse.text
    assert "event: swarm.created" in sw_sse.text
    assert "event: swarm.task.started" in sw_sse.text
    assert "event: swarm.task.completed" in sw_sse.text
    assert "event: swarm.completed" in sw_sse.text

    # Cross-workspace isolation on swarm stream -> 403
    assert (
        client.get(
            f"/api/swarms/{sw_rec.swarm_id}/stream?once=true",
            headers={"Authorization": f"Bearer {tok_other}"},
        ).status_code
        == 403
    )
