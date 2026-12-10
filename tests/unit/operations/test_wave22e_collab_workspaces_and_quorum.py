"""Wave 22E tests: Multi-User Collaborative Workspaces, Four-Eyes Quorum Approvals & Distributed Multiplexer."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest
from starlette.websockets import WebSocketDisconnect

from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.replay_buffer import get_replay_buffer, reset_replay_buffer
from openprogram.interfaces.server.routes.execution import (
    collab as _routes_collab,
    events_stream as _routes_sse,
)
from openprogram.operations.collab.hub import (
    DistributedCollabHub,
    get_collab_hub,
    reset_collab_hub,
)
from openprogram.runtime.agent.loop.streaming import _steer_authorized_by_lease
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CapabilitySet
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.waits import DurableWaitStore, WaitStatus
from openprogram.runtime.permissions.approvals.quorum import (
    QuorumApprovalEvaluator,
    reset_quorum_approval_evaluator,
)
from openprogram.state.audit_chain import get_audit_chain_store, reset_audit_chain_store
from openprogram.state.backend_adapter import get_state_backend_adapter, reset_state_backend_adapter
from openprogram.state.session_collab import (
    _SQL_V1_POSTGRES as _COLLAB_SQL_V1_POSTGRES,
    get_session_collab_store,
    has_initialized_collab_store,
    reset_session_collab_store,
)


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
def _clean_wave22e_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    for fn in (
        reset_collab_hub,
        reset_quorum_approval_evaluator,
        reset_session_collab_store,
        reset_replay_buffer,
        reset_state_backend_adapter,
        reset_audit_chain_store,
        reset_api_key_store,
    ):
        fn()
    yield
    for fn in (
        reset_collab_hub,
        reset_quorum_approval_evaluator,
        reset_session_collab_store,
        reset_replay_buffer,
        reset_state_backend_adapter,
        reset_audit_chain_store,
        reset_api_key_store,
    ):
        fn()


def _build_app() -> tuple[FastAPI, OwnerAuthState, Any]:
    app = FastAPI()
    _routes_collab.register(app)
    _routes_sse.register(app)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)
    return app, auth, wrapped


def test_collaborator_invites_revocation_and_sse_acl() -> None:
    """Share invites hash tokens safely, collaborator ACL governs SSE stream & revocation clears lease."""
    assert not has_initialized_collab_store()
    _app, auth, wrapped = _build_app()
    client = TestClient(wrapped, base_url="http://127.0.0.1:18100")
    owner_hdrs = {
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {auth.token}",
    }

    tok_bob, key_bob = get_api_key_store().issue_key(
        name="bob-key",
        workspace_id="ws_bob",
        scopes=["executions:read", "executions:write", "events:read", "ws:connect", "approvals:read", "approvals:write"],
    )
    tok_eve, _ = get_api_key_store().issue_key(
        name="eve-key",
        workspace_id="ws_eve",
        scopes=["executions:read", "events:read", "ws:connect"],
    )
    bob_pid = str(key_bob.principal_id)
    bob_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_bob}"}
    eve_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_eve}"}

    # Owner creates share invite for sess_team_1
    inv_res = client.post(
        "/api/sessions/sess_team_1/collaborators",
        json={"create_invite": True, "role": "co_pilot", "max_uses": 1, "ttl_s": 600},
        headers=owner_hdrs,
    )
    assert inv_res.status_code == 201
    assert has_initialized_collab_store()
    raw_invite = inv_res.json()["invite"]["invite_token"]
    assert raw_invite.startswith("opci_")

    # Bob redeems invite using Bob's scoped API key
    redeem = client.post(
        "/api/sessions/sess_team_1/invites/redeem",
        json={"invite_token": raw_invite},
        headers=bob_hdrs,
    )
    assert redeem.status_code == 200
    assert redeem.json()["collaborator"]["role"] == "co_pilot"

    # Re-redeeming 1-use invite fails
    assert client.post(
        "/api/sessions/sess_team_1/invites/redeem",
        json={"invite_token": raw_invite},
        headers=eve_hdrs,
    ).status_code == 403

    # Bob acquires steering lease on sess_team_1
    acq = client.post(
        "/api/sessions/sess_team_1/steering/acquire",
        json={"node_id": "laptop-bob"},
        headers=bob_hdrs,
    )
    assert acq.status_code == 200
    assert acq.json()["steering"]["holder_principal_id"] == bob_pid

    # Emit SSE event on sess_team_1
    get_replay_buffer().record(
        json.dumps({"type": "agent.delta", "session_id": "sess_team_1", "text": "team shared output"}),
        session_id="sess_team_1",
        workspace_id="default",
    )

    # Bob (collaborator) can tail SSE for sess_team_1; Eve (non-collaborator) is rejected 403!
    sse_bob = client.get("/api/events/stream?session_id=sess_team_1&once=1", headers=bob_hdrs)
    assert sse_bob.status_code == 200
    assert "team shared output" in sse_bob.text

    sse_eve = client.get("/api/events/stream?session_id=sess_team_1&once=1", headers=eve_hdrs)
    assert sse_eve.status_code == 403

    # Revoking Bob removes collaborator access AND clears Bob's active steering lease
    rem = client.delete(
        f"/api/sessions/sess_team_1/collaborators/{bob_pid}",
        headers=owner_hdrs,
    )
    assert rem.status_code == 200
    lease_after = get_session_collab_store().get_steering_lease("sess_team_1")
    assert lease_after is not None and lease_after["holder_principal_id"] is None


def test_steering_lease_fencing_tokens_and_agent_loop_guard() -> None:
    """Monotonic fencing_token CAS lease handoff and agent/loop/streaming preemption enforcement."""
    _app, auth, wrapped = _build_app()
    client = TestClient(wrapped, base_url="http://127.0.0.1:18100")
    owner_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {auth.token}"}

    tok_alice, key_alice = get_api_key_store().issue_key(
        name="alice", workspace_id="default", scopes=["executions:read", "executions:write"]
    )
    tok_bob, key_bob = get_api_key_store().issue_key(
        name="bob", workspace_id="default", scopes=["executions:read", "executions:write"]
    )
    tok_viewer, key_viewer = get_api_key_store().issue_key(
        name="viewer", workspace_id="default", scopes=["executions:read", "executions:write"]
    )
    alice_pid, bob_pid, viewer_pid = str(key_alice.principal_id), str(key_bob.principal_id), str(key_viewer.principal_id)
    alice_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_alice}"}
    bob_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_bob}"}
    viewer_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_viewer}"}

    client.post(
        "/api/sessions/sess_steer/collaborators",
        json={"principal_id": alice_pid, "role": "driver"},
        headers=owner_hdrs,
    )
    client.post(
        "/api/sessions/sess_steer/collaborators",
        json={"principal_id": bob_pid, "role": "co_pilot"},
        headers=owner_hdrs,
    )
    client.post(
        "/api/sessions/sess_steer/collaborators",
        json={"principal_id": viewer_pid, "role": "viewer"},
        headers=owner_hdrs,
    )

    # Viewer cannot acquire steering lease -> 403
    assert (
        client.post(
            "/api/sessions/sess_steer/steering/acquire",
            json={"node_id": "node-v"},
            headers=viewer_hdrs,
        ).status_code
        == 403
    )

    # Alice acquires -> fencing_token == 1
    r1 = client.post(
        "/api/sessions/sess_steer/steering/acquire",
        json={"node_id": "node-a"},
        headers=alice_hdrs,
    )
    assert r1.status_code == 200
    assert r1.json()["steering"]["fencing_token"] == 1

    # Bob contention without force -> 409
    r_conflict = client.post(
        "/api/sessions/sess_steer/steering/acquire",
        json={"node_id": "node-b"},
        headers=bob_hdrs,
    )
    assert r_conflict.status_code == 409

    # Runtime streaming.py hook allows Alice w/ fencing_token=1, blocks Bob & blocks viewer
    assert _steer_authorized_by_lease(
        "sess_steer",
        {"steer_pending": True, "steer_principal_id": alice_pid, "fencing_token": 1},
    )
    assert not _steer_authorized_by_lease(
        "sess_steer",
        {"steer_pending": True, "steer_principal_id": bob_pid, "fencing_token": 1},
    )
    assert not _steer_authorized_by_lease(
        "sess_steer",
        {"steer_pending": True, "steer_principal_id": viewer_pid},
    )

    # Alice hands off to Bob -> fencing_token increments to 2
    r_ho = client.post(
        "/api/sessions/sess_steer/steering/handoff",
        json={"to_principal_id": bob_pid, "to_node_id": "node-b"},
        headers=alice_hdrs,
    )
    assert r_ho.status_code == 200
    assert r_ho.json()["steering"]["fencing_token"] == 2
    assert r_ho.json()["steering"]["holder_principal_id"] == bob_pid

    # Stale fencing_token=1 is now REJECTED by runtime steering guard, whereas fencing_token=2 passes!
    assert not _steer_authorized_by_lease(
        "sess_steer",
        {"steer_pending": True, "steer_principal_id": bob_pid, "fencing_token": 1},
    )
    assert _steer_authorized_by_lease(
        "sess_steer",
        {"steer_pending": True, "steer_principal_id": bob_pid, "fencing_token": 2},
    )

    # Release and re-acquire -> monotonically reaches fencing_token == 3
    r_rel = client.post(
        "/api/sessions/sess_steer/steering/release",
        json={"fencing_token": 2},
        headers=bob_hdrs,
    )
    assert r_rel.status_code == 200
    r3 = client.post(
        "/api/sessions/sess_steer/steering/acquire",
        json={"node_id": "node-a2"},
        headers=alice_hdrs,
    )
    assert r3.status_code == 200
    assert r3.json()["steering"]["fencing_token"] == 3


def test_four_eyes_approval_quorum_durable_wait_and_veto(tmp_path: Path) -> None:
    """Four-eyes 2-of-N distinct approver quorum resolves DurableWaitStore wait; veto declines."""
    executions = ExecutionStore(tmp_path / "executions.db")
    rev = executions.create_revision(manifest={"entrypoint": "chat"})
    exec_rec = executions.create_execution(
        execution_id="exec_qrm_1",
        run_id="run_qrm_1",
        session_id="sess_qrm",
        revision_id=rev.revision_id,
        capabilities=CapabilitySet(pause=True, safe_point_kinds=("agent.provider.decision.after",), state_schema_version=1),
    )
    attempts = AttemptStore(executions)
    leased, reserved = attempts.lease(
        exec_rec.execution_id, expected_version=exec_rec.status_version, owner_id="w_qrm", attempt_id="att_qrm"
    )
    attempt, exec_rec = attempts.activate(
        leased.attempt_id, generation=leased.generation, expected_execution_version=reserved.status_version
    )
    wait_store = DurableWaitStore(executions)

    # Wait 1: approved by 2 distinct approvers
    wait1 = wait_store.open_wait(
        execution_id=exec_rec.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        kind="approval",
        request={"tool": "bash", "args": {"cmd": "terraform apply -auto-approve"}, "prompt": "Prod deploy"},
        policy_snapshot={"version": 1, "allowed_scopes": ["once"]},
        expires_at=9_999_999_999,
    )
    cstore = get_session_collab_store()
    cstore.add_collaborator("sess_qrm", "approver_1", "approver", workspace_id="default")
    cstore.add_collaborator("sess_qrm", "approver_2", "approver", workspace_id="default")
    cstore.add_collaborator("sess_qrm", "viewer_1", "viewer", workspace_id="default")

    evalr = QuorumApprovalEvaluator(store=cstore, wait_store=wait_store)
    q1 = evalr.open_quorum(
        approval_id=wait1.wait_id,
        workspace_id="default",
        session_id="sess_qrm",
        execution_id=exec_rec.execution_id,
        action_summary="terraform apply prod",
        required_approvals=2,
        distinct_principals_only=True,
        created_by="agent",
    )
    assert q1["status"] == "pending"

    # Viewer cannot vote -> PermissionError
    with pytest.raises(PermissionError, match="ineligible_quorum_role"):
        evalr.vote(wait1.wait_id, principal_id="viewer_1", decision="approve")

    # Approver 1 votes approve -> still pending (1/2)
    v1 = evalr.vote(wait1.wait_id, principal_id="approver_1", decision="approve", comment="LGTM")
    assert v1["quorum"]["status"] == "pending"
    assert v1["wait_resolved"] is False
    assert wait_store.get_wait(wait1.wait_id).status is WaitStatus.OPEN

    # Same principal trying to vote twice must fail (four-eyes!)
    with pytest.raises(ValueError, match="duplicate_quorum_voter"):
        evalr.vote(wait1.wait_id, principal_id="approver_1", decision="approve")

    # Second distinct approver votes approve -> quorum approved & DurableWaitStore resolved!
    v2 = evalr.vote(wait1.wait_id, principal_id="approver_2", decision="approve", comment="Ship it")
    assert v2["quorum"]["status"] == "approved"
    assert v2["wait_resolved"] is True
    assert wait_store.get_wait(wait1.wait_id).status is WaitStatus.RESOLVED

    # Wait 2: single veto immediately rejects & declines durable wait
    wait2 = wait_store.open_wait(
        execution_id=exec_rec.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        kind="approval",
        request={"tool": "bash", "args": {"cmd": "rm -rf /tmp/prod"}, "prompt": "Drop staging"},
        policy_snapshot={"version": 1, "allowed_scopes": ["once"]},
        expires_at=9_999_999_999,
    )
    evalr.open_quorum(
        approval_id=wait2.wait_id,
        workspace_id="default",
        session_id="sess_qrm",
        required_approvals=2,
    )
    veto = evalr.vote(wait2.wait_id, principal_id="approver_1", decision="reject", comment="Too risky")
    assert veto["quorum"]["status"] == "rejected"
    assert veto["wait_resolved"] is True
    assert wait_store.get_wait(wait2.wait_id).status is WaitStatus.DECLINED

    # AuditChainStore captured quorum lifecycle entries
    audits = get_audit_chain_store().query(workspace_id="default", category="approval_quorum", limit=20)
    assert len(audits) >= 3


def test_collab_ws_presence_dlp_comments_and_ha_pubsub() -> None:
    """WS /collab enforces ACL (4403), broadcasts live presence + DLP-scrubbed comments & HA PubSub replay."""
    _app, auth, wrapped = _build_app()
    client = TestClient(wrapped, base_url="http://127.0.0.1:18100")
    owner_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {auth.token}"}

    tok_bob, key_bob = get_api_key_store().issue_key(
        name="bob-ws", workspace_id="default", scopes=["executions:read", "executions:write", "ws:connect"]
    )
    tok_outsider, _ = get_api_key_store().issue_key(
        name="out-ws", workspace_id="default", scopes=["executions:read", "ws:connect"]
    )
    bob_pid = str(key_bob.principal_id)

    client.post(
        "/api/sessions/sess_live_ws/collaborators",
        json={"principal_id": bob_pid, "role": "co_pilot"},
        headers=owner_hdrs,
    )

    # Outsider rejected with 4403
    out_hdrs = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {tok_outsider}",
    }
    with pytest.raises(WebSocketDisconnect) as exc_out:
        with client.websocket_connect("ws://127.0.0.1:18100/api/sessions/sess_live_ws/collab", headers=out_hdrs):
            pass
    assert exc_out.value.code == 4403

    ws_owner_hdrs = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {auth.token}",
    }
    ws_bob_hdrs = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {tok_bob}",
    }

    with client.websocket_connect(
        "ws://127.0.0.1:18100/api/sessions/sess_live_ws/collab?node_id=macbook",
        headers=ws_owner_hdrs,
    ) as ws1:
        init1 = ws1.receive_json()
        assert init1["type"] == "collab.init"

        with client.websocket_connect(
            "ws://127.0.0.1:18100/api/sessions/sess_live_ws/collab?node_id=studio",
            headers=ws_bob_hdrs,
        ) as ws2:
            init2 = ws2.receive_json()
            assert init2["type"] == "collab.init"
            assert any(p["principal_id"] == bob_pid for p in init2["presence"])

            # Bob sends cursor presence + follow_mode + secret-bearing diff comment
            ws2.send_json({
                "type": "presence",
                "active_surface": "diff",
                "active_file": "openprogram/server.py",
                "cursor_line": 42,
                "follow_principal_id": "owner/install/0123456789abcdef",
            })
            secret_tok = "sk-live-secret-comment-abcdef1234567890"
            ws2.send_json({
                "type": "comment",
                "file_path": "openprogram/server.py",
                "line_number": 42,
                "body": f"Rotate key {secret_tok} before merge",
            })

            seen_comment = None
            for _ in range(6):
                ev = ws1.receive_json()
                if ev.get("type") == "collab.comment":
                    seen_comment = ev["comment"]
                    break
            assert seen_comment is not None
            assert secret_tok not in seen_comment["body"]

    # HA PubSub replay preserves collab events across workers
    hub = DistributedCollabHub(backend_adapter=get_state_backend_adapter())
    replayed = hub.replay_events("sess_live_ws", after_seq=0)
    assert any(ev.get("type") == "collab.comment" for ev in replayed)
    assert get_collab_hub() is not None


def test_rest_isolation_sdk_parity_and_postgres_ddl() -> None:
    """Tenant 401/403/404/413, async+sync 9 SDK v2 methods & PostgreSQL DDL validation."""
    _app, auth, wrapped = _build_app()
    client = TestClient(wrapped, base_url="http://127.0.0.1:18100")
    owner_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {auth.token}"}

    # 401 unauthenticated
    assert client.get("/api/sessions/s1/collaborators").status_code == 401

    tok_a1, k_a1 = get_api_key_store().issue_key(
        name="a1", workspace_id="ws_a", scopes=["executions:read", "executions:write", "approvals:read", "approvals:write"]
    )
    tok_a2, k_a2 = get_api_key_store().issue_key(
        name="a2", workspace_id="ws_a", scopes=["executions:read", "executions:write", "approvals:read", "approvals:write"]
    )
    tok_b, _ = get_api_key_store().issue_key(
        name="b", workspace_id="ws_b", scopes=["executions:read", "executions:write", "approvals:read", "approvals:write"]
    )

    # 413 payload limit (> 256 KiB)
    r_big = client.post(
        "/api/sessions/s_sdk/comments",
        content=b'{"file_path":"a.py","body":"' + b"x" * (270 * 1024) + b'"}',
        headers={**owner_hdrs, "Content-Type": "application/json"},
    )
    assert r_big.status_code == 413

    class _AsgiConn:
        def __init__(self, tok: str) -> None:
            self._tok = tok

        async def http(self, method: str, path: str, body: dict[str, Any] | None = None):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=wrapped),
                base_url="http://127.0.0.1:18100",
            ) as hx:
                res = await hx.request(
                    method,
                    path,
                    json=body,
                    headers={
                        "Host": "127.0.0.1:18100",
                        "Origin": "http://127.0.0.1:18100",
                        "Authorization": f"Bearer {self._tok}",
                    },
                )
                assert 200 <= res.status_code < 300, f"{method} {path} -> {res.status_code}: {res.text}"
                return res.json()

    async def _run_async_sdk() -> None:
        cli_owner = AsyncOpenProgram(url="http://127.0.0.1:18100", token=auth.token)
        cli_owner._connected = lambda: asyncio.sleep(0, result=_AsgiConn(auth.token))  # type: ignore[method-assign]
        cli_a1 = AsyncOpenProgram(url="http://127.0.0.1:18100", token=tok_a1)
        cli_a1._connected = lambda: asyncio.sleep(0, result=_AsgiConn(tok_a1))  # type: ignore[method-assign]
        cli_a2 = AsyncOpenProgram(url="http://127.0.0.1:18100", token=tok_a2)
        cli_a2._connected = lambda: asyncio.sleep(0, result=_AsgiConn(tok_a2))  # type: ignore[method-assign]

        await cli_owner.add_session_collaborator(
            "sess_sdk_collab", principal_id=str(k_a1.principal_id), role="approver", workspace_id="ws_a"
        )
        await cli_owner.add_session_collaborator(
            "sess_sdk_collab", principal_id=str(k_a2.principal_id), role="owner", workspace_id="ws_a"
        )
        collabs = await cli_owner.list_session_collaborators("sess_sdk_collab")
        assert len(collabs) == 2

        acq = await cli_owner.acquire_steering_lease("sess_sdk_collab", node_id="n1")
        assert acq["acquired"] is True
        ho = await cli_owner.handoff_steering_lease("sess_sdk_collab", str(k_a2.principal_id), to_node_id="n2", force=True)
        assert ho["steering"]["fencing_token"] == 2
        await cli_owner.release_steering_lease("sess_sdk_collab", force=True)

        q_open = await cli_a1.open_approval_quorum(
            "wait_sdk_1", session_id="sess_sdk_collab", action_summary="deploy", required_approvals=2
        )
        assert q_open["quorum"]["status"] == "pending"
        v1 = await cli_a1.vote_approval_quorum("wait_sdk_1", "approve", comment="ok1")
        assert v1["quorum"]["status"] == "pending"
        v2 = await cli_a2.vote_approval_quorum("wait_sdk_1", "approve", comment="ok2")
        assert v2["quorum"]["status"] == "approved"
        fetched = await cli_a1.get_approval_quorum("wait_sdk_1")
        assert fetched["quorum"]["status"] == "approved"

        await cli_owner.remove_session_collaborator("sess_sdk_collab", str(k_a1.principal_id))
        assert len(await cli_owner.list_session_collaborators("sess_sdk_collab")) == 1

    asyncio.run(_run_async_sdk())

    # Cross-workspace 404 anti-oracle on ws_a's quorum from ws_b key
    assert (
        client.get(
            "/api/approvals/wait_sdk_1/quorum",
            headers={"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_b}"},
        ).status_code
        == 404
    )

    # Sync SDK v2 parity
    sync_cli = OpenProgram(url="http://127.0.0.1:18100", token=auth.token)
    sync_cli._client._connected = lambda: asyncio.sleep(0, result=_AsgiConn(auth.token))  # type: ignore[method-assign]
    try:
        sync_cli.add_session_collaborator("sess_sync", principal_id="u_sync", role="driver", workspace_id="ws_a")
        assert sync_cli.list_session_collaborators("sess_sync")
        assert sync_cli.acquire_steering_lease("sess_sync")["acquired"] is True
        sync_cli.handoff_steering_lease("sess_sync", "u_sync2", force=True)
        sync_cli.release_steering_lease("sess_sync", force=True)
        sync_cli.open_approval_quorum("wait_sync_1", session_id="sess_sync", required_approvals=1)
        assert sync_cli.vote_approval_quorum("wait_sync_1", "approve", role="owner")["quorum"]["status"] == "approved"
        assert sync_cli.get_approval_quorum("wait_sync_1")["quorum"]["status"] == "approved"
        assert sync_cli.remove_session_collaborator("sess_sync", "u_sync")["removed"] is True
    finally:
        sync_cli.close()

    # PostgreSQL DDL types check
    assert "DOUBLE PRECISION" in _COLLAB_SQL_V1_POSTGRES
    assert "BIGINT" in _COLLAB_SQL_V1_POSTGRES
    assert "approval_quorums" in _COLLAB_SQL_V1_POSTGRES
