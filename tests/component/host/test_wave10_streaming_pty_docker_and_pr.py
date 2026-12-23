"""Wave 10C tests: tool_output_delta streaming, PTY resize, Docker egress/snapshots/ports, RemoteSandbox & PR gate."""
from __future__ import annotations

import asyncio
import json
import os
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, Request
import httpx
import pytest

from openprogram.host.backend.docker import DockerBackend
from openprogram.host.backend.remote_sandbox import RemoteSandboxBackend
from openprogram.host.processes import resize as resize_process_helper
from openprogram.host.processes.group_guard import resize_pty_fd
from openprogram.host.processes.store import ProcessStore
from openprogram.interfaces.server.routes.execution import processes as processes_routes
from openprogram.models.providers.types import AgentToolResult, TextContent
from openprogram.runtime.conversation.event_parsing import agent_event_to_envelope
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.runtime.verification.gates import open_verified_worktree_pr
from openprogram.state.worktree.manager import WorktreeManager
from openprogram.state.worktree.store import save_worktree
from openprogram.state.worktree.types import Worktree, WorktreeStatus


def test_tool_output_delta_pty_resize_and_route(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))

    # 1) tool_output_delta streaming translation from AgentEventToolUpdate
    ev = SimpleNamespace(
        type="tool_execution_update",
        tool_name="bash",
        tool_call_id="tc_1",
        partial_result=AgentToolResult(content=[TextContent(text="compiling...\n")]),
    )
    req = SimpleNamespace(session_id="sess_1", user_msg_id="msg_1")
    env = agent_event_to_envelope(ev, req)
    assert env is not None
    assert env["data"]["event"] == {
        "type": "tool_output_delta",
        "tool": "bash",
        "tool_call_id": "tc_1",
        "delta": "compiling...\n",
    }

    # 2) Real PTY TIOCSWINSZ ioctl resize readback; a Windows pseudo console
    # has no such file (tests/component/runtime/test_windows_pseudo_console.py)
    if sys.platform != "win32":
        import fcntl
        import pty
        import termios

        master, slave = pty.openpty()
        try:
            resize_pty_fd(master, 42, 132)
            winsz = fcntl.ioctl(slave, termios.TIOCGWINSZ, b"\0" * 8)
            rows, cols, _, _ = struct.unpack("HHHH", winsz)
            assert (rows, cols) == (42, 132)
        finally:
            os.close(master)
            os.close(slave)

    # 3) ProcessStore resize command + helper + REST endpoints
    proc_store = ProcessStore(tmp_path / "proc.db")
    rec = proc_store.create(
        session_id="sess_1",
        execution_id=None,
        tool_call_id=None,
        command="bash",
        cwd=str(tmp_path),
        backend_id="local",
        tty=True,
    )
    proc_store.update(rec["id"], status="running")

    # Apply queued resize command manually via helper without spawning supervisor
    monkeypatch.setattr(
        "openprogram.host.processes.control",
        lambda st, pid, kind, text=None, *, wait=True: (
            st.command(pid, kind, text),
            st.get(pid),
        )[1],
    )
    res_rec = resize_process_helper(proc_store, rec["id"], 48, 160, wait=True)
    assert res_rec is not None
    cmds = proc_store.commands(rec["id"])
    assert len(cmds) == 1 and cmds[0]["kind"] == "resize"
    assert json.loads(cmds[0]["input"]) == {"rows": 48, "cols": 160}

    app = FastAPI()
    auth = owner_authority("owner/install/0123456789abcdef")

    @app.middleware("http")
    async def _inject(request: Request, call_next):
        request.scope.setdefault("state", {})["authority"] = auth
        return await call_next(request)

    monkeypatch.setattr(processes_routes, "ProcessStore", lambda: proc_store)
    processes_routes.register(app)

    async def _call():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            bad = await client.post(f"/api/process/{rec['id']}/resize", json={"rows": 0, "cols": 80})
            assert bad.status_code == 400
            ok = await client.post(
                f"/api/session/sess_1/processes/{rec['id']}/resize",
                json={"rows": 50, "cols": 140},
            )
            assert ok.status_code == 200
            assert ok.json()["rows"] == 50 and ok.json()["cols"] == 140

    asyncio.run(_call())


def test_docker_sandbox_capabilities_remote_sandbox_and_verified_pr(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))

    # 1) DockerBackend ports, egress policy flags, snapshot, diff, forward_port
    dk = DockerBackend(
        image="ubuntu:24.04",
        container="op-test-c1",
        allowed_domains={"*.github.com": "allow", "evil.github.com": "deny"},
        publish_ports=((8080, 18080), (3000, None)),
        egress_proxy_url="http://host.docker.internal:8888",
    )
    assert dk.check_egress_domain("api.github.com") is True
    assert dk.check_egress_domain("evil.github.com") is False
    assert dk.check_egress_domain("example.com") is False

    p_flags = dk._port_flags()
    assert "--publish" in p_flags and "127.0.0.1:18080:8080" in p_flags and "127.0.0.1::3000" in p_flags
    e_flags = dk._egress_flags()
    assert "HTTP_PROXY=http://host.docker.internal:8888" in e_flags
    assert "HTTPS_PROXY=http://host.docker.internal:8888" in e_flags
    oneshot = DockerBackend(
        image="ubuntu:24.04",
        publish_ports=((9000, 9001),),
        egress_proxy_url="http://127.0.0.1:9999",
    )._argv("echo hi")
    assert "--publish" in oneshot and "127.0.0.1:9001:9000" in oneshot
    assert "HTTP_PROXY=http://127.0.0.1:9999" in oneshot

    snap = dk.snapshot(
        "snap-v1",
        runner=lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="sha256:abc123\n", stderr=""),
    )
    assert snap == {"container": "op-test-c1", "image": "snap-v1", "commit_id": "sha256:abc123"}

    changes = dk.diff(
        runner=lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="A /app/new.py\nC /app/mod.py\nD /app/old.py\n", stderr="")
    )
    assert changes == [
        {"change": "A", "path": "/app/new.py"},
        {"change": "C", "path": "/app/mod.py"},
        {"change": "D", "path": "/app/old.py"},
    ]

    port_info = dk.forward_port(
        8080,
        host_port=18080,
        runner=lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="0.0.0.0:18080\n", stderr=""),
    )
    assert port_info == {
        "container": "op-test-c1",
        "container_port": 8080,
        "host_ip": "0.0.0.0",
        "host_port": 18080,
    }

    # 2) RemoteSandboxBackend SSRF rejection & HTTP lifecycle over MockTransport
    with pytest.raises(ValueError, match="rejected"):
        RemoteSandboxBackend("http://127.0.0.1:9999")

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "healthy"})
        if request.url.path == "/run":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(200, json={"exit_code": 0, "stdout": f"ran:{body['command']}", "stderr": ""})
        if request.url.path == "/snapshot":
            return httpx.Response(200, json={"snapshot_id": "rs-1"})
        if request.url.path == "/diff":
            return httpx.Response(200, json={"changes": [{"change": "A", "path": "/x.txt"}]})
        if request.url.path == "/ports":
            return httpx.Response(200, json={"container_port": 8000, "host_port": 40000})
        return httpx.Response(404)

    rs = RemoteSandboxBackend(
        "http://127.0.0.1:8787",
        sandbox_id="sb-1",
        allow_private=True,
        transport=httpx.MockTransport(_handler),
    )
    assert rs.health_check()["status"] == "healthy"
    assert rs.run("pytest -q", 10.0).stdout == "ran:pytest -q"
    assert rs.snapshot("s1")["snapshot_id"] == "rs-1"
    assert rs.diff() == [{"change": "A", "path": "/x.txt"}]
    assert rs.forward_port(8000)["host_port"] == 40000

    # 3) Verified PR gate blocks on syntax/ruff error and succeeds once valid
    repo = tmp_path / "gitrepo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    wt_dir = tmp_path / "wt1"
    subprocess.run(["git", "worktree", "add", "-b", "feat/test-pr", str(wt_dir)], cwd=repo, check=True, capture_output=True)
    wt = Worktree(
        id="wt_1",
        parent_session="sess_1",
        parent_job=None,
        source_repo=str(repo),
        worktree_path=str(wt_dir),
        branch_name="feat/test-pr",
        base_ref="HEAD",
        status=WorktreeStatus.ACTIVE,
    )
    save_worktree(wt)
    mgr = WorktreeManager()

    # Broken Python blocks PR creation before gh runs
    (wt_dir / "broken.py").write_text("def oops(:\n", encoding="utf-8")
    gh_calls: list[list[str]] = []
    blocked = open_verified_worktree_pr(
        mgr,
        "wt_1",
        title="Feat PR",
        body="Initial body",
        push=False,
        gh_runner=lambda cmd, **kw: gh_calls.append(list(cmd)) or SimpleNamespace(returncode=0, stdout="https://github.com/org/repo/pull/1\n", stderr=""),
    )
    assert blocked["opened"] is False
    assert blocked["blocked_by_gate"] is True
    assert gh_calls == []

    # Fix syntax -> gate passes and gh pr create runs with structured summary
    (wt_dir / "broken.py").write_text("def fixed():\n    return 42\n", encoding="utf-8")
    opened = open_verified_worktree_pr(
        mgr,
        "wt_1",
        title="Feat PR",
        body="Initial body",
        base_branch="main",
        draft=True,
        symbol_summary_fn=lambda _w: "## Symbols\n- fixed",
        push=False,
        gh_runner=lambda cmd, **kw: gh_calls.append(list(cmd)) or SimpleNamespace(returncode=0, stdout="https://github.com/org/repo/pull/99\n", stderr=""),
    )
    assert opened["opened"] is True
    assert opened["blocked_by_gate"] is False
    assert opened["pr_url"] == "https://github.com/org/repo/pull/99"
    assert "## Symbols" in opened["body"]
    assert len(gh_calls) == 1 and "gh" in gh_calls[0] and "--draft" in gh_calls[0]
