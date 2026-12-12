"""Comprehensive tests for Wave 13C: EgressPolicyEvaluator, E2B & Firecracker drivers,
durable SandboxManager (CoW snapshot/fork, WebSocket PTY, TTL reaper), and PRWatchdogService.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.host.backend.cloud_sandboxes import E2BSandboxDriver, FirecrackerMicroVMDriver
from openprogram.host.backend.sandbox_snapshots import (
    get_sandbox_snapshot_registry,
    reset_sandbox_snapshot_registry,
)
from openprogram.host.sandbox.network_policy import EgressPolicyEvaluator
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.execution import sandboxes as _routes_sandboxes
from openprogram.operations.pr_watchdog import (
    CICheckResult,
    PRWatchdogService,
    reset_pr_watchdog_service,
)
from openprogram.operations.sandbox_manager import (
    SandboxManager,
    reset_sandbox_manager,
)
from openprogram.state.safeguards.dlp import DLPPolicy, get_dlp_engine, reset_dlp_engine


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


# ---------------------------------------------------------------------------
# 1. Declarative Egress Policy Evaluator
# ---------------------------------------------------------------------------


def test_egress_policy_evaluator_rules_metadata_and_audit():
    now_box = [5000.0]
    ev = EgressPolicyEvaluator(
        allowed_domains={"*.github.com": "allow", "evil.github.com": "deny", "pypi.org": "allow"},
        allowed_ports=(80, 443),
        block_private_ips=True,
        default_deny=True,
        clock=lambda: now_box[0],
    )

    assert ev.evaluate("api.github.com", port=443, resolved_ips=["140.82.121.6"]).allowed is True
    assert ev.evaluate("evil.github.com", port=443).allowed is False
    assert ev.evaluate("evil.github.com", port=443).reason == "explicit_deny"
    assert ev.evaluate("pypi.org", port=22).reason == "port_not_allowed"
    assert ev.evaluate("random-exfil.org", port=443).reason == "domain_not_allowed"

    # Cloud metadata hosts & link-local IPs blocked unconditionally
    assert ev.evaluate("169.254.169.254", port=80).reason == "metadata_host_blocked"
    assert ev.evaluate("metadata.google.internal", port=80).reason == "metadata_host_blocked"
    assert ev.evaluate("api.github.com", port=443, resolved_ips=["169.254.169.254"]).reason == "metadata_resolved_ip_blocked"
    # Private/CGNAT/loopback IPs blocked
    assert ev.evaluate("10.0.0.5", port=443).reason == "private_ip_blocked"
    assert ev.evaluate("api.github.com", port=443, resolved_ips=["100.64.1.2"]).reason == "private_resolved_ip_blocked"

    stats = ev.stats()
    assert stats["total"] == 10
    assert stats["allowed"] == 1
    assert stats["denied"] == 9
    assert len(ev.audit_log(limit=5)) == 5


# ---------------------------------------------------------------------------
# 2. E2B & Firecracker Cloud Sandbox Drivers
# ---------------------------------------------------------------------------


def test_e2b_and_firecracker_drivers_snapshot_fork_and_ssrf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_sandbox_snapshot_registry()
    try:
        # SSRF metadata URL rejected immediately
        with pytest.raises(ValueError, match="blocked"):
            E2BSandboxDriver("http://169.254.169.254")
        with pytest.raises(ValueError, match="blocked"):
            FirecrackerMicroVMDriver("http://metadata.google.internal")

        # E2B driver full lifecycle via MockTransport
        e2b_calls: list[tuple[str, str]] = []

        def _e2b_handler(request: httpx.Request) -> httpx.Response:
            e2b_calls.append((request.method, request.url.path))
            if request.method == "POST" and request.url.path == "/sandboxes":
                return httpx.Response(200, json={"sandboxID": "e2b-root-1"})
            if request.method == "POST" and request.url.path == "/sandboxes/e2b-root-1/commands":
                return httpx.Response(200, json={"exitCode": 0, "stdout": "from-e2b", "stderr": ""})
            if request.method == "POST" and request.url.path == "/sandboxes/e2b-root-1/pause":
                return httpx.Response(200, json={"snapshot_id": "e2b-snap-1"})
            if request.method == "POST" and request.url.path == "/sandboxes/e2b-root-1/resume":
                return httpx.Response(200, json={"sandboxID": "e2b-child-2"})
            if request.method == "DELETE" and "/sandboxes/" in request.url.path:
                return httpx.Response(200, json={"deleted": True})
            raise AssertionError(f"unexpected E2B call: {request.method} {request.url.path}")

        e2b = E2BSandboxDriver(
            "https://1.1.1.1",
            api_key="e2b_secret",
            allowed_domains={"pypi.org": "allow"},
            transport=httpx.MockTransport(_e2b_handler),
        )
        run_res = e2b.run("echo hi")
        assert run_res.exit_code == 0 and run_res.stdout == "from-e2b"
        child_e2b = e2b.fork()
        assert child_e2b.sandbox_id == "e2b-child-2"
        assert child_e2b.forked_from_snapshot == "e2b-snap-1"
        e2b.close()
        assert e2b.sandbox_id is None

        # Firecracker MicroVM driver full lifecycle via MockTransport
        def _fc_handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/vm/boot":
                return httpx.Response(200, json={"vm_id": "fc-vm-1"})
            if request.method == "POST" and request.url.path == "/vm/fc-vm-1/exec":
                return httpx.Response(200, json={"exit_code": 0, "stdout": "from-fc", "stderr": ""})
            if request.method == "POST" and request.url.path == "/vm/fc-vm-1/snapshot/create":
                return httpx.Response(200, json={"snapshot_id": "fc-snap-1"})
            if request.method == "POST" and request.url.path == "/vm/snapshot/load":
                return httpx.Response(200, json={"vm_id": "fc-vm-child-2"})
            if request.method == "POST" and request.url.path.endswith("/stop"):
                return httpx.Response(200, json={"stopped": True})
            raise AssertionError(f"unexpected Firecracker call: {request.method} {request.url.path}")

        fc = FirecrackerMicroVMDriver(
            "https://9.9.9.9",
            vcpu_count=4,
            mem_size_mib=1024,
            transport=httpx.MockTransport(_fc_handler),
        )
        fc_res = fc.run("uname -a")
        assert fc_res.exit_code == 0 and fc_res.stdout == "from-fc"
        fc_child = fc.fork()
        assert fc_child.vm_id == "fc-vm-child-2"
        assert fc_child.forked_from_snapshot == "fc-snap-1"
        fc.close()
        assert get_sandbox_snapshot_registry().get("fc-snap-1") is not None
    finally:
        reset_sandbox_snapshot_registry()


# ---------------------------------------------------------------------------
# 3. Durable SandboxManager, CoW Snapshot/Fork, DLP, REST & WebSocket PTY
# ---------------------------------------------------------------------------


def test_sandbox_manager_rest_ws_pty_and_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_sandbox_snapshot_registry()
    reset_sandbox_manager()
    reset_api_key_store()
    reset_dlp_engine()

    now_box = [10_000.0]
    try:
        # Direct unit lifecycle + CoW fork + DLP + reaper
        mgr = SandboxManager(root_dir=tmp_path / "sbx-root", clock=lambda: now_box[0])
        try:
            sbx = mgr.create_sandbox(
                driver="local_cow",
                workspace_id="ws-a",
                allowed_domains={"api.github.com": "allow"},
                ttl_s=60.0,
            )
            sid = sbx["sandbox_id"]

            # Inline DLP masks PII/secrets in sandbox stdout
            get_dlp_engine().set_policy(DLPPolicy(enabled=True, mode="redact"), workspace_id="ws-a")
            dlp_exec = mgr.exec_command(
                sid,
                "echo 'secret ssn=123-45-6789' && printf 'ok' > data.txt",
                workspace_id="ws-a",
            )
            assert dlp_exec["exit_code"] == 0
            assert "123-45-6789" not in dlp_exec["stdout"]
            assert dlp_exec["dlp_redacted"] is True

            # cwd escape rejected
            with pytest.raises(ValueError, match="escapes"):
                mgr.exec_command(sid, "pwd", cwd="../../..", workspace_id="ws-a")

            snap = mgr.snapshot_sandbox(sid, label="v1", workspace_id="ws-a")
            child = mgr.fork_sandbox(sid, snapshot_id=snap["snapshot_id"], workspace_id="ws-a")
            assert child["parent_sandbox_id"] == sid
            # Child has forked file, and child mutations stay isolated from parent
            child_read = mgr.exec_command(
                child["sandbox_id"],
                "printf '%s' '-child' >> data.txt && cat data.txt",
                workspace_id="ws-a",
            )
            assert child_read["stdout"] == "ok-child"
            parent_read = mgr.exec_command(sid, "cat data.txt", workspace_id="ws-a")
            assert parent_read["stdout"] == "ok"

            # Egress check & TTL reaper
            assert mgr.check_egress(sid, "api.github.com", workspace_id="ws-a")["decision"]["allowed"] is True
            assert mgr.check_egress(sid, "169.254.169.254", workspace_id="ws-a")["decision"]["allowed"] is False
            now_box[0] += 120.0
            reaped = mgr.reap_expired()
            assert sid in reaped and child["sandbox_id"] in reaped
        finally:
            mgr.close()

        # HTTP + WebSocket PTY integration via FastAPI TestClient
        state = _auth_state()
        raw_app = FastAPI()
        _routes_sandboxes.register(raw_app)
        app = OwnerAuthMiddleware(raw_app, auth_state=state)
        keys = get_api_key_store()
        key_a_mgr, _ = keys.issue_key("sbx-a-mgr", scopes=("sandboxes:manage", "ws:connect"), workspace_id="ws-a")
        key_b_mgr, _ = keys.issue_key("sbx-b-mgr", scopes=("sandboxes:manage", "ws:connect"), workspace_id="ws-b")
        key_a_viewer, _ = keys.issue_key("sbx-a-view", scopes=("sandboxes:read",), workspace_id="ws-a")

        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            create_res = client.post(
                "/api/sandboxes",
                headers={"Authorization": f"Bearer {key_a_mgr}"},
                json={"driver": "local_cow", "allowed_domains": {"pypi.org": "allow"}},
            )
            assert create_res.status_code == 200, create_res.text
            sbx_id = create_res.json()["sandbox"]["sandbox_id"]

            # Viewer cannot exec/fork/delete (403)
            assert (
                client.post(
                    f"/api/sandboxes/{sbx_id}/exec",
                    headers={"Authorization": f"Bearer {key_a_viewer}"},
                    json={"command": "echo nope"},
                ).status_code
                == 403
            )
            # Tenant B cannot access Tenant A's sandbox (404)
            assert (
                client.get(
                    f"/api/sandboxes/{sbx_id}",
                    headers={"Authorization": f"Bearer {key_b_mgr}"},
                ).status_code
                == 404
            )
            assert (
                client.post(
                    f"/api/sandboxes/{sbx_id}/egress-check",
                    headers={"Authorization": f"Bearer {key_a_mgr}"},
                    json={"host": "pypi.org", "port": 443},
                ).json()["decision"]["allowed"]
                is True
            )

            # Live WebSocket PTY streaming
            with client.websocket_connect(
                f"/api/sandboxes/{sbx_id}/pty",
                headers={
                    "Authorization": f"Bearer {key_a_mgr}",
                    "host": "127.0.0.1:18100",
                },
            ) as ws_conn:
                ws_conn.send_json({"type": "resize", "cols": 100, "rows": 30})
                ws_conn.send_json({"type": "input", "data": "echo pty-wave13c\nexit 0\n"})
                collected = ""
                exit_code = None
                for _ in range(40):
                    msg = ws_conn.receive_json()
                    if msg.get("type") == "output":
                        collected += msg.get("data", "")
                    elif msg.get("type") == "exit":
                        exit_code = msg.get("code")
                        break
                assert "pty-wave13c" in collected
                assert exit_code == 0

            # Clean delete
            del_res = client.delete(
                f"/api/sandboxes/{sbx_id}",
                headers={"Authorization": f"Bearer {key_a_mgr}"},
            )
            assert del_res.status_code == 200 and del_res.json()["deleted"] is True
    finally:
        reset_dlp_engine()
        reset_sandbox_manager()
        reset_sandbox_snapshot_registry()
        reset_api_key_store()


# ---------------------------------------------------------------------------
# 4. Autonomous PR / CI Watchdog & Bounded Self-Healing Loop
# ---------------------------------------------------------------------------


def test_pr_watchdog_self_healing_escalation_and_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_pr_watchdog_service()
    reset_api_key_store()

    now_box = [20_000.0]
    try:
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        (repo_dir / "mod.py").write_text("x = 1\n", encoding="utf-8")

        svc = PRWatchdogService(db_path=tmp_path / "prw.sqlite", clock=lambda: now_box[0])
        try:
            # 1) Failing check fixed cleanly within 1 self-healing iteration
            run1 = svc.create_run(
                repo_path=str(repo_dir),
                branch="feat/demo",
                base_branch="main",
                pr_number=42,
                workspace_id="ws-a",
                max_repair_attempts=3,
                max_cost_usd=2.0,
            )
            fixed_flag = {"fixed": False}

            def _ci_fetch(_run):
                if fixed_flag["fixed"]:
                    return [CICheckResult(name="pytest", status="completed", conclusion="success")]
                return [
                    CICheckResult(
                        name="pytest",
                        status="completed",
                        conclusion="failure",
                        summary="1 failed",
                        log_excerpt="AssertionError",
                    )
                ]

            def _repair(_run, report):
                assert len(report.failed_checks) == 1
                fixed_flag["fixed"] = True
                return {"cost_usd": 0.25, "summary": "Fixed failing assertion"}

            healed = svc.evaluate_and_heal(
                run1["run_id"],
                ci_fetcher=_ci_fetch,
                verifier_fn=lambda _r: {"passed": True, "checks": 1, "failures": []},
                repair_callback=_repair,
                workspace_id="ws-a",
            )
            assert healed["status"] == "passed"
            assert healed["ready_to_merge"] is True
            assert healed["repair_attempts"] == 1
            assert healed["cost_usd"] == pytest.approx(0.25)

            # 2) Persistent failure hits max_repair_attempts -> escalates cleanly
            run2 = svc.create_run(
                repo_path=str(repo_dir),
                branch="feat/broken",
                workspace_id="ws-a",
                max_repair_attempts=2,
                max_cost_usd=5.0,
            )
            escalated = svc.evaluate_and_heal(
                run2["run_id"],
                verifier_fn=lambda _r: {
                    "passed": False,
                    "checks": 1,
                    "failures": [{"checker": "ruff", "issues": ["unused import"]}],
                },
                repair_callback=lambda _r, _rep: {"cost_usd": 0.1, "summary": "Retried"},
                workspace_id="ws-a",
            )
            assert escalated["status"] == "escalated"
            assert escalated["ready_to_merge"] is False
            assert escalated["repair_attempts"] == 2
            assert escalated["last_report"]["pr_issues"][0]["checker"] == "ruff"
        finally:
            svc.close()

        # HTTP routes + workspace isolation
        state = _auth_state()
        raw_app = FastAPI()
        _routes_sandboxes.register(raw_app)
        app = OwnerAuthMiddleware(raw_app, auth_state=state)
        keys = get_api_key_store()
        key_a, _ = keys.issue_key("prw-a", scopes=("executions:write", "executions:read"), workspace_id="ws-a")
        key_b, _ = keys.issue_key("prw-b", scopes=("executions:write", "executions:read"), workspace_id="ws-b")

        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            c_res = client.post(
                "/api/pr-watchdog/runs",
                headers={"Authorization": f"Bearer {key_a}"},
                json={"repo_path": str(repo_dir), "branch": "feat/http", "base_branch": "main"},
            )
            assert c_res.status_code == 200
            rid = c_res.json()["run"]["run_id"]
            assert client.get(f"/api/pr-watchdog/runs/{rid}", headers={"Authorization": f"Bearer {key_b}"}).status_code == 404
            ev_res = client.post(
                f"/api/pr-watchdog/runs/{rid}/evaluate",
                headers={"Authorization": f"Bearer {key_a}"},
            )
            assert ev_res.status_code == 200
            assert ev_res.json()["run"]["status"] == "passed"
    finally:
        reset_pr_watchdog_service()
        reset_api_key_store()
