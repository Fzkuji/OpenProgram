"""Wave 23C E2E Tests: Autonomous Forge DefaultForgeRepairRunner, Ephemeral Git Push/PR & Durable Webhook Queue."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path
import subprocess
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.execution import forge as _routes_forge
from openprogram.operations.forge import (
    GitHubAppClient,
    commit_workspace_changes,
    derive_https_clone_url,
    ephemeral_git_clone,
    ephemeral_git_push,
)
from openprogram.operations.forge_plane import (
    ForgeControlPlaneService,
    reset_forge_control_plane,
)
from openprogram.operations.pr_watchdog import reset_pr_watchdog_service
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.runtime.execution.forge_solver import (
    DefaultForgeRepairRunner,
    ForgeRepairRequest,
    ForgeSolver,
    _validate_unified_diff_paths,
    register_default_forge_repair_runner,
    reset_default_forge_repair_runner,
)
from openprogram.state.audit_chain import reset_audit_chain_store
from openprogram.state.forge_connections import (
    _SQL_V2_POSTGRES,
    get_forge_connection_store,
    reset_forge_connection_store,
)
from openprogram.state.secrets.vault import get_secret_vault, reset_secret_vault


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
def _clean_wave23c_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    resets = (
        reset_default_forge_repair_runner,
        reset_forge_control_plane,
        reset_forge_connection_store,
        reset_pr_watchdog_service,
        reset_secret_vault,
        reset_audit_chain_store,
        reset_api_key_store,
    )
    for fn in resets:
        fn()
    yield
    for fn in resets:
        fn()


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=path, check=True, capture_output=True)
    (path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init main"], cwd=path, check=True, capture_output=True)


def test_wave23c_default_forge_repair_runner_apply_verify_commit_and_rollback(tmp_path: Path) -> None:
    """DefaultForgeRepairRunner applies unified diff, verifies, auto-commits, rolls back bad patches & blocks leaks."""
    repo = tmp_path / "solver_repo"
    _init_git_repo(repo)
    subprocess.run(["git", "checkout", "-b", "feat/ci-fix"], cwd=repo, check=True, capture_output=True)

    # 1. Path traversal & .git edit guards
    for bad_diff in (
        "--- a/../escape.py\n+++ b/../escape.py\n@@ -1 +1 @@\n-a\n+b\n",
        "--- a/.git/config\n+++ b/.git/config\n@@ -1 +1 @@\n-a\n+b\n",
        "--- /etc/passwd\n+++ /etc/passwd\n@@ -1 +1 @@\n-a\n+b\n",
    ):
        with pytest.raises(ValueError):
            _validate_unified_diff_paths(bad_diff)

    # 2. Happy path via global default runner registry (ForgeSolver called WITHOUT repair_runner=)
    good_diff = (
        "```diff\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1 @@\n"
        "-VALUE = 1\n"
        "+VALUE = 42\n"
        "```"
    )
    runner = DefaultForgeRepairRunner(
        model_caller=lambda _sys, _prompt, _req: {
            "text": good_diff,
            "summary": "Fixed VALUE to 42",
            "commit_message": "fix(app): set VALUE=42",
            "cost_usd": 0.02,
        }
    )
    register_default_forge_repair_runner(runner)

    req = ForgeRepairRequest(
        workspace_id="ws-runner",
        repo_full_name="acme/solver",
        repo_path=str(repo),
        branch="feat/ci-fix",
        base_branch="main",
        failed_checks=({"name": "pytest", "conclusion": "failure", "summary": "assert VALUE == 42"},),
    )
    res = ForgeSolver().solve_ci_failure(req, verifier_fn=lambda _ctx: {"passed": True, "checks": 1})
    assert res.healed is True
    assert res.verification_passed is True
    assert res.metadata.get("commit_sha")
    assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    head_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    assert res.metadata["commit_sha"] == head_sha
    assert subprocess.run(["git", "status", "--porcelain"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip() == ""

    # 3. Failed verification triggers atomic patch + new-file rollback
    bad_verify_diff = (
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1 @@\n"
        "-VALUE = 42\n"
        "+VALUE = 999\n"
        "--- /dev/null\n"
        "+++ b/temp_created.py\n"
        "@@ -0,0 +1 @@\n"
        "+BROKEN = True\n"
    )
    register_default_forge_repair_runner(
        DefaultForgeRepairRunner(
            model_caller=lambda _sys, _prompt, _req: {"patch": bad_verify_diff, "summary": "Bad attempt"}
        )
    )
    res_bad = ForgeSolver().solve_ci_failure(
        req,
        verifier_fn=lambda _ctx: {"passed": False, "failures": [{"name": "pytest"}]},
    )
    assert res_bad.healed is False
    assert res_bad.verification_passed is False
    assert res_bad.metadata.get("reverted") is True
    assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    assert not (repo / "temp_created.py").exists()
    assert subprocess.run(["git", "status", "--porcelain"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip() == ""

    # 4. Secret taint guard blocks diff BEFORE touching disk
    secret_diff = (
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1 @@\n"
        "-VALUE = 42\n"
        "+API_KEY = 'ghp_secretvalue1234567890abcdefghij'\n"
    )
    register_default_forge_repair_runner(
        DefaultForgeRepairRunner(model_caller=lambda _sys, _prompt, _req: {"patch": secret_diff, "summary": "leaky"})
    )
    res_leak = ForgeSolver().solve_ci_failure(req, verifier_fn=lambda _ctx: {"passed": True})
    assert res_leak.healed is False
    assert res_leak.taint_violations >= 1
    assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 42\n"


def test_wave23c_ephemeral_git_clone_push_zero_token_leak_and_protected_branch(tmp_path: Path) -> None:
    """Ephemeral git ops enforce SSRF URL derivation, protected branch guard, taint commit gate & zero .git/config leaks."""
    # 1. URL derivation & SSRF blocking
    assert derive_https_clone_url({"provider": "github_app"}, "acme/demo", check_ssrf=False) == "https://github.com/acme/demo.git"
    assert derive_https_clone_url(
        {"provider": "gitlab", "api_base_url": "https://gitlab.example.com/api/v4"},
        "grp/sub/app",
        check_ssrf=False,
    ) == "https://gitlab.example.com/grp/sub/app.git"
    with pytest.raises(ValueError):
        derive_https_clone_url({"provider": "github_app", "api_base_url": "https://169.254.169.254/api/v3"}, "acme/demo")

    # 2. Bare remote + working repo + vault secret
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    repo = tmp_path / "work"
    _init_git_repo(repo)
    subprocess.run(["git", "checkout", "-b", "feat/auto-heal"], cwd=repo, check=True, capture_output=True)

    vault = get_secret_vault()
    vault.set_secret("workspace", "ws-git", "gl_tok", "glpat-ephemeral-token-secret")
    inst = get_forge_connection_store().create_installation(
        workspace_id="ws-git",
        provider="gitlab",
        secret_ref_id="gl_tok",
        repo_allowlist=["grp/*"],
    )

    # Protected branch push refused
    with pytest.raises(PermissionError):
        ephemeral_git_push(inst, repo, repo_full_name="grp/app", branch="main", local_remote_path=bare, vault=vault)
    with pytest.raises(PermissionError):
        ephemeral_git_push(inst, repo, repo_full_name="grp/app", branch="master", local_remote_path=bare, vault=vault)

    # Secret taint blocks commit and unstages cleanly
    (repo / "app.py").write_text("TOKEN = 'ghp_secretvalue1234567890abcdefghij'\n", encoding="utf-8")
    with pytest.raises(PermissionError):
        commit_workspace_changes(repo, message="leaky", workspace_id="ws-git")
    assert subprocess.run(["git", "diff", "--cached"], cwd=repo, check=True, capture_output=True, text=True).stdout == ""

    # Clean commit & push to bare remote via GIT_ASKPASS
    (repo / "app.py").write_text("VALUE = 7\n", encoding="utf-8")
    commit_res = commit_workspace_changes(repo, message="feat: clean update", workspace_id="ws-git")
    assert commit_res["committed"] is True

    push_res = ephemeral_git_push(
        inst,
        repo,
        repo_full_name="grp/app",
        branch="feat/auto-heal",
        base_branch="main",
        local_remote_path=bare,
        vault=vault,
    )
    assert push_res["ok"] is True
    assert push_res["head_sha"] == commit_res["head_sha"]
    assert "glpat-ephemeral-token-secret" not in (repo / ".git" / "config").read_text(encoding="utf-8")

    # Bare remote has exact branch SHA & ephemeral clone retrieves it cleanly
    remote_sha = subprocess.run(
        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/feat/auto-heal"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert remote_sha == push_res["head_sha"]

    cloned = tmp_path / "cloned_check"
    clone_res = ephemeral_git_clone(
        inst,
        "grp/app",
        cloned,
        branch="feat/auto-heal",
        local_remote_path=bare,
        vault=vault,
    )
    assert clone_res["head_sha"] == push_res["head_sha"]
    assert (cloned / "app.py").read_text(encoding="utf-8") == "VALUE = 7\n"


def test_wave23c_end_to_end_heal_auto_push_and_publish_pr_github_gitlab(tmp_path: Path) -> None:
    """publish_pr + heal_binding(auto_push=True) push healed commits and open/update GitHub PR & GitLab MR."""
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    repo = tmp_path / "gh_pr_repo"
    _init_git_repo(repo)
    subprocess.run(["git", "checkout", "-b", "feat/publish-me"], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("VALUE = 10\n", encoding="utf-8")

    vault = get_secret_vault()
    vault.set_secret("workspace", "ws-e2e", "gh_tok", "ghp_mock_token_1234567890")
    vault.set_secret("workspace", "ws-e2e", "gl_tok", "glpat_mock_token_1234567890")
    fstore = get_forge_connection_store()
    gh_inst = fstore.create_installation(
        workspace_id="ws-e2e",
        provider="github_app",
        secret_ref_id="gh_tok",
        repo_allowlist=["acme/*"],
        policy={"auth_mode": "token"},
    )
    gl_inst = fstore.create_installation(
        workspace_id="ws-e2e",
        provider="gitlab",
        secret_ref_id="gl_tok",
        repo_allowlist=["grp/*"],
    )

    gh_calls: dict[str, Any] = {"pulls": [], "check_runs": [], "comments": [], "repaired": False}

    def _gh_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if req.method == "POST" and path == "/repos/acme/api/pulls":
            body = json.loads(req.content.decode("utf-8"))
            gh_calls["pulls"].append(body)
            return httpx.Response(201, json={"number": 77, "html_url": "https://github.com/acme/api/pull/77"})
        if req.method == "GET" and "/check-runs" in path:
            if gh_calls["repaired"]:
                return httpx.Response(200, json={"check_runs": [{"id": 1, "name": "ci", "status": "completed", "conclusion": "success"}]})
            return httpx.Response(200, json={"check_runs": [{"id": 1, "name": "ci", "status": "completed", "conclusion": "failure"}]})
        if req.method == "POST" and path == "/repos/acme/api/check-runs":
            body = json.loads(req.content.decode("utf-8"))
            gh_calls["check_runs"].append(body)
            return httpx.Response(201, json={"id": 901})
        if req.method == "POST" and "/comments" in path:
            gh_calls["comments"].append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(201, json={"id": 902})
        return httpx.Response(404)

    plane = ForgeControlPlaneService()
    pub = plane.publish_pr(
        workspace_id="ws-e2e",
        installation_id=gh_inst["installation_id"],
        repo_full_name="acme/api",
        repo_path=str(repo),
        branch="feat/publish-me",
        base_branch="main",
        title="Add initial value 10",
        body="Opened autonomously",
        local_remote_path=bare,
        transport=httpx.MockTransport(_gh_handler),
    )
    assert pub["pr"]["number"] == 77
    assert pub["binding"]["pr_number"] == 77
    orig_sha = pub["git_push"]["head_sha"]

    # Register global DefaultForgeRepairRunner & trigger heal_binding(auto_push=True)
    def _model_fix(_sys: str, _prompt: str, _req: ForgeRepairRequest) -> dict[str, Any]:
        gh_calls["repaired"] = True
        return {
            "patch": "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-VALUE = 10\n+VALUE = 11\n",
            "summary": "Healed VALUE to 11",
        }

    register_default_forge_repair_runner(DefaultForgeRepairRunner(model_caller=_model_fix))
    healed = plane.heal_binding(
        pub["binding"]["binding_id"],
        workspace_id="ws-e2e",
        verifier_fn=lambda _ctx: {"passed": True, "checks": 1},
        transport=httpx.MockTransport(_gh_handler),
        auto_push=True,
        local_remote_path=bare,
    )
    assert healed["watchdog_run"]["status"] == "passed"
    pushed_sha = healed["forge_updates"]["git_push"]["head_sha"]
    assert pushed_sha != orig_sha
    assert gh_calls["check_runs"][-1]["head_sha"] == pushed_sha
    assert subprocess.run(
        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/feat/publish-me"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip() == pushed_sha

    # GitLab MR publish_pr
    gl_seen: list[dict[str, Any]] = []

    def _gl_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.raw_path.endswith(b"/projects/grp%2Fsvc/merge_requests"):
            body = json.loads(req.content.decode("utf-8"))
            gl_seen.append(body)
            return httpx.Response(201, json={"iid": 19, "web_url": "https://gitlab.com/grp/svc/-/merge_requests/19"})
        return httpx.Response(404)

    gl_pub = plane.publish_pr(
        workspace_id="ws-e2e",
        installation_id=gl_inst["installation_id"],
        repo_full_name="grp/svc",
        repo_path=str(repo),
        branch="feat/gl-mr",
        base_branch="main",
        title="GL automated MR",
        auto_commit=False,
        local_remote_path=bare,
        transport=httpx.MockTransport(_gl_handler),
    )
    assert gl_pub["pr"]["iid"] == 19
    assert gl_pub["binding"]["pr_number"] == 19
    assert gl_seen[0]["source_branch"] == "feat/gl-mr"


def test_wave23c_durable_async_webhook_queue_ha_lease_retry_dead_letter_and_daemon(tmp_path: Path) -> None:
    """Async webhook queue returns 202, scrubs sensitive headers, drains via ControlPlaneDaemons & handles retries/DLQ."""
    assert "DOUBLE PRECISION" in _SQL_V2_POSTGRES
    assert " REAL " not in _SQL_V2_POSTGRES

    vault = get_secret_vault()
    vault.set_secret("workspace", "ws-q", "gh_tok", "ghp_tok_1234567890abcdef")
    vault.set_secret("workspace", "ws-q", "gh_wh", "wh_secret_q")
    fstore = get_forge_connection_store()
    inst = fstore.create_installation(
        workspace_id="ws-q",
        provider="github_app",
        secret_ref_id="gh_tok",
        webhook_secret_ref_id="gh_wh",
        repo_allowlist=["acme/*"],
        policy={"auth_mode": "token"},
    )

    app = FastAPI()
    _routes_forge.register(app)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)
    hdrs = _owner_headers(auth)

    other_tok, _ = get_api_key_store().issue_key(
        name="other-ws-key",
        scopes=["executions:read", "executions:write"],
        workspace_id="ws-other",
    )
    other_hdrs = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {other_tok}",
    }

    payload_bytes = json.dumps({
        "repository": {"full_name": "acme/web"},
        "issue": {"number": 5},
        "comment": {"body": "@openprogram please triage", "author_association": "MEMBER"},
    }).encode("utf-8")
    sig = "sha256=" + hmac.new(b"wh_secret_q", payload_bytes, hashlib.sha256).hexdigest()

    with TestClient(wrapped, base_url="http://127.0.0.1:18100") as client:
        resp = client.post(
            f"/api/forge/webhooks/github_app?installation_id={inst['installation_id']}&async=true",
            content=payload_bytes,
            headers={
                "Host": "127.0.0.1:18100",
                "Origin": "http://127.0.0.1:18100",
                "X-GitHub-Event": "issue_comment",
                "X-GitHub-Delivery": "deliv-q-1",
                "X-Hub-Signature-256": sig,
                "X-Gitlab-Token": "must_be_scrubbed",
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 202, resp.text
        qbody = resp.json()
        assert qbody["queued"] is True
        job_id = qbody["job_id"]

        # Duplicate replay returns 200 duplicate=True without queuing a 2nd job
        dup = client.post(
            f"/api/forge/webhooks/github_app?installation_id={inst['installation_id']}&async=true",
            content=payload_bytes,
            headers={
                "Host": "127.0.0.1:18100",
                "Origin": "http://127.0.0.1:18100",
                "X-GitHub-Event": "issue_comment",
                "X-GitHub-Delivery": "deliv-q-1",
                "X-Hub-Signature-256": sig,
                "Content-Type": "application/json",
            },
        )
        assert dup.status_code == 200
        assert dup.json()["duplicate"] is True
        assert len(fstore.list_webhook_jobs(workspace_id="ws-q")) == 1

        # Sensitive headers stripped before persistence
        persisted = fstore.get_webhook_job(job_id, workspace_id="ws-q")
        assert persisted is not None
        assert "x-gitlab-token" not in persisted["headers"]
        assert "x-hub-signature-256" not in persisted["headers"]

        # ControlPlaneDaemons drains queued webhook job using registered default repair runner
        register_default_forge_repair_runner(
            DefaultForgeRepairRunner(model_caller=lambda _s, _p, _r: "Async daemon reply: fix applied")
        )
        posted: list[str] = []
        orig_post = GitHubAppClient.post_pr_comment
        GitHubAppClient.post_pr_comment = lambda self, _repo, _pr, body: posted.append(body) or {"id": 55}  # type: ignore[method-assign]
        try:
            daemons = ControlPlaneDaemons(forge_poll_interval_s=9999.0)
            tick = asyncio.run(daemons.run_once())
            assert tick.forge_webhooks_processed == 1
        finally:
            GitHubAppClient.post_pr_comment = orig_post  # type: ignore[method-assign]

        assert posted == ["Async daemon reply: fix applied"]
        job_resp = client.get(f"/api/forge/webhooks/jobs/{job_id}", headers=hdrs)
        assert job_resp.status_code == 200
        assert job_resp.json()["job"]["status"] == "completed"
        assert job_resp.json()["job"]["result"]["action"] == "replied_mention"

        # Cross-workspace 404 anti-oracle
        assert client.get(f"/api/forge/webhooks/jobs/{job_id}", headers=other_hdrs).status_code == 404
        assert client.get("/api/forge/webhooks/jobs?status=bogus", headers=hdrs).status_code == 400

    # Stale lease takeover + retry backoff + dead_letter transition
    retry_job = fstore.enqueue_webhook_job(
        delivery_key="github_app:ws-q:retry-1",
        workspace_id="ws-q",
        installation_id=inst["installation_id"],
        provider="github_app",
        event_type="issue_comment",
        payload={},
        max_attempts=2,
        now=100.0,
    )
    rjid = retry_job["job_id"]
    c1 = fstore.claim_next_webhook_job("worker-1", lease_s=10.0, now=100.0)
    assert c1 is not None and c1["job_id"] == rjid and c1["attempts"] == 1
    assert fstore.claim_next_webhook_job("worker-2", lease_s=10.0, now=105.0) is None
    # Expired lease at t=115 allows worker-2 takeover (attempts reaches max_attempts=2 -> dead_letter on fail)
    c2 = fstore.claim_next_webhook_job("worker-2", lease_s=10.0, now=115.0)
    assert c2 is not None and c2["attempts"] == 2 and c2["worker_id"] == "worker-2"
    dlq = fstore.fail_webhook_job(rjid, error="boom Bearer tok1234567890abcdef", now=116.0)
    assert dlq is not None and dlq["status"] == "dead_letter"
    assert "tok1234567890abcdef" not in str(dlq["last_error"])


def test_wave23c_rest_publish_pr_and_security_boundaries(tmp_path: Path) -> None:
    """POST /api/forge/pr/publish enforces auth-before-JSON, workspace isolation & repo allowlists."""
    vault = get_secret_vault()
    vault.set_secret("workspace", "ws-sec", "gh_tok", "ghp_tok_sec_1234567890")
    inst = get_forge_connection_store().create_installation(
        workspace_id="ws-sec",
        provider="github_app",
        secret_ref_id="gh_tok",
        repo_allowlist=["acme/*"],
    )

    repo = tmp_path / "sec_repo"
    _init_git_repo(repo)
    subprocess.run(["git", "checkout", "-b", "feat/ok"], cwd=repo, check=True, capture_output=True)

    app = FastAPI()
    _routes_forge.register(app)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)
    hdrs = _owner_headers(auth)

    other_tok, _ = get_api_key_store().issue_key(
        name="sec-ws-key",
        scopes=["executions:write"],
        workspace_id="ws-other",
    )
    other_hdrs = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {other_tok}",
    }

    with TestClient(wrapped, base_url="http://127.0.0.1:18100") as client:
        # Unauthenticated malformed JSON -> 401
        assert client.post(
            "/api/forge/pr/publish",
            content=b"{bad",
            headers={"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100"},
        ).status_code == 401

        # Cross-workspace override -> 403
        assert client.post(
            "/api/forge/pr/publish",
            json={
                "workspace_id": "ws-sec",
                "installation_id": inst["installation_id"],
                "repo_full_name": "acme/app",
                "repo_path": str(repo),
                "branch": "feat/ok",
                "title": "Blocked cross-ws",
            },
            headers=other_hdrs,
        ).status_code == 403

        # Disallowed repo -> 403
        assert client.post(
            "/api/forge/pr/publish",
            json={
                "workspace_id": "ws-sec",
                "installation_id": inst["installation_id"],
                "repo_full_name": "evil/repo",
                "repo_path": str(repo),
                "branch": "feat/ok",
                "title": "Blocked repo",
            },
            headers=hdrs,
        ).status_code == 403
