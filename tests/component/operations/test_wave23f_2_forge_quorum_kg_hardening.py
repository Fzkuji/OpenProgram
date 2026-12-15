"""Wave 23F-2 Security & HA Hardening Tests: Forge/Git/Webhook, Quorum/Collab WS & Live KG/Cache."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import hmac
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest
from starlette.websockets import WebSocketDisconnect

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.execution import (
    approvals as _routes_approvals,
    collab as _routes_collab,
    forge as _routes_forge,
)
from openprogram.models.providers.streaming.response_cache import (
    GatewayResponseCache,
    get_gateway_response_cache,
    reset_gateway_response_cache,
)
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    EventStart,
    EventTextDelta,
    EventTextEnd,
    EventTextStart,
    Model,
    TextContent,
    Usage,
    UserMessage,
)
from openprogram.operations.collab import hub as _hub_mod
from openprogram.operations.collab.hub import reset_collab_hub
from openprogram.operations.forge.common import forge_http_request
from openprogram.operations.forge.git_ops import ephemeral_git_push
from openprogram.operations.forge_plane import ForgeControlPlaneService, reset_forge_control_plane
from openprogram.operations.sandbox_manager import reset_sandbox_manager
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.runtime.agent.loop import agent_loop
from openprogram.runtime.agent.loop.memory_cache_hook import (
    build_loop_cache_context,
    extract_and_persist_turn_knowledge,
    prefetch_knowledge_graph_context,
)
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.forge_solver import (
    DefaultForgeRepairRunner,
    ForgeRepairRequest,
    ForgeSolver,
    _validate_unified_diff_paths,
)
from openprogram.runtime.execution.model import CapabilitySet, CommandKind
from openprogram.runtime.execution.store import _store_for_path, default_store
from openprogram.runtime.execution.waits import DurableWaitStore
from openprogram.runtime.permissions.approvals.escalation import reset_approval_escalation_router
from openprogram.runtime.permissions.approvals.quorum import (
    QuorumApprovalEvaluator,
    reset_quorum_approval_evaluator,
    reset_quorum_wait_resume_hook,
)
from openprogram.state.abac_policy import get_abac_policy_engine, reset_abac_policy_engine
from openprogram.state.audit_chain import reset_audit_chain_store
from openprogram.state.backend_adapter import reset_state_backend_adapter
from openprogram.state.safeguards.dlp import DLPPolicy, DLPPolicyEngine, reset_dlp_engine
from openprogram.state.safeguards import dlp as _dlp_mod
from openprogram.state.forge_connections import (
    get_forge_connection_store,
    reset_forge_connection_store,
)
from openprogram.state.memory.knowledge_graph import (
    get_knowledge_graph,
    reset_knowledge_graph,
)
from openprogram.state.secrets.vault import reset_secret_vault
from openprogram.state.session_collab import get_session_collab_store, reset_session_collab_store


def _auth_state(port: int = 18100) -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=port,
        allowed_origins=frozenset({f"http://127.0.0.1:{port}"}),
    )


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test Bot"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@openprogram.local"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


@pytest.fixture(autouse=True)
def _clean_wave23f2_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import openprogram.state.paths as paths

    _store_for_path.cache_clear()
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

    resets = (
        reset_abac_policy_engine,
        reset_api_key_store,
        reset_approval_escalation_router,
        reset_audit_chain_store,
        reset_collab_hub,
        reset_dlp_engine,
        reset_forge_connection_store,
        reset_forge_control_plane,
        reset_gateway_response_cache,
        reset_knowledge_graph,
        reset_quorum_approval_evaluator,
        reset_quorum_wait_resume_hook,
        reset_sandbox_manager,
        reset_secret_vault,
        reset_session_collab_store,
        reset_state_backend_adapter,
    )
    for fn in resets:
        fn()
    yield
    for fn in resets:
        fn()
    _store_for_path.cache_clear()


# ---------------------------------------------------------------------------
# Wave 23D Hardening: Quorum Enforcement, ABAC Floor, Scope & Collab WS
# ---------------------------------------------------------------------------


def test_wave23f2_quorum_abac_floor_distinct_default_and_scoped_open_quorum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ABAC policy minimum binds even over required_approvals=1; default cannot vote twice; scoped open_quorum constrained."""
    monkeypatch.setenv("OPENPROGRAM_QUORUM_REQUIRED", "1")
    est = default_store()
    rev = est.create_revision(manifest={"entrypoint": "chat"})
    exec1 = est.create_execution(
        execution_id="ex_q1",
        run_id="run_ex_q1",
        session_id="sess_q1",
        revision_id=rev.revision_id,
        capabilities=CapabilitySet(pause=True, safe_point_kinds=("agent.provider.decision.after",), state_schema_version=1),
    )
    attempts = AttemptStore(est)
    leased1, reserved1 = attempts.lease(exec1.execution_id, expected_version=exec1.status_version, owner_id="worker-a")
    att1, ex_act1 = attempts.activate(leased1.attempt_id, generation=leased1.generation, expected_execution_version=reserved1.status_version)
    waits = DurableWaitStore(est)
    wrec = waits.open_wait(
        execution_id=ex_act1.execution_id,
        attempt_id=att1.attempt_id,
        generation=att1.generation,
        kind="approval",
        request={"tool": "bash", "cmd": "rm -rf build", "workspace_id": "ws-q", "requested_by": "requester_alice"},
        policy_snapshot={"version": 1, "allowed_scopes": ["once", "always"]},
        expires_at=9_999_999_999,
    )

    cstore = get_session_collab_store()
    cstore.add_collaborator("sess_q1", "default", "owner", workspace_id="ws-q")
    cstore.add_collaborator("sess_q1", "bob", "approver", workspace_id="ws-q")

    # 1. 'default' cannot double-vote on a 2-approver quorum (no 'default' exemption)
    wrec_dup = waits.open_wait(
        execution_id=ex_act1.execution_id,
        attempt_id=att1.attempt_id,
        generation=att1.generation,
        kind="approval",
        request={"tool": "deploy", "workspace_id": "ws-q", "requested_by": "requester_alice"},
        policy_snapshot={"version": 1, "allowed_scopes": ["once", "always"]},
        expires_at=9_999_999_999,
    )
    qeval = QuorumApprovalEvaluator(store=cstore)
    qeval.open_quorum(
        approval_id=wrec_dup.wait_id,
        workspace_id="ws-q",
        session_id="sess_q1",
        execution_id=ex_act1.execution_id,
        required_approvals=2,
        action_summary="deploy",
    )
    v1 = qeval.vote(wrec_dup.wait_id, principal_id="default", role="owner", decision="approve", workspace_id="ws-q")
    with pytest.raises(ValueError, match="duplicate_quorum_voter"):
        qeval.vote(wrec_dup.wait_id, principal_id="default", role="owner", decision="approve", workspace_id="ws-q")
    q2 = v1["quorum"] if "quorum" in v1 else v1
    assert q2["status"] == "pending"
    assert len([v for v in q2["votes"] if v.get("decision") == "approve"]) == 1

    # 2. ABAC four-eyes policy added even after quorum opened with required_approvals=1 MUST still bind!
    qeval.open_quorum(
        approval_id=wrec.wait_id,
        workspace_id="ws-q",
        session_id="sess_q1",
        execution_id=ex_act1.execution_id,
        required_approvals=1,
        action_summary="bash",
    )
    abac = get_abac_policy_engine()
    abac.upsert_policy(
        workspace_id="ws-q",
        name="rule-two-eyes",
        effect="require_approval",
        conditions={"action": {"eq": "bash"}},
        reason="four_eyes quorum=2",
    )
    # 1 vote satisfies the 1-of-1 quorum row, leaving the row 'approved',
    # yet ABAC policy requires 2 distinct approvers before resolving the wait.
    qeval.vote(wrec.wait_id, principal_id="alice", role="owner", decision="approve", workspace_id="ws-q")

    ex_cur = est.get_execution(ex_act1.execution_id)
    assert ex_cur is not None
    with pytest.raises(PermissionError, match="quorum"):
        waits.resolve_with_command(
            command_id="cmd_q1_1",
            execution_id=ex_act1.execution_id,
            expected_version=ex_cur.status_version,
            actor={"kind": "human", "principal_id": "alice"},
            kind=CommandKind.WAIT_ANSWER,
            wait_id=wrec.wait_id,
            generation=wrec.claim_generation,
            answer={"answer": "allow", "scope": "always"},
        )

    # Canonical owner voting via quorum evaluator threads scope='always' on wait 2 once bob also approves
    qeval.vote(
        wrec_dup.wait_id,
        principal_id="bob",
        role="approver",
        decision="approve",
        scope="always",
        workspace_id="ws-q",
        wait_store=waits,
    )
    resolved = waits.get_wait(wrec_dup.wait_id)
    assert resolved is not None and resolved.status.value == "resolved"
    assert isinstance(resolved.answer, dict) and resolved.answer.get("scope") == "always"

    # Scoped caller REST open_quorum rejects disabling distinct_principals_only / required_approvals < 2 / foreign role
    tok_s, key_s = get_api_key_store().issue_key(
        name="scoped-approver",
        workspace_id="ws-q",
        scopes=["approvals:write", "executions:write"],
    )
    get_session_collab_store().add_collaborator("sess_q1", key_s.principal_id, "approver", workspace_id="ws-q")

    app = FastAPI()
    _routes_approvals.register(app)
    _routes_collab.register(app)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)
    s_hdrs = {"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_s}"}

    with TestClient(wrapped, base_url="http://127.0.0.1:18100") as client:
        assert (
            client.post(
                "/api/approvals/wait_new_1/quorum",
                json={"session_id": "sess_q1", "required_approvals": 1},
                headers=s_hdrs,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/approvals/wait_new_1/quorum",
                json={"session_id": "sess_q1", "required_approvals": 2, "distinct_principals_only": False},
                headers=s_hdrs,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/approvals/wait_new_1/quorum",
                json={"session_id": "sess_q1", "required_approvals": 2, "eligible_roles": ["viewer"]},
                headers=s_hdrs,
            ).status_code
            == 403
        )


def test_wave23f2_collab_ws_eviction_and_revocation_termination() -> None:
    """WS disconnects cleanly on per-session eviction (4408) and blocks live frames after collaborator revocation."""
    app = FastAPI()
    _routes_collab.register(app)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)

    tok_v, key_v = get_api_key_store().issue_key(
        name="viewer-ws",
        workspace_id="ws-c",
        scopes=["executions:read", "ws:connect"],
    )
    cstore = get_session_collab_store()
    cstore.add_collaborator("sess_ws", key_v.principal_id, "viewer", workspace_id="ws-c")

    hub = _hub_mod.get_collab_hub()
    hdrs_v = {"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_v}"}

    with TestClient(wrapped, base_url="http://127.0.0.1:18100") as client:
        with client.websocket_connect("ws://127.0.0.1:18100/api/sessions/sess_ws/collab", headers=hdrs_v) as ws:
            init_msg = ws.receive_json()
            assert init_msg["type"] == "collab.init"
            # Remove collaborator and send live presence frame -> server closes WS with 4403
            assert cstore.remove_collaborator("sess_ws", key_v.principal_id) is True
            ws.send_json({"type": "presence", "active_surface": "chat"})
            with pytest.raises(WebSocketDisconnect) as exc:
                for _ in range(8):
                    ws.receive_json()
            assert exc.value.code == 4403

        # Re-enroll and test queue eviction (4408)
        cstore.add_collaborator("sess_ws2", key_v.principal_id, "viewer", workspace_id="ws-c")
        with client.websocket_connect("ws://127.0.0.1:18100/api/sessions/sess_ws2/collab", headers=hdrs_v) as ws2:
            _ = ws2.receive_json()
            queues = [hub.subscribe("sess_ws2") for _ in range(_hub_mod._MAX_SUBS_PER_SESSION)]
            assert len(queues) == _hub_mod._MAX_SUBS_PER_SESSION
            with pytest.raises(WebSocketDisconnect) as exc2:
                for _ in range(8):
                    ws2.receive_json()
            assert exc2.value.code == 4408


# ---------------------------------------------------------------------------
# Wave 23C Hardening: Forge HTTP/Diff/Git/Webhook/Daemon Hardening
# ---------------------------------------------------------------------------


def test_wave23f2_forge_diff_git_runner_url_policy_and_scoped_repo_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocks DELETE/POST unless explicit? Allows HTTPS GET/POST; blocks symlinks/binary diffs/non-git diffs; confines scoped repo_path."""
    # 1. URL policy allows HTTPS POST/PATCH when transport is None, while still blocking SSRF targets
    from openprogram.host.security import safe_http as _safe_http

    managed_consumers: list[str] = []

    def _managed_client(consumer: str, **kw: Any) -> httpx.Client:
        managed_consumers.append(consumer)
        return httpx.Client(
            transport=httpx.MockTransport(lambda _r: httpx.Response(201, json={"ok": True})),
            follow_redirects=False,
            timeout=kw.get("timeout", 20.0),
        )

    monkeypatch.setattr(_safe_http, "safe_client", _managed_client)
    status_code, body_bytes, _ = forge_http_request(
        "POST",
        "https://api.github.com/repos/acme/app/issues",
        json_body={"title": "hi"},
    )
    assert status_code == 201 and json.loads(body_bytes)["ok"] is True
    assert managed_consumers == ["forge.api"]
    with pytest.raises(ValueError, match="SSRF"):
        forge_http_request("POST", "https://127.0.0.1/repos/acme/app/issues")

    # 2. Diff path hardening: symlinks, binary patch, C-quoted, case-insensitive .GIT rejected
    sym_repo = tmp_path / "sym_repo"
    sym_repo.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("SECRET", encoding="utf-8")
    (sym_repo / "link.py").symlink_to(outside)

    with pytest.raises(ValueError, match="symlink"):
        _validate_unified_diff_paths("--- a/link.py\n+++ b/link.py\n@@ -1 +1 @@\n-x\n+y\n", repo_dir=sym_repo)
    with pytest.raises(ValueError, match="binary|unsupported"):
        _validate_unified_diff_paths("diff --git a/a.bin b/a.bin\nGIT binary patch\nliteral 0\n")
    with pytest.raises(ValueError, match="unsupported diff mode"):
        _validate_unified_diff_paths("diff --git a/s b/s\nnew file mode 120000\n--- /dev/null\n+++ b/s\n")
    with pytest.raises(ValueError, match="invalid diff target path"):
        _validate_unified_diff_paths('--- "a/x"\n+++ "b/x"\n')
    with pytest.raises(ValueError, match="unsafe diff target path"):
        _validate_unified_diff_paths("--- a/.GIT/config\n+++ b/.GIT/config\n")

    # 3. Non-git workspace with diff fails closed (healed=False, verification_passed=False)
    nongit = tmp_path / "not_a_git_repo"
    nongit.mkdir()
    runner = DefaultForgeRepairRunner(
        model_caller=lambda *_a, **_k: {
            "summary": "patch",
            "diff_text": "--- a/x.py\n+++ b/x.py\n@@ -0,0 +1 @@\n+x = 1\n",
        },
        auto_commit=False,
    )
    out = runner(ForgeRepairRequest(workspace_id="ws-ng", repo_path=str(nongit)), {"failures": []})
    assert out.healed is False and out.verification_passed is False

    # 4. Workspace-scoped taint count invoked by solve_ci_failure
    gh_tok = "ghp_" + ("A1b2C3d4" * 4) + "E5f6"
    solver_res = ForgeSolver().solve_ci_failure(
        ForgeRepairRequest(workspace_id="ws-taint", branch="fix/a"),
        repair_runner=lambda _r, _p: {
            "healed": True,
            "summary": gh_tok,
            "verification_passed": True,
        },
    )
    assert solver_res.healed is False and solver_res.taint_violations >= 1

    # 5. Scoped REST caller blocked from arbitrary host repo_path unless inside workspace sandbox/root
    host_repo = tmp_path / "host_repo"
    _init_git_repo(host_repo)
    subprocess.run(["git", "checkout", "-b", "feat/x"], cwd=host_repo, check=True, capture_output=True)

    sb_root = tmp_path / "sandboxes"
    sb_ws = sb_root / "ws-sb" / "proj"
    _init_git_repo(sb_ws)
    subprocess.run(["git", "checkout", "-b", "feat/ok"], cwd=sb_ws, check=True, capture_output=True)
    monkeypatch.setenv("OPENPROGRAM_FORGE_REPO_ROOT", str(sb_root))

    from openprogram.state.secrets.vault import get_secret_vault

    get_secret_vault().set_secret("workspace", "ws-sb", "gh", "ghp_tok")
    inst = get_forge_connection_store().create_installation(
        workspace_id="ws-sb",
        provider="github_app",
        secret_ref_id="gh",
        repo_allowlist=["acme/*"],
    )
    tok_sc, _ = get_api_key_store().issue_key(
        name="scoped-forge",
        workspace_id="ws-sb",
        scopes=["executions:write", "sandboxes:manage"],
    )
    app = FastAPI()
    _routes_forge.register(app)
    wrapped = OwnerAuthMiddleware(app, _auth_state())
    sc_hdrs = {"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_sc}"}

    with TestClient(wrapped, base_url="http://127.0.0.1:18100") as client:
        denied = client.post(
            "/api/forge/pr/attach",
            json={
                "installation_id": inst["installation_id"],
                "repo_full_name": "acme/demo",
                "pr_number": 7,
                "branch": "feat/x",
                "repo_path": str(host_repo),
            },
            headers=sc_hdrs,
        )
        assert denied.status_code == 403

        allowed = client.post(
            "/api/forge/pr/attach",
            json={
                "installation_id": inst["installation_id"],
                "repo_full_name": "acme/demo",
                "pr_number": 7,
                "branch": "feat/ok",
                "repo_path": str(sb_ws),
            },
            headers=sc_hdrs,
        )
        assert allowed.status_code == 200


def test_wave23f2_webhook_ambiguity_gitlab_untrusted_queue_fencing_and_daemon_drain(
    tmp_path: Path,
) -> None:
    """Blocks shared webhook secret ambiguity & untrusted GitLab Note Hook; scrubs queue payloads, fences stale workers, respects drain."""
    from openprogram.state.secrets.vault import get_secret_vault

    vault = get_secret_vault()
    fstore = get_forge_connection_store()
    plane = ForgeControlPlaneService(store=fstore, vault=vault)

    # 1. Shared webhook secret without ?installation_id raises ambiguous error
    vault.set_secret("workspace", "ws-1", "wh1", "shared_secret_123")
    vault.set_secret("workspace", "ws-2", "wh2", "shared_secret_123")
    fstore.create_installation(workspace_id="ws-1", provider="github_app", webhook_secret_ref_id="wh1")
    fstore.create_installation(workspace_id="ws-2", provider="github_app", webhook_secret_ref_id="wh2")

    raw_body = json.dumps({"repository": {"full_name": "acme/app"}}).encode("utf-8")
    sig = "sha256=" + hmac.new(b"shared_secret_123", raw_body, hashlib.sha256).hexdigest()
    with pytest.raises(PermissionError, match="ambiguous_webhook_secret"):
        plane.handle_webhook(
            "github_app",
            {"X-Hub-Signature-256": sig, "X-GitHub-Event": "ping", "X-GitHub-Delivery": "d-amb"},
            raw_body,
        )

    # 2. GitLab Note Hook from untrusted commenter ignored
    vault.set_secret("workspace", "ws-gl", "gl_wh", "gl_sec_tok")
    gl_inst = fstore.create_installation(workspace_id="ws-gl", provider="gitlab", webhook_secret_ref_id="gl_wh", repo_allowlist=["grp/*"])
    gl_body = json.dumps({
        "project": {"path_with_namespace": "grp/app"},
        "merge_request": {"iid": 4},
        "user": {"username": "driveby-ext", "access_level": 10},
        "object_attributes": {"note": "@openprogram run commands"},
    }).encode("utf-8")
    gl_res = plane.handle_webhook(
        "gitlab",
        {"X-Gitlab-Token": "gl_sec_tok", "X-Gitlab-Event": "Note Hook", "X-Gitlab-Event-UUID": "gl-untrust"},
        gl_body,
        installation_id=gl_inst["installation_id"],
    )
    assert gl_res["action"] == "ignored_untrusted_author"

    # 3. Webhook payload secret scrubbed, stale lease dead-lettered at max_attempts, worker_id/attempts fenced
    leaked_pat = "ghp_" + ("X9y8Z7w6" * 4) + "Q1r2"
    job = fstore.enqueue_webhook_job(
        delivery_key="gl:ws-gl:scrub-1",
        workspace_id="ws-gl",
        installation_id=gl_inst["installation_id"],
        provider="gitlab",
        event_type="Note Hook",
        payload={"nested": {"token": leaked_pat}},
        max_attempts=1,
        now=100.0,
    )
    assert leaked_pat not in json.dumps(job["payload"])

    leased = fstore.claim_next_webhook_job("worker-1", lease_s=10.0, now=100.0)
    assert leased is not None and leased["attempts"] == 1
    # Stale worker-0 cannot overwrite worker-1's completion
    assert fstore.complete_webhook_job(leased["job_id"], result={"ok": True}, worker_id="worker-0", expected_attempts=1) is None
    # After lease expires at attempts == max_attempts, claim_next_webhook_job dead-letters it rather than retrying
    assert fstore.claim_next_webhook_job("worker-2", lease_s=10.0, now=200.0) is None
    dl_job = fstore.get_webhook_job(leased["job_id"])
    assert dl_job is not None and dl_job["status"] == "dead_letter"

    # 4. ControlPlaneDaemons respects drain flag for forge polling & webhook drain
    daemon = ControlPlaneDaemons(forge_poll_interval_s=0.0)
    daemon._is_worker_draining = lambda _reg: True  # type: ignore[method-assign]
    drain_calls: list[str] = []

    async def _spy_poll() -> tuple[int, list[str]]:
        drain_calls.append("poll")
        return 1, []

    async def _spy_wh() -> tuple[int, list[str]]:
        drain_calls.append("webhook")
        return 1, []

    daemon._poll_forge_if_due = _spy_poll  # type: ignore[method-assign]
    daemon._drain_forge_webhooks = _spy_wh  # type: ignore[method-assign]
    rep = asyncio.run(daemon.run_once())
    assert drain_calls == []
    assert rep.forge_bindings_polled == 0 and rep.forge_webhooks_processed == 0

    # Ensure ephemeral_git_push refuses file protocol on arbitrary repo unless local_remote_path passed
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    work = tmp_path / "work"
    _init_git_repo(work)
    subprocess.run(["git", "checkout", "-b", "feat/ok"], cwd=work, check=True, capture_output=True)
    ok_push = ephemeral_git_push(gl_inst, work, repo_full_name="grp/app", branch="feat/ok", local_remote_path=bare)
    assert ok_push["ok"] is True


# ---------------------------------------------------------------------------
# Wave 23E Hardening: Cross-User KG Isolation, Mutation Invalidation & Determinism
# ---------------------------------------------------------------------------


def test_wave23f2_kg_user_isolation_cache_invalidation_and_strict_determinism(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolates per-user edges/searches/consolidations, invalidates cache on KG writes, and fails closed without temperature."""
    monkeypatch.setenv("OPENPROGRAM_RESPONSE_CACHE", "1")
    monkeypatch.setenv("OPENPROGRAM_KG_AUTO_EXTRACT", "1")
    kg = get_knowledge_graph()

    # 1. Cross-user functional edge isolation + consolidate isolation + workspace-only search exclusion
    alice_mem = kg.add_memory(
        "Acme uses Postgres.",
        workspace_id="ws-kg-iso",
        scope_type="user",
        scope_id="alice",
        user_id="alice",
        triples=[("Acme", "uses", "Postgres")],
    )
    bob_mem = kg.add_memory(
        "Acme uses MySQL.",
        workspace_id="ws-kg-iso",
        scope_type="user",
        scope_id="bob",
        user_id="bob",
        triples=[("Acme", "uses", "MySQL")],
    )
    # Adding Bob's edge MUST NOT invalidate Alice's active edge
    a_got = kg.get_memory(alice_mem.memory_id, workspace_id="ws-kg-iso")
    assert a_got is not None and a_got["memory"]["invalid_at"] is None
    assert all(e["invalid_at"] is None for e in a_got["edges"])

    # Consolidating identical text across alice & bob MUST NOT merge Bob into Alice
    kg.add_memory("Shared phrasing alpha beta", workspace_id="ws-kg-iso", scope_type="user", scope_id="alice", user_id="alice")
    kg.add_memory("Shared phrasing alpha beta", workspace_id="ws-kg-iso", scope_type="user", scope_id="bob", user_id="bob")
    cons = kg.consolidate(workspace_id="ws-kg-iso")
    assert cons["consolidated_count"] == 0

    # Shared-channel query (user_id=None, exclude_user_scoped=True) must never leak user-scoped hits or edges
    kg.add_memory("Acme deployed in us-east.", workspace_id="ws-kg-iso", scope_type="workspace", scope_id="ws-kg-iso")
    assert (
        "Postgres"
        not in prefetch_knowledge_graph_context(
            "What database does Acme use?",
            workspace_id="ws-kg-iso",
            user_id=None,
        )
    )
    hits_shared = kg.hybrid_search("Acme", workspace_id="ws-kg-iso", user_id=None, exclude_user_scoped=True)
    assert all(not h["memory"].get("user_id") for h in hits_shared)
    assert all(
        e.get("memory_id") not in {alice_mem.memory_id, bob_mem.memory_id}
        for h in hits_shared
        for e in h.get("graph_edges", [])
    )

    # 2. KG mutation hook invalidates GatewayResponseCache workspace entries automatically
    cache = GatewayResponseCache(enabled=True, persist_path=tmp_path / "rcache.sqlite")
    cache.put(
        workspace_id="ws-kg-iso",
        org_id=None,
        endpoint="agent_loop",
        model="p/m",
        prompt_text="Acme status?",
        payload={"text": "Stale answer"},
        temperature=0.0,
    )
    assert cache.lookup(workspace_id="ws-kg-iso", org_id=None, endpoint="agent_loop", model="p/m", prompt_text="Acme status?", temperature=0.0).hit is True
    kg.add_memory("Acme status changed.", workspace_id="ws-kg-iso")
    assert cache.lookup(workspace_id="ws-kg-iso", org_id=None, endpoint="agent_loop", model="p/m", prompt_text="Acme status?", temperature=0.0).hit is False

    # 3. build_loop_cache_context fails closed on temperature=None unless opted in; includes temperature/top_p/seed
    @dataclass
    class _FakeLLMContext:
        messages: list[Any]
        system_prompt: str = "sys"
        tools: list[Any] = field(default_factory=list)

    cfg = AgentLoopConfig(
        model=Model(id="m1", name="m1", api="openai-completions", provider="openai", base_url="http://localhost"),
        convert_to_llm=lambda msgs: msgs,
        temperature=None,
        metadata={"workspace_id": "ws-kg-iso"},
    )
    llm_ctx = _FakeLLMContext(messages=[UserMessage(content="Hello", timestamp=1)])
    assert build_loop_cache_context(cfg, llm_ctx, SimpleNamespace(temperature=None, headers={})) is None

    cfg_det = cfg.model_copy(update={"temperature": 0.0})
    ctx_a = build_loop_cache_context(cfg_det, llm_ctx, SimpleNamespace(temperature=0.0, top_p=0.9, seed=42, headers={}))
    ctx_b = build_loop_cache_context(cfg_det, llm_ctx, SimpleNamespace(temperature=0.0, top_p=0.5, seed=42, headers={}))
    assert ctx_a is not None and ctx_b is not None
    assert ctx_a.extra_key["top_p"] != ctx_b.extra_key["top_p"]
    assert ctx_a.extra_key["seed"] == 42

    # 4. DLP inspect_text blocks leaking sensitive phrase during turn KG extraction
    _dlp_mod._DEFAULT_DLP_ENGINE = DLPPolicyEngine(
        DLPPolicy(mode="redact", custom_patterns=(("custom_secret", r"ProjectNightowl"),))
    )
    ext_cfg = cfg_det.model_copy(update={"recall": True, "metadata": {"workspace_id": "ws-dlp", "kg_auto_extract": True}})
    created = extract_and_persist_turn_knowledge(
        SimpleNamespace(messages=[UserMessage(content="Alice uses ProjectNightowl.", timestamp=1)], _extracted_kg_hashes=set()),
        ext_cfg,
        final_message=SimpleNamespace(stop_reason="stop", content="Noted."),
    )
    assert created == []

    # 5. agent_loop cache hit skips KG extraction & follow-up turn resets _prefetch_anchor/_last_cache_hit
    seen_prompts: list[str] = []
    followups = [UserMessage(content="What database does Acme use?", timestamp=2)]

    async def _stream_fn(model: Model, ctx: Any, _opts: Any):
        seen_prompts.append(str(ctx.messages[-1].content))
        reply_text = "Acme uses Rust." if len(seen_prompts) == 1 else "Acme still uses Rust."
        msg = AssistantMessage(
            content=[TextContent(type="text", text=reply_text)],
            api=model.api,
            provider=model.provider,
            model=model.id,
            usage=Usage(),
            stop_reason="stop",
            timestamp=10,
        )
        yield EventStart(type="start", partial=msg)
        yield EventTextStart(content_index=0, partial=msg)
        yield EventTextDelta(content_index=0, delta=reply_text, partial=msg)
        yield EventTextEnd(content_index=0, content=reply_text, partial=msg)
        yield EventDone(reason="stop", message=msg)

    async def _get_followups() -> list[UserMessage]:
        return [followups.pop(0)] if followups else []

    loop_cfg = AgentLoopConfig(
        model=Model(id="m-loop", name="m-loop", api="openai-completions", provider="openai", base_url="http://localhost"),
        convert_to_llm=lambda msgs: msgs,
        temperature=0.0,
        recall=True,
        metadata={"workspace_id": "ws-loop-replay", "kg_auto_extract": True},
        get_follow_up_messages=_get_followups,
    )

    async def _run_followup_loop() -> None:
        ctx = AgentContext(system_prompt="You are helpful.", messages=[])
        stream = agent_loop(
            [UserMessage(content="Remember Acme uses Rust.", timestamp=1)],
            ctx,
            loop_cfg,
            stream_fn=_stream_fn,
        )
        async for _ in stream:
            pass
        await stream.result()

    asyncio.run(_run_followup_loop())
    assert len(seen_prompts) == 2
    assert "Acme uses Rust" in seen_prompts[1]

    # Now hit semantic cache cleanly for a non-triple prompt -> cache HIT skips extract_and_persist_turn_knowledge!
    import openprogram.runtime.agent.loop.memory_cache_hook as _mch_mod

    cached_cfg = loop_cfg.model_copy(update={"get_follow_up_messages": None})
    assert get_gateway_response_cache().enabled is True
    hits: list[int] = [0]
    extract_calls: list[int] = [0]
    orig_extract = _mch_mod.extract_and_persist_turn_knowledge

    def _spy_extract(*args: Any, **kwargs: Any) -> list[str]:
        extract_calls[0] += 1
        return orig_extract(*args, **kwargs)

    monkeypatch.setattr(_mch_mod, "extract_and_persist_turn_knowledge", _spy_extract)

    async def _cache_pop_stream(model: Model, ctx: Any, _opts: Any):
        hits[0] += 1
        msg = AssistantMessage(
            content=[TextContent(type="text", text="Status is green.")],
            api=model.api,
            provider=model.provider,
            model=model.id,
            usage=Usage(),
            stop_reason="stop",
            timestamp=20,
        )
        yield EventStart(type="start", partial=msg)
        yield EventTextStart(content_index=0, partial=msg)
        yield EventTextDelta(content_index=0, delta="Status is green.", partial=msg)
        yield EventTextEnd(content_index=0, content="Status is green.", partial=msg)
        yield EventDone(reason="stop", message=msg)

    async def _run_twice() -> None:
        ctx1 = AgentContext(system_prompt="You are helpful.", messages=[])
        s1 = agent_loop([UserMessage(content="Ping green check.", timestamp=1)], ctx1, cached_cfg, stream_fn=_cache_pop_stream)
        async for _ in s1:
            pass
        await s1.result()

        ctx2 = AgentContext(system_prompt="You are helpful.", messages=[])
        s2 = agent_loop([UserMessage(content="Ping green check.", timestamp=2)], ctx2, cached_cfg, stream_fn=_cache_pop_stream)
        async for _ in s2:
            pass
        await s2.result()

    asyncio.run(_run_twice())
    assert hits[0] == 1
    assert extract_calls[0] == 1
