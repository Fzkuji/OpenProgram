"""Wave 23D E2E Tests: Non-Bypassable Four-Eyes Quorum Enforcement, Wait Resume & HA Collab PubSub Tailer."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.execution import (
    approvals as _routes_approvals,
    collab as _routes_collab,
)
from openprogram.operations.collab import hub as _hub_mod
from openprogram.operations.collab.hub import DistributedCollabHub, reset_collab_hub
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.control.waits import WaitsOperations
from openprogram.runtime.execution.model import CapabilitySet, CommandKind
from openprogram.runtime.execution.store import _store_for_path, default_store
from openprogram.runtime.execution.waits import DurableWaitStore, WaitStatus
from openprogram.runtime.permissions.approvals.escalation import (
    get_approval_escalation_router,
    reset_approval_escalation_router,
)
from openprogram.runtime.permissions.approvals.quorum import (
    QuorumApprovalEvaluator,
    register_quorum_wait_resume_hook,
    reset_quorum_approval_evaluator,
    reset_quorum_wait_resume_hook,
)
from openprogram.state.abac_policy import get_abac_policy_engine, reset_abac_policy_engine
from openprogram.state.audit_chain import reset_audit_chain_store
from openprogram.state.backend_adapter import LocalSQLiteStateAdapter, reset_state_backend_adapter
from openprogram.state.session_collab import get_session_collab_store, reset_session_collab_store


def _auth_state(port: int = 18100) -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=port,
        allowed_origins=frozenset({f"http://127.0.0.1:{port}"}),
    )


def _owner_headers(auth: OwnerAuthState, port: int = 18100) -> dict[str, str]:
    return {
        "Host": f"127.0.0.1:{port}",
        "Origin": f"http://127.0.0.1:{port}",
        "Authorization": f"Bearer {auth.token}",
    }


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
def _clean_wave23d_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _store_for_path.cache_clear()
    _isolate_home(tmp_path, monkeypatch)
    resets = (
        reset_quorum_wait_resume_hook,
        reset_quorum_approval_evaluator,
        reset_approval_escalation_router,
        reset_abac_policy_engine,
        reset_collab_hub,
        reset_session_collab_store,
        reset_state_backend_adapter,
        reset_audit_chain_store,
        reset_api_key_store,
    )
    for fn in resets:
        fn()
    yield
    for fn in resets:
        fn()
    _store_for_path.cache_clear()


def _create_active_execution_and_wait(
    *,
    execution_id: str,
    session_id: str,
    kind: str = "approval",
    tool: str = "bash",
) -> tuple[Any, DurableWaitStore, Any]:
    est = default_store()
    rev = est.create_revision(manifest={"entrypoint": "chat"})
    exec_rec = est.create_execution(
        execution_id=execution_id,
        run_id=f"run_{execution_id}",
        session_id=session_id,
        revision_id=rev.revision_id,
        capabilities=CapabilitySet(
            pause=True,
            safe_point_kinds=("agent.provider.decision.after",),
            state_schema_version=1,
        ),
    )
    attempts = AttemptStore(est)
    leased, reserved = attempts.lease(
        exec_rec.execution_id,
        expected_version=exec_rec.status_version,
        owner_id="worker-q",
    )
    attempt, exec_active = attempts.activate(
        leased.attempt_id,
        generation=leased.generation,
        expected_execution_version=reserved.status_version,
    )
    wstore = DurableWaitStore(est)
    policy = (
        {"version": 1}
        if kind == "confirm"
        else {"version": 1, "allowed_scopes": ["once"]}
    )
    req_doc = (
        {"prompt": f"Confirm {tool}?", "tool": tool}
        if kind == "confirm"
        else {"tool": tool, "args": {"cmd": "terraform apply"}, "prompt": "Prod deploy"}
    )
    wait = wstore.open_wait(
        execution_id=exec_active.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        kind=kind,
        request=req_doc,
        policy_snapshot=policy,
        expires_at=9_999_999_999,
    )
    return est, wstore, wait


def test_wave23d_non_bypassable_quorum_blocks_direct_wait_answer_and_abac_policy() -> None:
    """Direct WAIT_ANSWER is blocked by PermissionError both when a quorum is pending and under active ABAC four-eyes rules."""
    est, wstore, wait1 = _create_active_execution_and_wait(
        execution_id="exec_nb_1",
        session_id="sess_nb_1",
        kind="approval",
    )
    cstore = get_session_collab_store()
    QuorumApprovalEvaluator(store=cstore, wait_store=wstore).open_quorum(
        approval_id=wait1.wait_id,
        workspace_id="default",
        session_id="sess_nb_1",
        execution_id="exec_nb_1",
        action_summary="terraform apply",
        required_approvals=2,
        created_by="agent",
    )

    exec_cur = est.get_execution("exec_nb_1")
    assert exec_cur is not None
    with pytest.raises(PermissionError, match="quorum_approval_required"):
        wstore.resolve_with_command(
            command_id="cmd_bypass_1",
            execution_id="exec_nb_1",
            expected_version=exec_cur.status_version,
            actor={"kind": "human", "principal_id": "rogue-single-owner"},
            kind=CommandKind.WAIT_ANSWER,
            wait_id=wait1.wait_id,
            generation=wait1.claim_generation,
            answer={"answer": "allow", "scope": "once"},
        )
    assert wstore.get_wait(wait1.wait_id).status is WaitStatus.OPEN

    # WaitsOperations.request_wait_answer also cannot bypass quorum gate
    class _Svc(WaitsOperations):
        def __init__(self, ex: Any) -> None:
            self.executions = ex

    svc = _Svc(est)
    with pytest.raises(PermissionError, match="quorum_approval_required"):
        asyncio.run(
            svc.request_wait_answer(
                command_id="cmd_bypass_ops",
                execution_id="exec_nb_1",
                expected_version=est.get_execution("exec_nb_1").status_version,
                actor={"kind": "human", "principal_id": "rogue-single-owner"},
                wait_id=wait1.wait_id,
                generation=wait1.claim_generation,
                answer={"answer": "allow", "scope": "once"},
            )
        )
    assert wstore.get_wait(wait1.wait_id).status is WaitStatus.OPEN

    # Case 2: No pre-opened quorum record, but ABAC require_approval w/ quorum=2 blocks single-user resolution
    abac = get_abac_policy_engine()
    abac.upsert_policy(
        workspace_id="default",
        name="prod-four-eyes",
        effect="require_approval",
        conditions={"action": {"eq": "bash"}},
        reason="four_eyes quorum=2",
    )
    est2, wstore2, wait2 = _create_active_execution_and_wait(
        execution_id="exec_nb_2",
        session_id="sess_nb_2",
        kind="approval",
        tool="bash",
    )
    with pytest.raises(PermissionError, match="quorum_approval_required"):
        wstore2.resolve_with_command(
            command_id="cmd_bypass_abac",
            execution_id="exec_nb_2",
            expected_version=est2.get_execution("exec_nb_2").status_version,
            actor={"kind": "human", "principal_id": "single-approver"},
            kind=CommandKind.WAIT_ANSWER,
            wait_id=wait2.wait_id,
            generation=wait2.claim_generation,
            answer={"answer": "allow", "scope": "once"},
        )
    assert wstore2.get_wait(wait2.wait_id).status is WaitStatus.OPEN


def test_wave23d_live_http_quorum_vote_auto_resolves_wait_and_fires_resume_hook() -> None:
    """HTTP quorum votes resolve default DurableWaitStore waits (approval & confirm) and fire resume hooks."""
    est, wstore, wait_app = _create_active_execution_and_wait(
        execution_id="exec_q_http_1",
        session_id="sess_q_http_1",
        kind="approval",
    )
    _, _, wait_conf = _create_active_execution_and_wait(
        execution_id="exec_q_http_2",
        session_id="sess_q_http_1",
        kind="confirm",
    )

    resumed_calls: list[tuple[str, str]] = []
    register_quorum_wait_resume_hook(
        lambda w, ex: resumed_calls.append((str(w.wait_id), str(ex.execution_id)))
    )

    cstore = get_session_collab_store()
    ks = get_api_key_store()
    tok_a, key_a = ks.issue_key(name="approver-a", scopes=["approvals:write", "approvals:read"])
    tok_b, key_b = ks.issue_key(name="approver-b", scopes=["approvals:write", "approvals:read"])
    pid_a = str(key_a.principal_id)
    pid_b = str(key_b.principal_id)
    cstore.add_collaborator("sess_q_http_1", pid_a, "approver", workspace_id="default")
    cstore.add_collaborator("sess_q_http_1", pid_b, "approver", workspace_id="default")

    app = FastAPI()
    _routes_collab.register(app)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)
    owner_hdrs = _owner_headers(auth)
    hdr_a = {**owner_hdrs, "Authorization": f"Bearer {tok_a}"}
    hdr_b = {**owner_hdrs, "Authorization": f"Bearer {tok_b}"}

    with TestClient(wrapped, base_url="http://127.0.0.1:18100") as client:
        # 1. Approval wait: open 2-of-2 quorum via HTTP -> vote 1 -> duplicate 409 -> vote 2 auto-resolves & resumes
        op = client.post(
            f"/api/approvals/{wait_app.wait_id}/quorum",
            json={"session_id": "sess_q_http_1", "execution_id": "exec_q_http_1", "required_approvals": 2},
            headers=owner_hdrs,
        )
        assert op.status_code == 201, op.text

        v1 = client.post(f"/api/approvals/{wait_app.wait_id}/vote", json={"decision": "approve"}, headers=hdr_a)
        assert v1.status_code == 200, v1.text
        assert v1.json()["quorum"]["status"] == "pending"
        assert v1.json()["wait_resolved"] is False
        assert wstore.get_wait(wait_app.wait_id).status is WaitStatus.OPEN

        dup = client.post(f"/api/approvals/{wait_app.wait_id}/vote", json={"decision": "approve"}, headers=hdr_a)
        assert dup.status_code == 409

        v2 = client.post(f"/api/approvals/{wait_app.wait_id}/vote", json={"decision": "approve"}, headers=hdr_b)
        assert v2.status_code == 200, v2.text
        b2 = v2.json()
        assert b2["quorum"]["status"] == "approved"
        assert b2["wait_resolved"] is True
        assert b2["wait_resumed"] is True
        assert wstore.get_wait(wait_app.wait_id).status is WaitStatus.RESOLVED
        assert (wait_app.wait_id, "exec_q_http_1") in resumed_calls

        # 2. Confirm wait: also auto-resolves cleanly via 2-of-2 HTTP votes (boolean True validation)
        op2 = client.post(
            f"/api/approvals/{wait_conf.wait_id}/quorum",
            json={"session_id": "sess_q_http_1", "execution_id": "exec_q_http_2", "required_approvals": 2},
            headers=owner_hdrs,
        )
        assert op2.status_code == 201
        assert client.post(f"/api/approvals/{wait_conf.wait_id}/vote", json={"decision": "approve"}, headers=hdr_a).status_code == 200
        vc2 = client.post(f"/api/approvals/{wait_conf.wait_id}/vote", json={"decision": "approve"}, headers=hdr_b)
        assert vc2.status_code == 200
        assert vc2.json()["wait_resolved"] is True
        assert wstore.get_wait(wait_conf.wait_id).status is WaitStatus.RESOLVED
        assert (wait_conf.wait_id, "exec_q_http_2") in resumed_calls


def test_wave23d_approval_escalation_route_and_callback_enforce_quorum() -> None:
    """/api/approvals/{id}/decide and signed callback tokens obey ABAC four-eyes quorum before resolving wait."""
    abac = get_abac_policy_engine()
    abac.upsert_policy(
        workspace_id="default",
        name="abac-four-eyes",
        effect="require_approval",
        conditions={"action": {"eq": "bash"}},
        reason="four_eyes quorum=2",
    )

    _est, wstore, wait = _create_active_execution_and_wait(
        execution_id="exec_esc_q",
        session_id="sess_esc_q",
        kind="approval",
        tool="bash",
    )
    resumed: list[str] = []
    register_quorum_wait_resume_hook(lambda w, _ex: resumed.append(str(w.wait_id)))

    ks = get_api_key_store()
    tok_1, key_1 = ks.issue_key(name="esc-approver-1", scopes=["approvals:write", "executions:read"])
    tok_2, key_2 = ks.issue_key(name="esc-approver-2", scopes=["approvals:write", "executions:read"])
    cstore = get_session_collab_store()
    cstore.add_collaborator("sess_esc_q", str(key_1.principal_id), "approver", workspace_id="default")
    cstore.add_collaborator("sess_esc_q", str(key_2.principal_id), "approver", workspace_id="default")

    app = FastAPI()
    _routes_approvals.register(app)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)
    base_hdrs = _owner_headers(auth)

    with TestClient(wrapped, base_url="http://127.0.0.1:18100") as client:
        # 1. Approver 1 decides via /decide -> auto-opens 2-of-2 quorum & stays pending_quorum
        d1 = client.post(
            f"/api/approvals/{wait.wait_id}/decide",
            json={"decision": "approve", "scope": "once"},
            headers={**base_hdrs, "Authorization": f"Bearer {tok_1}"},
        )
        assert d1.status_code == 200, d1.text
        assert d1.json()["status"] == "pending_quorum"
        assert d1.json()["wait_resolved"] is False
        assert wstore.get_wait(wait.wait_id).status is WaitStatus.OPEN

        # Same voter repeating returns 409
        d1_dup = client.post(
            f"/api/approvals/{wait.wait_id}/decide",
            json={"decision": "approve", "scope": "once"},
            headers={**base_hdrs, "Authorization": f"Bearer {tok_1}"},
        )
        assert d1_dup.status_code == 409

        # 2. Approver 2 approves via single-use signed callback token -> completes quorum & resolves wait!
        router = get_approval_escalation_router()
        cb_tok = router.issue_signed_token(
            wait.wait_id,
            "approve",
            scope="once",
            actor_hint=str(key_2.principal_id),
        )
        cb_resp = client.post(f"/api/approvals/callback/{cb_tok}")
        assert cb_resp.status_code == 200, cb_resp.text
        assert cb_resp.json()["wait_resolved"] is True
        assert cb_resp.json()["wait_resumed"] is True
        assert wstore.get_wait(wait.wait_id).status is WaitStatus.RESOLVED
        assert wait.wait_id in resumed


def test_wave23d_ha_cross_worker_collab_pubsub_replay_and_live_tailer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker 2 WebSocket replays missed Worker 1 events and live-tails Worker 1 steering & quorum events."""
    ha_adapter = LocalSQLiteStateAdapter(tmp_path / "ha_collab.db")
    cstore = get_session_collab_store()
    cstore.add_collaborator("sess_ha_1", "worker1-user", "co_pilot", workspace_id="default")

    hub_w1 = DistributedCollabHub(store=cstore, backend_adapter=ha_adapter, worker_id="worker-1")
    hub_w2 = DistributedCollabHub(store=cstore, backend_adapter=ha_adapter, worker_id="worker-2")

    # Worker 1 publishes comment BEFORE Worker 2 connects
    hub_w1.add_comment(
        "sess_ha_1",
        author_principal="worker1-user",
        file_path="app.py",
        line_number=10,
        body="Initial comment on worker-1",
    )

    monkeypatch.setattr(_hub_mod, "_DEFAULT_COLLAB_HUB", hub_w2)
    app = FastAPI()
    _routes_collab.register(app)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)
    ws_hdrs = {**_owner_headers(auth), "Host": "127.0.0.1:18100"}

    replayed: list[dict[str, Any]] = []
    with (
        TestClient(wrapped, base_url="http://127.0.0.1:18100") as client,
        client.websocket_connect(
            "ws://127.0.0.1:18100/api/sessions/sess_ha_1/collab?after_seq=0&node_id=node-w2",
            headers=ws_hdrs,
        ) as ws,
    ):
        init_msg = ws.receive_json()
        assert init_msg["type"] == "collab.init"

        ws.send_json({"type": "ping"})
        saw_pong = False
        for _ in range(16):
            msg = ws.receive_json()
            if msg.get("type") == "pong":
                saw_pong = True
                break
            replayed.append(msg)
        assert saw_pong is True
        w1_replayed = [m for m in replayed if m.get("worker_id") == "worker-1"]
        assert any(m.get("type") == "collab.comment" for m in w1_replayed)
        max_seq = max(int(m["seq"]) for m in w1_replayed)

        # Publish steering & quorum events on Worker 1 while Worker 2 WS _ha_tailer is active
        acq, _lease = hub_w1.acquire_steering(
            "sess_ha_1",
            principal_id="worker1-user",
            node_id="node-w1",
            workspace_id="default",
        )
        assert acq is True
        hub_w1.open_quorum(
            approval_id="apr_ha_1",
            workspace_id="default",
            session_id="sess_ha_1",
            required_approvals=2,
            created_by="worker1-user",
        )

        seen_types: list[str] = []
        for _ in range(12):
            ev = ws.receive_json()
            if ev.get("worker_id") == "worker-1" and int(ev.get("seq") or 0) > max_seq:
                seen_types.append(str(ev.get("type") or ""))
            if "collab.steering" in seen_types and "collab.quorum" in seen_types:
                break
        assert "collab.steering" in seen_types
        assert "collab.quorum" in seen_types


def test_wave23d_ha_cross_worker_instant_ws_eviction_on_member_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Revoking a collaborator on Worker 1 evicts that collaborator's live WebSocket on Worker 2 with 4403."""
    ha_adapter = LocalSQLiteStateAdapter(tmp_path / "ha_evict.db")
    cstore = get_session_collab_store()
    tok_u1, key_u1 = get_api_key_store().issue_key(
        name="collab-u1",
        scopes=["executions:read", "executions:write", "ws:connect"],
    )
    pid_u1 = str(key_u1.principal_id)
    cstore.add_collaborator("sess_ha_evict", pid_u1, "co_pilot", workspace_id="default")

    hub_w1 = DistributedCollabHub(store=cstore, backend_adapter=ha_adapter, worker_id="worker-1")
    hub_w2 = DistributedCollabHub(store=cstore, backend_adapter=ha_adapter, worker_id="worker-2")

    monkeypatch.setattr(_hub_mod, "_DEFAULT_COLLAB_HUB", hub_w2)
    app = FastAPI()
    _routes_collab.register(app)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)
    u1_hdrs = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {tok_u1}",
    }

    with (
        TestClient(wrapped, base_url="http://127.0.0.1:18100") as client,
        client.websocket_connect(
            "ws://127.0.0.1:18100/api/sessions/sess_ha_evict/collab?node_id=node-u1",
            headers=u1_hdrs,
        ) as ws,
    ):
        init_msg = ws.receive_json()
        assert init_msg["type"] == "collab.init"

        # Worker 1 revokes collaborator & broadcasts collab.member_removed via shared HA PubSub
        assert cstore.remove_collaborator("sess_ha_evict", pid_u1) is True
        hub_w1.publish_event(
            "sess_ha_evict",
            {"type": "collab.member_removed", "principal_id": pid_u1},
        )

        # Worker 2's _ha_tailer delivers collab.member_removed and immediately closes WS with 4403
        closed_code: int | None = None
        saw_removed = False
        with pytest.raises(WebSocketDisconnect) as exc_disc:
            for _ in range(10):
                ev = ws.receive_json()
                if ev.get("type") == "collab.member_removed" and ev.get("principal_id") == pid_u1:
                    saw_removed = True
        closed_code = exc_disc.value.code
        assert saw_removed is True
        assert closed_code == 4403
