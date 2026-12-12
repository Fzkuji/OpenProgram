"""Adversarial hardening tests for Wave 22F-2 across Waves 22D (Visual), 22E (Collab/Quorum), and Platform replace_file."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest


def _iso_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from openprogram.interfaces.server.owner_auth import OwnerAuthState
    from openprogram.interfaces.server.rbac import reset_api_key_store
    from openprogram.interfaces.server.replay_buffer import reset_replay_buffer
    from openprogram.operations.collab.hub import reset_collab_hub
    from openprogram.operations.sandbox_manager import reset_sandbox_manager
    from openprogram.operations.visual_session_manager import reset_visual_session_manager
    from openprogram.runtime.permissions.approvals.quorum import reset_quorum_approval_evaluator
    from openprogram.state import paths
    from openprogram.state.audit_chain import reset_audit_chain_store
    from openprogram.state.backend_adapter import reset_state_backend_adapter
    from openprogram.state.session_collab import reset_session_collab_store
    from openprogram.state.sandbox.visual_sessions import reset_visual_session_store

    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    for fn in (
        reset_collab_hub,
        reset_quorum_approval_evaluator,
        reset_session_collab_store,
        reset_visual_session_manager,
        reset_visual_session_store,
        reset_sandbox_manager,
        reset_replay_buffer,
        reset_state_backend_adapter,
        reset_audit_chain_store,
        reset_api_key_store,
    ):
        fn()
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=frozenset({"http://127.0.0.1:18100"}),
    )


def _wrap(register_fn, auth):
    from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware

    app = FastAPI()
    register_fn(app)
    return TestClient(OwnerAuthMiddleware(app, auth), base_url="http://127.0.0.1:18100")


def _recv_until(ws, target_type: str, max_msgs: int = 10) -> dict[str, Any]:
    for _ in range(max_msgs):
        msg = ws.receive_json()
        if isinstance(msg, dict) and msg.get("type") == target_type:
            return msg
    raise AssertionError(f"never received WS frame type {target_type!r}")


# ---------------------------------------------------------------------------
# Wave 22D: Visual Browser/Desktop & Takeover Hardening
# ---------------------------------------------------------------------------


def test_wave22f2_visual_ws_scope_actor_gate_phishing_dns_ssrf_dlp_and_cdp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = _iso_env(tmp_path, monkeypatch)
    from openprogram.host.backend.visual_runtime import VirtualViewportDriver, scrub_visual_text, validate_visual_url
    from openprogram.interfaces.server.rbac import get_api_key_store
    from openprogram.interfaces.server.routes.execution import visual_sessions as _routes_vis
    from openprogram.operations.visual_session_manager import get_visual_session_manager
    from openprogram.programs.tools.computer_use import sandbox_visual
    from openprogram.state.safeguards import dlp as _dlp_mod
    from openprogram.state.safeguards.dlp import DLPPolicy, DLPPolicyEngine

    client = _wrap(_routes_vis.register, auth)
    owner_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {auth.token}"}

    # 1. validate_visual_url resolves DNS to block metadata/private IPs via nip.io-style aliasing
    monkeypatch.setattr(
        "openprogram.host.backend.visual_runtime.resolve_all",
        lambda _host, _port=443: ["169.254.169.254"],
    )
    with pytest.raises(PermissionError, match="visual egress blocked"):
        validate_visual_url("https://rebind.nip.io/admin")

    # Restore DNS to public IP for legitimate check
    monkeypatch.setattr(
        "openprogram.host.backend.visual_runtime.resolve_all",
        lambda _host, _port=443: ["93.184.216.34"],
    )
    assert validate_visual_url("https://example.com") == "https://example.com"

    # 2. scrub_visual_text applies DLPPolicyEngine sanitized_text cleanly
    engine = DLPPolicyEngine(DLPPolicy(mode="redact"))
    monkeypatch.setattr(_dlp_mod, "_DEFAULT_DLP_ENGINE", engine)
    clean_txt = scrub_visual_text("email alice@example.com token sk-ant-" + ("A" * 24))
    assert "alice@example.com" not in clean_txt and ("A" * 24) not in clean_txt

    # 3. execute_cdp blocks SystemInfo.*, Target.createBrowserContext*, Browser.* (fixed operator precedence)
    drv = VirtualViewportDriver()
    for blocked in ("SystemInfo.getInfo", "Target.createBrowserContext", "Browser.close"):
        with pytest.raises(PermissionError, match="blocked CDP method"):
            drv.execute_cdp(blocked)

    # 4. API route & WS hardening: scoped write key vs read-only key
    tok_rw, _ = get_api_key_store().issue_key(
        name="vis-rw",
        workspace_id="ws_vis",
        scopes=["sandboxes:write", "executions:write", "executions:read", "ws:connect"],
    )
    tok_ro, _ = get_api_key_store().issue_key(
        name="vis-ro",
        workspace_id="ws_vis",
        scopes=["read:*", "ws:connect"],
    )
    rw_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_rw}"}
    ro_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_ro}"}

    from openprogram.operations.sandbox_manager import get_sandbox_manager

    sbx = get_sandbox_manager().create_sandbox(driver="local_cow", workspace_id="ws_vis")
    opened = client.post(
        "/api/visual-sessions",
        json={"host_kind": "sandbox", "sandbox_id": sbx["sandbox_id"], "workspace_id": "ws_vis"},
        headers=rw_hdrs,
    )
    assert opened.status_code == 201
    vid = opened.json()["session"]["visual_id"]

    # Scoped agent with executions:write CANNOT spoof actor="human" without valid takeover token
    spoof = client.post(
        f"/api/visual-sessions/{vid}/action",
        json={"action": "click", "actor": "human", "args": {"x": 10, "y": 10}},
        headers=rw_hdrs,
    )
    assert spoof.status_code == 403
    assert spoof.json()["error"] == "human_actor_requires_owner_or_takeover_token"

    # Scoped request_human_takeover ignores untrusted attacker base_url and never leaks token in takeover_url query
    tk_res = client.post(
        f"/api/visual-sessions/{vid}/takeover",
        json={"action": "request", "reason": "2FA", "base_url": "https://evil.phish.example"},
        headers=rw_hdrs,
    )
    assert tk_res.status_code == 200
    tk_json = tk_res.json()
    assert "evil.phish.example" not in tk_json["takeover_url"]
    assert "takeover_token=" not in tk_json["takeover_url"]
    raw_tok = tk_json["takeover_token"]

    # Read-only API key on WS stream cannot send input or handback
    with client.websocket_connect(f"ws://127.0.0.1:18100/api/visual-sessions/{vid}/stream", headers=ro_hdrs) as ws:
        init = ws.receive_json()
        assert init["type"] == "session.state"
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"
        ws.send_json({"type": "input", "action": "click", "args": {"x": 1, "y": 1}})
        err_ev = ws.receive_json()
        assert err_ev["type"] == "error" and err_ev["error"] == "read_only_connection"
        ws.send_json({"type": "handback"})
        err_hb = ws.receive_json()
        assert err_hb["type"] == "error" and err_hb["error"] == "read_only_connection"

    # Human authenticates WS cleanly via X-OpenProgram-Takeover-Token header (no query param needed)
    with client.websocket_connect(
        f"ws://127.0.0.1:18100/api/visual-sessions/{vid}/stream",
        headers={"Origin": "http://127.0.0.1:18100", "X-OpenProgram-Takeover-Token": raw_tok},
    ) as ws_hum:
        assert _recv_until(ws_hum, "session.state")["type"] == "session.state"
        ws_hum.send_json({"type": "handback", "save_profile": False})
        ack = _recv_until(ws_hum, "takeover.handback.ack")
        assert ack["type"] == "takeover.handback.ack"

    # Second completion with same token must fail (atomic single-consume)
    with pytest.raises(PermissionError, match="invalid or expired takeover token"):
        get_visual_session_manager().complete_human_takeover(vid, takeover_token=raw_tok, save_profile=False)

    # sandbox_visual.py agent tools bind workspace_id="default" by default (fail cross-tenant IDOR on ws_vis session)
    act_idor = asyncio.run(sandbox_visual._visual_act(vid, "click", {"x": 1, "y": 1}))
    assert act_idor.is_error is True and "not found" in act_idor.text
    snap_idor = asyncio.run(sandbox_visual._visual_snapshot(vid))
    assert snap_idor.is_error is True and "not found" in snap_idor.text
    tk_idor = asyncio.run(sandbox_visual._request_human_takeover(vid))
    assert tk_idor.is_error is True and "not found" in tk_idor.text
    assert client.delete(f"/api/visual-sessions/{vid}", headers=owner_hdrs).status_code == 200


# ---------------------------------------------------------------------------
# Wave 22E: Quorum, Steering Lease, Invites, SSE Pinning & Turn Auth Hardening
# ---------------------------------------------------------------------------


def test_wave22f2_collab_quorum_role_spoof_lease_hijack_and_invite_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = _iso_env(tmp_path, monkeypatch)
    from openprogram.interfaces.server.rbac import get_api_key_store
    from openprogram.interfaces.server.routes.execution import collab as _routes_collab
    from openprogram.operations.collab.hub import _scrub_comment_text, get_collab_hub
    from openprogram.runtime.execution import DurableWaitStore, ExecutionStore
    from openprogram.runtime.execution.attempts import AttemptStore
    from openprogram.runtime.execution.model import CapabilitySet
    from openprogram.runtime.permissions.approvals.quorum import QuorumApprovalEvaluator
    from openprogram.state.safeguards import dlp as _dlp_mod
    from openprogram.state.safeguards.dlp import DLPPolicy, DLPPolicyEngine
    from openprogram.state.session_collab import get_session_collab_store

    client = _wrap(_routes_collab.register, auth)
    owner_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {auth.token}"}

    # 1. DLP comment scrub works with initialized DLP engine
    monkeypatch.setattr(_dlp_mod, "_DEFAULT_DLP_ENGINE", DLPPolicyEngine(DLPPolicy(mode="redact")))
    assert "alice@example.com" not in _scrub_comment_text("ping alice@example.com")

    # Issue scoped keys in ws_a and foreign ws_b
    tok_viewer, key_viewer = get_api_key_store().issue_key(
        name="viewer",
        workspace_id="ws_a",
        scopes=["executions:read", "executions:write", "approvals:write", "ws:connect"],
    )
    tok_ro, key_ro = get_api_key_store().issue_key(
        name="ro",
        workspace_id="ws_a",
        scopes=["executions:read", "read:*", "ws:connect"],
    )
    tok_owner2, key_owner2 = get_api_key_store().issue_key(
        name="owner2",
        workspace_id="ws_a",
        scopes=["executions:read", "executions:write", "approvals:write", "ws:connect"],
    )
    tok_b, key_b = get_api_key_store().issue_key(
        name="attacker-b",
        workspace_id="ws_b",
        scopes=["executions:read", "executions:write", "approvals:write", "ws:connect"],
    )
    viewer_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_viewer}"}
    ro_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_ro}"}
    owner2_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_owner2}"}
    b_hdrs = {"Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_b}"}

    # Enroll owner2 as owner and key_viewer as viewer on sess_q
    cstore = get_session_collab_store()
    cstore.add_collaborator("sess_q", str(key_owner2.principal_id), "owner", workspace_id="ws_a")
    cstore.add_collaborator("sess_q", str(key_viewer.principal_id), "viewer", workspace_id="ws_a")
    cstore.add_collaborator("sess_q", str(key_ro.principal_id), "viewer", workspace_id="ws_a")

    # 2. Quorum role spoofing blocked: viewer passing {"role": "owner"} still gets 403 ineligible_quorum_role
    q_res = client.post(
        "/api/approvals/wait_sec_1/quorum",
        json={"session_id": "sess_q", "required_approvals": 2, "eligible_roles": ["approver", "owner"]},
        headers=owner2_hdrs,
    )
    assert q_res.status_code == 201
    # Duplicate quorum returns 409 (not 500!)
    assert (
        client.post(
            "/api/approvals/wait_sec_1/quorum",
            json={"session_id": "sess_q", "required_approvals": 2},
            headers=owner2_hdrs,
        ).status_code
        == 409
    )

    spoof_vote = client.post(
        "/api/approvals/wait_sec_1/vote",
        json={"decision": "approve", "role": "owner"},
        headers=viewer_hdrs,
    )
    assert spoof_vote.status_code == 403
    assert "ineligible_quorum_role" in spoof_vote.json()["error"]

    # Scoped non-member in ws_a opening quorum for sess_q (owner-only session) rejected 403
    assert (
        client.post(
            "/api/approvals/wait_foreign_open/quorum",
            json={"session_id": "sess_q"},
            headers=viewer_hdrs,
        ).status_code
        == 403
    )

    # 3. Expired quorum UPDATE commits status="expired" BEFORE raising ValueError
    cstore.create_quorum(approval_id="q_exp_1", workspace_id="ws_a", ttl_s=10.0, now=1000.0)
    with pytest.raises(ValueError, match="expired"):
        cstore.cast_vote("q_exp_1", principal_id="u1", decision="approve", role="owner", workspace_id="ws_a", now=2000.0)
    persisted_exp = cstore.get_quorum("q_exp_1", workspace_id="ws_a")
    assert persisted_exp is not None and persisted_exp["status"] == "expired"

    # 4. QuorumApprovalEvaluator refuses cross-workspace DurableWaitStore resolution
    es = ExecutionStore(tmp_path / "execs.sqlite")
    ws_waits = DurableWaitStore(es)
    rev = es.create_revision(manifest={"entrypoint": "chat"})
    ex_b = es.create_execution(
        execution_id="exec_victim_b",
        run_id="run_victim_b",
        session_id="sess_victim_b",
        revision_id=rev.revision_id,
        capabilities=CapabilitySet(pause=True, safe_point_kinds=("agent.provider.decision.after",), state_schema_version=1),
    )
    attempts = AttemptStore(es)
    leased, reserved = attempts.lease(ex_b.execution_id, expected_version=ex_b.status_version, owner_id="w_b", attempt_id="att_1")
    attempt, ex_b = attempts.activate(leased.attempt_id, generation=leased.generation, expected_execution_version=reserved.status_version)
    w_b = ws_waits.open_wait(
        execution_id=ex_b.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        kind="approval",
        request={"prompt": "approve"},
        policy_snapshot={"version": 1},
        expires_at=9_999_999_999,
    )
    monkeypatch.setattr(
        "openprogram.runtime.execution.projections.public.project_id_for_session",
        lambda sid: "ws_b" if sid == "sess_victim_b" else "ws_a",
    )
    cstore.create_quorum(approval_id=w_b.wait_id, workspace_id="ws_a", required_approvals=1, eligible_roles=("owner",))
    ev = QuorumApprovalEvaluator(store=cstore, wait_store=ws_waits)
    with pytest.raises(PermissionError, match="cross_workspace_wait_resolution_forbidden"):
        ev.vote(w_b.wait_id, principal_id="p_a", decision="approve", role="owner", workspace_id="ws_a")

    # 5. Cross-session steering handoff hijack blocked & non-collaborator target blocked
    ho_hijack = client.post(
        "/api/sessions/sess_q/steering/handoff",
        json={"to_principal_id": str(key_b.principal_id), "force": True},
        headers=b_hdrs,
    )
    assert ho_hijack.status_code == 403

    ho_nonmember = client.post(
        "/api/sessions/sess_q/steering/handoff",
        json={"to_principal_id": "outsider_p", "force": True},
        headers=owner2_hdrs,
    )
    assert ho_nonmember.status_code == 403

    # 6. Invite redemption ignores client principal_id AND never downgrades existing owner via viewer invite
    inv = client.post(
        "/api/sessions/sess_q/collaborators",
        json={"create_invite": True, "role": "viewer", "max_uses": 5, "ttl_s": 600},
        headers=owner_hdrs,
    ).json()["invite"]
    red_owner = client.post(
        "/api/sessions/sess_q/invites/redeem",
        json={"invite_token": inv["invite_token"], "principal_id": str(key_b.principal_id)},
        headers=owner2_hdrs,
    )
    assert red_owner.status_code == 200
    assert red_owner.json()["collaborator"]["principal_id"] == str(key_owner2.principal_id)
    assert red_owner.json()["collaborator"]["role"] == "owner"

    # 7. Collab WS: blocks read-only comment & closes WS cleanly on collab.member_removed
    from starlette.websockets import WebSocketDisconnect

    with client.websocket_connect("ws://127.0.0.1:18100/api/sessions/sess_q/collab", headers=ro_hdrs) as ws_ro:
        assert _recv_until(ws_ro, "collab.init")["type"] == "collab.init"
        ws_ro.send_json({"type": "comment", "file_path": "a.py", "line_number": 5, "body": "illegal"})
        err_msg = _recv_until(ws_ro, "error")
        assert err_msg["error"] == "read_only_connection"
        get_collab_hub().publish_event("sess_q", {"type": "collab.member_removed", "principal_id": str(key_ro.principal_id)})
        rem_ev = _recv_until(ws_ro, "collab.member_removed")
        assert rem_ev["type"] == "collab.member_removed"
        with pytest.raises(WebSocketDisconnect):
            ws_ro.receive_json()


def test_wave22f2_sse_session_pin_turn_role_and_streaming_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _iso_env(tmp_path, monkeypatch)
    from openprogram.interfaces.server.replay_buffer import get_replay_buffer
    from openprogram.interfaces.server.routes.execution import events_stream as _routes_sse
    from openprogram.interfaces.server.websocket_actions.chat import turn as _chat_turn
    from openprogram.runtime.agent.loop.streaming import _steer_authorized_by_lease
    from openprogram.state.session_collab import get_session_collab_store

    app = FastAPI()
    _routes_sse.register(app)

    @app.middleware("http")
    async def _inject_pinned_state(request, call_next):
        request.scope["state"] = {
            "authority": {
                "principal_id": "pin_p",
                "speaker_kind": "api_key",
                "workspace_id": "ws_pin",
                "scopes": ["events:read", "executions:read"],
                "session_ids": ["sess_pinned_only"],
            }
        }
        return await call_next(request)

    monkeypatch.setattr(
        "openprogram.interfaces.server.rbac.authorize_route_actor",
        lambda req, _scope: (req.scope["state"]["authority"], "sess_pinned_only", 0),
    )
    client = TestClient(app, base_url="http://127.0.0.1:18100")

    cstore = get_session_collab_store()
    cstore.add_collaborator("sess_other_shared", "pin_p", "viewer", workspace_id="ws_pin")
    get_replay_buffer().record(
        json.dumps({"type": "agent.delta", "session_id": "sess_other_shared", "text": "secret-other"}),
        session_id="sess_other_shared",
        workspace_id="ws_pin",
    )

    # Pinned key CANNOT read sess_other_shared even though principal is a collaborator on sess_other_shared
    resp = client.get("/api/events/stream?session_id=sess_other_shared&once=1")
    assert resp.status_code == 403

    # _steer_authorized_by_lease fails CLOSED on store error
    monkeypatch.setattr(
        "openprogram.state.session_collab.has_initialized_collab_store",
        lambda: True,
    )
    monkeypatch.setattr(
        "openprogram.state.session_collab.get_session_collab_store",
        lambda: (_ for _ in ()).throw(RuntimeError("db down")),
    )
    assert _steer_authorized_by_lease("sess_other_shared", {"steer_principal_id": "u1"}) is False

    # Undo throw for chat turn test
    monkeypatch.undo()
    _iso_env(tmp_path, monkeypatch)
    get_session_collab_store().add_collaborator("sess_turn_guard", "viewer_p", "viewer", workspace_id="default")
    sent_errors: list[tuple[str, str]] = []

    async def _fake_send_err(_ws, _sid, code: str, msg: str) -> None:
        sent_errors.append((code, msg))

    monkeypatch.setattr(_chat_turn, "_parse_chat_command", lambda _ws, _cmd: asyncio.sleep(0, result=type("_Req", (), {"session_id": "sess_turn_guard"})()))
    monkeypatch.setattr(_chat_turn, "_send_chat_error", _fake_send_err)
    fake_ws = type("_WS", (), {"scope": {"state": {"authority": {"principal_id": "viewer_p"}}}})()
    asyncio.run(_chat_turn._handle_chat(fake_ws, {"message": "hi"}))
    assert sent_errors and sent_errors[0][0] == "steering_role_forbidden"

    sent_errors.clear()
    fake_ws_driver = type("_WS", (), {"scope": {"state": {"authority": {"principal_id": "driver_p"}}}})()
    asyncio.run(_chat_turn._handle_chat(fake_ws_driver, {"message": "hi", "fencing_token": "not-an-int"}))
    assert sent_errors and sent_errors[0][0] == "invalid_fencing_token"
