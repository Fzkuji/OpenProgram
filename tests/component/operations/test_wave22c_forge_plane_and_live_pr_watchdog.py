"""Wave 22C tests: GitHub App/GitLab/Linear Forge Plane, Live PRWatchdog, Webhooks, Stacked PRs & SDK v2."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
from pathlib import Path
import subprocess
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.execution import forge as _routes_forge
from openprogram.operations.forge import (
    GitHubAppClient,
    GitLabClient,
    LinearClient,
    mint_github_app_jwt,
)
from openprogram.operations.forge_plane import (
    ForgeControlPlaneService,
    reset_forge_control_plane,
)
from openprogram.operations.pr_watchdog import (
    _SQL_V1_POSTGRES as _PRW_SQL_V1_POSTGRES,
    get_pr_watchdog_service,
    reset_pr_watchdog_service,
)
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.state.audit_chain import reset_audit_chain_store
from openprogram.state.forge_connections import (
    _SQL_V1_POSTGRES as _FORGE_SQL_V1_POSTGRES,
    get_forge_connection_store,
    has_initialized_forge_store,
    reset_forge_connection_store,
)
from openprogram.state.secrets.vault import get_secret_vault, reset_secret_vault
from openprogram.state.test_quarantine import (
    get_flaky_test_quarantine_store,
    reset_flaky_test_quarantine_store,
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
def _clean_wave22c_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    for fn in (
        reset_forge_control_plane,
        reset_forge_connection_store,
        reset_pr_watchdog_service,
        reset_secret_vault,
        reset_flaky_test_quarantine_store,
        reset_audit_chain_store,
        reset_api_key_store,
    ):
        fn()
    yield
    for fn in (
        reset_forge_control_plane,
        reset_forge_connection_store,
        reset_pr_watchdog_service,
        reset_secret_vault,
        reset_flaky_test_quarantine_store,
        reset_audit_chain_store,
        reset_api_key_store,
    ):
        fn()


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=path, check=True, capture_output=True)
    (path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init main"], cwd=path, check=True, capture_output=True)


def test_wave22c_github_app_jwt_live_pr_watchdog_quarantine_and_check_run(tmp_path: Path):
    # Cold start: forge DB not initialized
    assert has_initialized_forge_store() is False

    # 1. Generate ephemeral 2048-bit RSA key & verify RS256 JWT signature cryptographically
    priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = priv_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    jwt_tok = mint_github_app_jwt("12345", priv_pem, now=1_700_000_000.0)
    hdr_b64, pay_b64, sig_b64 = jwt_tok.split(".")
    pad_sig = base64.urlsafe_b64decode(sig_b64 + "=" * (-len(sig_b64) % 4))
    priv_key.public_key().verify(pad_sig, f"{hdr_b64}.{pay_b64}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    payload_obj = json.loads(base64.urlsafe_b64decode(pay_b64 + "=" * (-len(pay_b64) % 4)))
    assert payload_obj["iss"] == "12345"

    # 2. Seed real git repo + SecretVault + Forge installation + FlakyTestQuarantine
    repo = tmp_path / "gh_repo"
    _init_git_repo(repo)
    subprocess.run(["git", "checkout", "-b", "feat/fix-ci"], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "feat change"], cwd=repo, check=True, capture_output=True)
    head_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    vault = get_secret_vault()
    vault.set_secret("workspace", "ws-gh", "gh_pem", priv_pem)
    fstore = get_forge_connection_store()
    inst = fstore.create_installation(
        workspace_id="ws-gh",
        provider="github_app",
        external_account="12345",
        secret_ref_id="gh_pem",
        repo_allowlist=["acme/*"],
        policy={"app_id": "12345", "installation_external_id": "9988"},
    )

    # Mark flaky test suite::flaky_network as quarantined
    qstore = get_flaky_test_quarantine_store()
    qstore.set_quarantine(
        "tests/test_net.py::test_flaky_ping",
        quarantined=True,
        workspace_id="ws-gh",
        reason="flaky dns",
    )

    # 3. Mock GitHub REST endpoints: attempt 0 fails real check + flaky check; repair_runner fixes; attempt 1 passes!
    state = {"repaired": False, "posted_checks": [], "posted_comments": [], "token_calls": 0}

    def _gh_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/app/installations/9988/access_tokens":
            state["token_calls"] += 1
            return httpx.Response(201, json={"token": "ghs_install_tok_xyz"})
        assert request.headers.get("authorization") == "Bearer ghs_install_tok_xyz"
        if request.method == "GET" and path.endswith("/check-runs"):
            if state["repaired"]:
                return httpx.Response(200, json={
                    "check_runs": [
                        {"id": 101, "name": "pytest-unit", "status": "completed", "conclusion": "success"},
                    ]
                })
            return httpx.Response(200, json={
                "check_runs": [
                    {
                        "id": 101,
                        "name": "pytest-unit",
                        "status": "completed",
                        "conclusion": "failure",
                        "output": {"summary": "1 failed"},
                    },
                    {
                        "id": 102,
                        "name": "pytest-flaky",
                        "status": "completed",
                        "conclusion": "failure",
                        "output": {"summary": "tests/test_net.py::test_flaky_ping FAILED"},
                    },
                ]
            })
        if request.method == "GET" and "/actions/jobs/101/logs" in path:
            return httpx.Response(200, text="AssertionError: expected 2\nTOKEN=sk-1234567890abcdefghij\n")
        if request.method == "GET" and "/actions/jobs/102/logs" in path:
            return httpx.Response(200, text="tests/test_net.py::test_flaky_ping FAILED\n")
        if request.method == "POST" and path.endswith("/check-runs"):
            body = json.loads(request.content.decode("utf-8"))
            body["id"] = 555
            state["posted_checks"].append(body)
            return httpx.Response(201, json=body)
        if request.method == "POST" and path.endswith("/comments"):
            body = json.loads(request.content.decode("utf-8"))
            state["posted_comments"].append(body)
            return httpx.Response(201, json={"id": 888, **body})
        return httpx.Response(404, json={"message": f"unexpected {request.method} {path}"})

    transport = httpx.MockTransport(_gh_handler)
    plane = ForgeControlPlaneService()
    attached = plane.attach_pr_watchdog(
        workspace_id="ws-gh",
        installation_id=inst["installation_id"],
        repo_full_name="acme/core",
        pr_number=42,
        branch="feat/fix-ci",
        base_branch="main",
        head_sha=head_sha,
        repo_path=str(repo),
        preview_url="https://preview.local/sbx/42?sig=abc",
    )
    binding_id = attached["binding"]["binding_id"]
    captured_prompts: list[str] = []

    def _repair_runner(_req, prompt: str) -> dict[str, Any]:
        captured_prompts.append(prompt)
        state["repaired"] = True
        return {"healed": True, "summary": "Fixed assertion & verified clean", "cost_usd": 0.04, "verification_passed": True}

    res = plane.heal_binding(
        binding_id,
        workspace_id="ws-gh",
        transport=transport,
        repair_runner=_repair_runner,
    )
    assert res["watchdog_run"]["status"] == "passed"
    assert res["watchdog_run"]["repair_attempts"] == 1
    assert res["binding"]["status"] == "passed"
    assert res["binding"]["check_run_id"] == "555"
    # Secret token from Actions log MUST have been scrubbed before reaching repair_runner prompt!
    assert len(captured_prompts) == 1
    assert "sk-1234567890abcdefghij" not in captured_prompts[0]
    assert "pytest-flaky" not in captured_prompts[0]
    assert state["token_calls"] == 1
    assert state["posted_checks"][0]["details_url"] == "https://preview.local/sbx/42?sig=abc"
    assert "https://preview.local/sbx/42?sig=abc" in state["posted_comments"][0]["body"]


def test_wave22c_gitlab_linear_and_stacked_pr_rebase(tmp_path: Path):
    # 1. GitLab Client + Linear Client
    vault = get_secret_vault()
    vault.set_secret("workspace", "ws-stack", "gl_pat", "glpat-secret-1")
    vault.set_secret("workspace", "ws-stack", "lin_key", "lin_api_secret_1")
    fstore = get_forge_connection_store()
    gl_inst = fstore.create_installation(
        workspace_id="ws-stack",
        provider="gitlab",
        secret_ref_id="gl_pat",
    )
    lin_inst = fstore.create_installation(
        workspace_id="ws-stack",
        provider="linear",
        secret_ref_id="lin_key",
    )

    gl_seen: list[tuple[str, str]] = []

    def _gl_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("private-token") == "glpat-secret-1"
        gl_seen.append((req.method, req.url.path))
        if req.url.path.endswith("/merge_requests/7/pipelines"):
            return httpx.Response(200, json=[{"id": 3001}])
        if req.url.path.endswith("/pipelines/3001/jobs"):
            return httpx.Response(200, json=[{"id": 91, "name": "test", "status": "failed", "failure_reason": "script_failure"}])
        if req.url.path.endswith("/jobs/91/trace"):
            return httpx.Response(200, text="Bearer secretbearer1234567890abcdef failed test")
        if "/statuses/" in req.url.path:
            return httpx.Response(201, json={"state": "success"})
        if req.url.path.endswith("/notes"):
            return httpx.Response(201, json={"id": 11, **json.loads(req.content.decode("utf-8"))})
        return httpx.Response(404)

    gl = GitLabClient(gl_inst, vault=vault, transport=httpx.MockTransport(_gl_handler))
    jobs = gl.list_mr_pipeline_jobs("group/proj", 7)
    assert jobs[0]["conclusion"] == "failure"
    trace = gl.fetch_job_trace("group/proj", 91)
    assert "secretbearer1234567890abcdef" not in trace
    assert gl.set_commit_status("group/proj", "abc123", state="success")["state"] == "success"
    note = gl.post_mr_note("group/proj", 7, "Ready w/ token Bearer abcd1234efgh5678ijkl")
    assert "abcd1234efgh5678ijkl" not in note["body"]

    lin_calls: list[str] = []

    def _lin_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("authorization") == "lin_api_secret_1"
        body = json.loads(req.content.decode("utf-8"))
        q = body["query"]
        if "IssueDetails" in q:
            lin_calls.append("get")
            return httpx.Response(200, json={"data": {"issue": {
                "id": "iss-uuid-1",
                "identifier": "ENG-101",
                "title": "Fix timeout",
                "description": "Increase retry timeout",
                "url": "https://linear.app/acme/issue/ENG-101",
                "state": {"id": "st-1", "name": "Todo", "type": "unstarted"},
            }}})
        if "IssueCommentCreate" in q:
            lin_calls.append("comment")
            return httpx.Response(200, json={"data": {"commentCreate": {"success": True, "comment": {"id": "c1", "body": body["variables"]["body"]}}}})
        if "IssueUpdateState" in q:
            lin_calls.append("state")
            return httpx.Response(200, json={"data": {"issueUpdate": {"success": True}}})
        return httpx.Response(404)

    plane = ForgeControlPlaneService()
    lin_res = plane.sync_linear_issue_run(
        lin_inst["installation_id"],
        "iss-uuid-1",
        workspace_id="ws-stack",
        preview_url="https://preview.local/p1",
        update_state_id="st-done",
        transport=httpx.MockTransport(_lin_handler),
        repair_runner=lambda _r, _p: {"healed": True, "summary": "Timeout patched", "verification_passed": True},
    )
    assert lin_calls == ["get", "comment", "state"]
    assert lin_res["solver_result"]["healed"] is True
    assert "https://preview.local/p1" in lin_res["comment"]["comment"]["body"]

    # 2. Real 3-PR Git Stack Rebase (main -> pr1 -> pr2 -> pr3)
    repo = tmp_path / "stack_repo"
    _init_git_repo(repo)
    subprocess.run(["git", "checkout", "-b", "pr-1", "main"], cwd=repo, check=True, capture_output=True)
    (repo / "f1.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "f1.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "pr1 commit"], cwd=repo, check=True, capture_output=True)

    subprocess.run(["git", "checkout", "-b", "pr-2", "pr-1"], cwd=repo, check=True, capture_output=True)
    (repo / "f2.py").write_text("y = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "f2.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "pr2 commit"], cwd=repo, check=True, capture_output=True)

    subprocess.run(["git", "checkout", "-b", "pr-3", "pr-2"], cwd=repo, check=True, capture_output=True)
    (repo / "f3.py").write_text("z = 3\n", encoding="utf-8")
    subprocess.run(["git", "add", "f3.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "pr3 commit"], cwd=repo, check=True, capture_output=True)

    # Advance pr-1 with a new commit; pr-2 & pr-3 are now stale behind pr-1
    subprocess.run(["git", "checkout", "pr-1"], cwd=repo, check=True, capture_output=True)
    (repo / "f1_extra.py").write_text("extra = 99\n", encoding="utf-8")
    subprocess.run(["git", "add", "f1_extra.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "pr1 update"], cwd=repo, check=True, capture_output=True)
    pr1_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    b1 = plane.attach_pr_watchdog(
        workspace_id="ws-stack", installation_id=gl_inst["installation_id"],
        repo_full_name="group/proj", pr_number=1, branch="pr-1", base_branch="main", head_sha=pr1_sha, repo_path=str(repo),
    )["binding"]
    b2 = plane.attach_pr_watchdog(
        workspace_id="ws-stack", installation_id=gl_inst["installation_id"],
        repo_full_name="group/proj", pr_number=2, branch="pr-2", base_branch="pr-1", repo_path=str(repo),
        parent_binding_id=b1["binding_id"],
    )["binding"]
    b3 = plane.attach_pr_watchdog(
        workspace_id="ws-stack", installation_id=gl_inst["installation_id"],
        repo_full_name="group/proj", pr_number=3, branch="pr-3", base_branch="pr-2", repo_path=str(repo),
        parent_binding_id=b2["binding_id"],
    )["binding"]

    stack_res = plane.rebase_stack(b1["binding_id"], workspace_id="ws-stack")
    assert stack_res["conflicts"] == []
    assert [r["branch"] for r in stack_res["rebased"]] == ["pr-2", "pr-3"]
    # Verify f1_extra.py is now present on pr-3 after cascading rebase!
    subprocess.run(["git", "checkout", "pr-3"], cwd=repo, check=True, capture_output=True)
    assert (repo / "f1_extra.py").exists()
    assert fstore.get_pr_binding(b3["binding_id"], workspace_id="ws-stack")["head_sha"] != ""


def test_wave22c_webhook_signatures_replay_dedup_allowlist_and_mentions():
    vault = get_secret_vault()
    vault.set_secret("workspace", "ws-wh", "wh_sec", "super_wh_secret")
    vault.set_secret("workspace", "ws-wh", "api_pat", "pat_tok_abc")
    vault.set_secret("workspace", "ws-wh", "lin_sec", "linear_wh_secret")
    vault.set_secret("workspace", "ws-wh", "gl_sec", "gitlab_wh_token")

    fstore = get_forge_connection_store()
    gh_inst = fstore.create_installation(
        workspace_id="ws-wh",
        provider="github_app",
        secret_ref_id="api_pat",
        webhook_secret_ref_id="wh_sec",
        repo_allowlist=["org/allowed"],
        policy={"auth_mode": "token"},
    )
    gl_inst = fstore.create_installation(
        workspace_id="ws-wh",
        provider="gitlab",
        secret_ref_id="api_pat",
        webhook_secret_ref_id="gl_sec",
    )
    lin_inst = fstore.create_installation(
        workspace_id="ws-wh",
        provider="linear",
        secret_ref_id="api_pat",
        webhook_secret_ref_id="lin_sec",
    )

    plane = ForgeControlPlaneService()

    # 1. Forged GitHub signature raises PermissionError
    raw_bad = json.dumps({"repository": {"full_name": "org/allowed"}}).encode("utf-8")
    with pytest.raises(PermissionError, match="invalid github_app webhook signature"):
        plane.handle_webhook("github_app", {"X-Hub-Signature-256": "sha256=deadbeef"}, raw_bad)

    # 2. Valid signature on disallowed repo rejected fail-closed
    raw_disallowed = json.dumps({"repository": {"full_name": "evil/repo"}}).encode("utf-8")
    sig_disallowed = "sha256=" + hmac.new(b"super_wh_secret", raw_disallowed, hashlib.sha256).hexdigest()
    with pytest.raises(PermissionError, match="allowlist"):
        plane.handle_webhook(
            "github_app",
            {"X-Hub-Signature-256": sig_disallowed, "X-GitHub-Event": "issue_comment", "X-GitHub-Delivery": "del-dis-1"},
            raw_disallowed,
            installation_id=gh_inst["installation_id"],
        )

    # 3. Valid @openprogram PR review comment webhook triggers solver & idempotent replay blocks duplicate
    replies: list[str] = []

    def _gh_reply_handler(req: httpx.Request) -> httpx.Response:
        replies.append(json.loads(req.content.decode("utf-8"))["body"])
        return httpx.Response(201, json={"id": 9001})

    mention_payload = json.dumps({
        "repository": {"full_name": "org/allowed"},
        "pull_request": {"number": 12},
        "comment": {"id": 401, "author_association": "MEMBER", "body": "@openprogram please fix edge case"},
    }).encode("utf-8")
    sig_ok = "sha256=" + hmac.new(b"super_wh_secret", mention_payload, hashlib.sha256).hexdigest()
    hdrs = {"X-Hub-Signature-256": sig_ok, "X-GitHub-Event": "pull_request_review_comment", "X-GitHub-Delivery": "del-gh-1"}

    first = plane.handle_webhook(
        "github_app",
        hdrs,
        mention_payload,
        installation_id=gh_inst["installation_id"],
        transport=httpx.MockTransport(_gh_reply_handler),
        repair_runner=lambda _r, _p: {"healed": True, "summary": "Applied edge-case fix", "verification_passed": True},
    )
    assert first["accepted"] is True and first["duplicate"] is False
    assert first["action"] == "replied_mention"
    assert replies == ["Applied edge-case fix"]

    replay = plane.handle_webhook("github_app", hdrs, mention_payload, installation_id=gh_inst["installation_id"])
    assert replay["accepted"] is True and replay["duplicate"] is True

    # 4. GitLab Note Hook + Linear Webhook
    gl_payload = json.dumps({
        "project": {"path_with_namespace": "grp/app"},
        "merge_request": {"iid": 9},
        "user": {"username": "maintainer", "access_level": 40},
        "object_attributes": {"note": "@openprogram check"},
    }).encode("utf-8")
    gl_res = plane.handle_webhook(
        "gitlab",
        {"X-Gitlab-Token": "gitlab_wh_token", "X-Gitlab-Event": "Note Hook", "X-Gitlab-Event-UUID": "gl-u-1"},
        gl_payload,
        installation_id=gl_inst["installation_id"],
        transport=httpx.MockTransport(lambda _r: httpx.Response(201, json={"id": 1})),
        repair_runner=lambda _r, _p: {"healed": True, "summary": "GL checked", "verification_passed": True},
    )
    assert gl_res["action"] == "replied_mention"

    lin_payload = json.dumps({"type": "Issue", "data": {"id": "lin-99", "title": "@openprogram triage"}}).encode("utf-8")
    lin_sig = hmac.new(b"linear_wh_secret", lin_payload, hashlib.sha256).hexdigest()
    lin_res = plane.handle_webhook(
        "linear",
        {"Linear-Signature": lin_sig, "Linear-Delivery": "lin-del-1"},
        lin_payload,
        installation_id=lin_inst["installation_id"],
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"data": {"commentCreate": {"success": True}}})),
        repair_runner=lambda _r, _p: {"healed": True, "summary": "Linear triaged", "verification_passed": True},
    )
    assert lin_res["action"] == "linear_replied"


def test_wave22c_rest_api_security_daemon_poll_sdk_parity_and_postgres_ddl(tmp_path: Path):
    # PostgreSQL DDL checks
    for sql in (_FORGE_SQL_V1_POSTGRES, _PRW_SQL_V1_POSTGRES):
        assert "DOUBLE PRECISION" in sql
        assert " REAL " not in sql

    app = FastAPI()
    _routes_forge.register(app)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)
    hdrs = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {auth.token}",
    }

    ks = get_api_key_store()
    other_tok, _ = ks.issue_key(
        name="other-forge-ws",
        scopes=["executions:read", "executions:write"],
        workspace_id="ws-other",
    )
    other_hdrs = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {other_tok}",
    }

    repo = tmp_path / "api_repo"
    _init_git_repo(repo)
    head_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    with TestClient(wrapped) as client:
        # Auth-before-JSON -> 401
        assert client.post(
            "/api/forge/installations",
            content=b"{bad",
            headers={"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100"},
        ).status_code == 401

        # 256 KiB cap -> 413
        assert client.post(
            "/api/forge/installations",
            content=b'{"x":"' + b"a" * (270 * 1024) + b'"}',
            headers={**hdrs, "Content-Type": "application/json"},
        ).status_code == 413

        # Unauthenticated signed webhook route returns 401 on forged HMAC (not 403/500)
        assert client.post(
            "/api/forge/webhooks/github_app",
            json={"repository": {"full_name": "acme/repo"}},
            headers={"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100", "X-Hub-Signature-256": "sha256=bad"},
        ).status_code == 401

        class _JsonConn:
            async def http(self, method: str, path: str, body: dict[str, Any] | None = None):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=wrapped),
                    base_url="http://127.0.0.1:18100",
                ) as hx:
                    res = await hx.request(method, path, json=body, headers=hdrs)
                    assert 200 <= res.status_code < 300, f"{method} {path} -> {res.status_code}: {res.text}"
                    return res.json()

        async def _verify_async() -> tuple[str, str]:
            sdk = AsyncOpenProgram(url="http://127.0.0.1:18100", token=auth.token)
            sdk._connected = lambda: asyncio.sleep(0, result=_JsonConn())  # type: ignore[method-assign]
            reg = await sdk.register_forge_installation(
                "github_app",
                external_account="555",
                secret_value="ghp_top_secret_val",
                webhook_secret="wh_top_secret",
                repo_allowlist=["acme/*"],
            )
            inst = reg["installation"]
            inst_id = inst["installation_id"]
            # Secret never echoed in API payload
            assert "ghp_top_secret_val" not in json.dumps(reg)
            assert "wh_top_secret" not in json.dumps(reg)

            insts = await sdk.list_forge_installations(provider="github_app")
            assert any(i["installation_id"] == inst_id for i in insts)

            att = await sdk.attach_pr_watchdog(
                inst_id,
                "acme/api",
                101,
                "main",
                base_branch="main",
                head_sha=head_sha,
                repo_path=str(repo),
            )
            b_id = att["binding"]["binding_id"]
            bindings = await sdk.list_forge_pr_bindings(installation_id=inst_id)
            assert any(b["binding_id"] == b_id for b in bindings)
            # Rebase stack runs cleanly (no children -> empty conflicts)
            rb = await sdk.rebase_pr_stack(b_id)
            assert rb["conflicts"] == []
            return inst_id, b_id

        inst_id, _b_id = asyncio.run(_verify_async())

        # Cross-workspace 404 anti-oracle
        assert client.delete(f"/api/forge/installations/{inst_id}", headers=other_hdrs).status_code == 404

        # ControlPlaneDaemons polls active bindings cleanly (mocking github client empty check-runs)
        from openprogram.operations.forge import GitHubAppClient

        orig_list = GitHubAppClient.list_check_runs
        orig_post_chk = GitHubAppClient.create_or_update_check_run
        orig_post_cmt = GitHubAppClient.post_pr_comment
        GitHubAppClient.list_check_runs = lambda self, repo, ref: []  # type: ignore[method-assign]
        GitHubAppClient.create_or_update_check_run = lambda self, *a, **kw: {"id": 1}  # type: ignore[method-assign]
        GitHubAppClient.post_pr_comment = lambda self, *a, **kw: {"id": 1}  # type: ignore[method-assign]
        try:
            daemons = ControlPlaneDaemons(forge_poll_interval_s=0.5)
            report = asyncio.run(daemons.run_once())
            assert report.forge_bindings_polled >= 1
        finally:
            GitHubAppClient.list_check_runs = orig_list  # type: ignore[method-assign]
            GitHubAppClient.create_or_update_check_run = orig_post_chk  # type: ignore[method-assign]
            GitHubAppClient.post_pr_comment = orig_post_cmt  # type: ignore[method-assign]

        # Sync SDK parity + delete cleanup
        sync_sdk = OpenProgram(url="http://127.0.0.1:18100", token=auth.token)
        sync_sdk._client._connected = lambda: asyncio.sleep(0, result=_JsonConn())  # type: ignore[method-assign]
        try:
            assert any(i["installation_id"] == inst_id for i in sync_sdk.list_forge_installations())
            assert sync_sdk.delete_forge_installation(inst_id)["deleted"] is True
        finally:
            sync_sdk.close()
