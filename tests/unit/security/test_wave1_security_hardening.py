"""Wave 1 Commit 1A security and sandbox hardening regression tests."""
from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest


# ---------------------------------------------------------------------------
# 1. file_safety.dangerous_path case-insensitivity, symlinks, profile dirs
# ---------------------------------------------------------------------------

def test_dangerous_path_catches_case_variants_symlinks_and_profile_dirs(tmp_path):
    from openprogram.runtime.permissions.file_safety import check_path_safety, dangerous_path

    (tmp_path / ".bashrc").write_text("export X=1", encoding="utf-8")
    link = tmp_path / "notes.txt"
    link.symlink_to(tmp_path / ".bashrc")

    assert dangerous_path(str(tmp_path / ".BASHRC"), [str(tmp_path)]) is not None
    assert dangerous_path(str(tmp_path / ".GitConfig"), [str(tmp_path)]) is not None
    assert dangerous_path(str(tmp_path / ".GIT" / "hooks" / "pre-commit"), [str(tmp_path)]) is not None
    assert dangerous_path(str(link), [str(tmp_path)]) is not None
    assert dangerous_path(str(tmp_path / ".openprogram-dev" / "auth" / "token"), [str(tmp_path)]) is not None

    assert not check_path_safety(str(tmp_path / ".BASHRC"), [str(tmp_path)])["safe"]
    assert not check_path_safety(str(link), [str(tmp_path)])["safe"]
    assert not check_path_safety(str(tmp_path / ".openprogram-dev" / "x"), [str(tmp_path)])["safe"]

    # In-workspace .env, .mcp.json, .ripgreprc and editor/project config folders stay writable.
    for safe_rel in (".env", ".mcp.json", ".ripgreprc", ".vscode/settings.json", ".idea/misc.xml",
                     ".openprogram/settings.json", ".claude/settings.json"):
        assert check_path_safety(str(tmp_path / safe_rel), [str(tmp_path)])["safe"], safe_rel


# ---------------------------------------------------------------------------
# 2. execute_code cwd sandbox validation & remote python default
# ---------------------------------------------------------------------------

def test_execute_code_validates_cwd_under_sandbox_and_defaults_remote_python(tmp_path, monkeypatch):
    from openprogram.host import sandbox
    from openprogram.host.backend.local import LocalBackend
    from openprogram.host.backend.base import RunResult
    from openprogram.programs.tools.code import execute_code
    from openprogram.state.worktree import context as wt_ctx

    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()

    policy = sandbox.SandboxPolicy()
    monkeypatch.setattr(sandbox, "resolve_policy", lambda **_kw: policy)
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: None)
    monkeypatch.setattr(wt_ctx, "current_worktree_path", lambda: str(workspace))

    called = {"run": False}

    def fake_run(self, command, timeout, cwd=None):
        called["run"] = True
        return RunResult(0, "ok\n", "")

    monkeypatch.setattr(LocalBackend, "run", fake_run)

    # Disallowed cwd outside workspace must be rejected BEFORE staging temp script or running.
    from openprogram.runtime.permissions.refusal import Refused

    with pytest.raises(Refused):
        execute_code.execute(code="print(1)", cwd=str(outside))
    assert not called["run"]
    assert list(outside.glob(".openprogram-execute-*")) == []

    # Non-local backend must default interpreter to python3 instead of host sys.executable.
    seen_remote: dict[str, object] = {}

    class _FakeRemoteProc:
        returncode = 0

        def communicate(self, input=None, timeout=None):
            return ("ok\n", "")

    class _FakeRemoteBackend:
        backend_id = "docker"

        def host_folder(self, folder):
            return None

        def spawn(self, cmd):
            seen_remote["cmd"] = cmd
            return _FakeRemoteProc()

    monkeypatch.setattr(sandbox, "resolve_policy", lambda **_kw: None)
    monkeypatch.setattr("openprogram.host.machines.get_active_backend", lambda: _FakeRemoteBackend())
    res = execute_code.execute(code="print(1)")
    assert "exit=0" in str(res)
    assert str(seen_remote["cmd"]).startswith("python3 -")


# ---------------------------------------------------------------------------
# 3. skills/discovery.py path traversal, zip slip, zip bomb & query encoding
# ---------------------------------------------------------------------------

def test_skills_discovery_blocks_path_traversal_and_zip_slip(tmp_path, monkeypatch):
    from openprogram.extensions.skills import discovery

    cache_dir = tmp_path / "remote-cache"
    monkeypatch.setattr(discovery, "remote_cache_dir", lambda: cache_dir)

    # Zip Slip via companion dir traversal
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("repo-main/demo/SKILL.md", "---\nname: demo\ndescription: x\n---\nbody\n")
        zf.writestr("repo-main/demo/references/../../../../evil.txt", "pwned")
    buf.seek(0)
    with zipfile.ZipFile(buf) as zf:
        with pytest.raises(ValueError):
            discovery._write_skill_from_zip(
                zf, "repo-main", "demo", "demo",
                ["SKILL.md", "references/../../../../evil.txt"],
            )
    assert not (tmp_path / "evil.txt").exists()

    # Traversal in skill name / namespace
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        with pytest.raises(ValueError):
            discovery._write_skill_from_zip(zf, "repo-main", "demo", "../../escape", ["SKILL.md"])

    # Indexed pull path traversal
    class _FakeClient:
        async def get(self, url, **_kw):
            return SimpleNamespace(status_code=200, content=b"evil", text="evil", headers={"content-type": "text/plain"})

    monkeypatch.setattr(discovery.safe_http, "raise_for_status_sanitized", lambda _r: None)
    bad_skill = discovery.IndexSkill(name="ok", files=["/etc/evil", "../../outside"])
    res = asyncio.run(discovery._pull_one_indexed(_FakeClient(), "https://example.com/", bad_skill, asyncio.Semaphore(1)))
    assert res is None
    assert not (tmp_path / "outside").exists()


def test_skills_discovery_blocks_oversized_zip_member(tmp_path, monkeypatch):
    from openprogram.extensions.skills import discovery

    cache_dir = tmp_path / "remote-cache"
    monkeypatch.setattr(discovery, "remote_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(discovery, "_MAX_ZIP_MEMBER_BYTES", 64)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("repo-main/demo/SKILL.md", "A" * 512)
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        with pytest.raises(ValueError):
            discovery._write_skill_from_zip(zf, "repo-main", "demo", "demo", ["SKILL.md"])

    class _FakeZipClient:
        async def get(self, url, **_kw):
            return SimpleNamespace(
                status_code=200,
                content=buf.getvalue(),
                headers={"content-type": "application/zip"},
            )

    monkeypatch.setattr(discovery.safe_http, "raise_for_status_sanitized", lambda _r: None)
    entries = asyncio.run(discovery._browse_github(_FakeZipClient(), discovery.GhRepo(owner="o", repo="r")))
    assert len(entries) == 1
    assert entries[0].description == ""
    assert entries[0].content_hash == ""


# ---------------------------------------------------------------------------
# 4. plugins/installer.py npm --ignore-scripts, git -- & hooks quoting
# ---------------------------------------------------------------------------

def test_plugin_installer_hardens_npm_and_git_invocations(tmp_path, monkeypatch):
    from openprogram.extensions.plugins import installer, paths

    monkeypatch.setattr(paths, "npm_root", lambda: tmp_path / "npm")
    monkeypatch.setattr(paths, "npm_modules_dir", lambda: tmp_path / "npm" / "node_modules")
    monkeypatch.setattr(paths, "plugins_dir", lambda: tmp_path / "plugins")
    (tmp_path / "npm").mkdir()
    (tmp_path / "plugins").mkdir()
    monkeypatch.setattr(installer.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    calls: list[list[str]] = []

    def fake_run(cmd, cwd=None):
        calls.append(list(cmd))
        return True, "ok"

    monkeypatch.setattr(installer, "_run", fake_run)
    monkeypatch.setattr(installer, "_refused", lambda _p: "")

    installer._install_npm("demo-plugin")
    assert "--ignore-scripts" in calls[-1]

    # Leading '-' option injection must be refused before invoking npm/git
    res_npm = installer._install_npm("--foreground-scripts")
    assert res_npm["success"] is False

    installer._install_git("https://example.com/repo.git", "v1.0.0")
    clone_cmd = calls[-2]
    assert "--no-recurse-submodules" in clone_cmd
    assert "core.hooksPath=/dev/null" in clone_cmd
    assert "--" in clone_cmd

    res_git = installer._install_git("--upload-pack=evil", None)
    assert res_git["success"] is False
    res_ref = installer._install_git("https://example.com/ok.git", "--orphan=evil")
    assert res_ref["success"] is False


def test_plugin_hooks_quotes_plugin_root_with_spaces():
    from openprogram.extensions.plugins.hooks import command_hooks

    value = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/check.sh"}]},
                {"hooks": [{"type": "command", "command": '"${CLAUDE_PLUGIN_ROOT}/quoted.sh"'}]},
            ]
        }
    }
    hooks = command_hooks(value, "/plugins/my demo")
    assert hooks[0].command == "'/plugins/my demo'/check.sh"
    assert hooks[1].command == '"/plugins/my demo/quoted.sh"'


# ---------------------------------------------------------------------------
# 5. mcp/client.py force_sandbox TypeError, secret env strip, and reconnect
# ---------------------------------------------------------------------------

def test_mcp_client_force_sandbox_and_strips_ambient_secrets(tmp_path, monkeypatch):
    from openprogram.extensions.mcp.client import MCPClient
    from openprogram.extensions.mcp.config import MCPServerConfig
    from openprogram.host import sandbox

    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-must-not-leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")

    # A local MCP server launched outside the sandbox must preserve runtime/OS env while
    # dropping ambient secrets. (Stdio servers are sandboxed by default where a sandbox
    # exists, so the unsandboxed launch is asked for explicitly.)
    cfg = MCPServerConfig(name="local", command=["python", "-m", "srv"], env={"EXPLICIT_VAR": "ok"}, sandbox="off")
    params = MCPClient(cfg)._local_parameters()
    assert params.env["EXPLICIT_VAR"] == "ok"
    assert params.env["HTTP_PROXY"] == "http://127.0.0.1:8888"
    assert params.env.get("SYSTEMROOT") == (r"C:\Windows" if sys.platform == "win32" else None)
    assert "OPENAI_API_KEY" not in params.env
    assert "ANTHROPIC_API_KEY" not in params.env

    # The default launch, sandboxed or not, drops the ambient secrets as well.
    default_cfg = MCPServerConfig(name="local", command=["python", "-m", "srv"], env={"EXPLICIT_VAR": "ok"})
    default_params = MCPClient(default_cfg)._local_parameters()
    assert default_params.env["EXPLICIT_VAR"] == "ok"
    assert "OPENAI_API_KEY" not in default_params.env
    assert "ANTHROPIC_API_KEY" not in default_params.env

    # force_sandbox=True must call resolve_policy(session_enabled=True) cleanly (no TypeError)
    seen_kwargs: list[dict] = []
    real_policy = sandbox.SandboxPolicy(pass_env=("MCP_MODE",))

    def spy_resolve_policy(*, session_enabled=None):
        seen_kwargs.append({"session_enabled": session_enabled})
        return real_policy

    monkeypatch.setattr(sandbox, "resolve_policy", spy_resolve_policy)
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: None)
    monkeypatch.setattr(
        "openprogram.host.backend.local._invocation",
        lambda cmd, cwd=None, *, policy=None: (["sandbox-wrap", cmd], False, {"PATH": "/bin"}, True),
    )
    forced_cfg = MCPServerConfig(name="probe", command=["python", "-m", "srv"], env={"MCP_MODE": "1"})
    forced_params = MCPClient(forced_cfg, force_sandbox=True, sandbox_cwd=str(tmp_path))._local_parameters()
    assert seen_kwargs == [{"session_enabled": True}]
    assert forced_params.command == "sandbox-wrap"


def test_mcp_client_supervisor_retries_multiple_transient_failures_and_waits_generation(monkeypatch):
    from openprogram.extensions.mcp.client import MCPClient
    from openprogram.extensions.mcp.config import MCPServerConfig

    cfg = MCPServerConfig(name="remote", type="http", url="https://mcp.example/mcp")
    client = MCPClient(cfg)

    attempts = 0

    async def fake_run_http():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            # First run succeeded and became ready once, then dropped.
            client._session = object()  # type: ignore[assignment]
            client._session_generation += 1
            client._ready.set()
            raise ConnectionError("drop 1")
        if attempts == 2:
            # Reconnect attempt #1 failed before setting _session.
            raise ConnectionError("drop 2")
        # Reconnect attempt #2 succeeded, then shutdown.
        client._session = object()  # type: ignore[assignment]
        client._session_generation += 1
        client.error = None
        client.error_kind = None
        client._ready.set()
        client._shutdown.set()

    async def fast_wait_for(awaitable, timeout=None):
        await awaitable

    monkeypatch.setattr(client, "_run_http", fake_run_http)
    monkeypatch.setattr(asyncio, "wait_for", lambda coro, timeout=None: (_ for _ in ()).throw(asyncio.TimeoutError()) if attempts < 3 else fast_wait_for(coro, timeout))

    async def run():
        # Replace wait_for cleanly so shutdown wait times out instantly during retry backoff
        orig_wait_for = asyncio.wait_for

        async def retry_wait_for(coro, timeout=None):
            if hasattr(coro, "close"):
                coro.close()
            raise asyncio.TimeoutError()

        monkeypatch.setattr(asyncio, "wait_for", retry_wait_for)
        await client._supervisor()
        monkeypatch.setattr(asyncio, "wait_for", orig_wait_for)

    asyncio.run(run())
    assert attempts == 3
    assert client.error_kind is None


def test_mcp_client_signal_reconnect_clears_stale_session():
    from openprogram.extensions.mcp.client import MCPClient
    from openprogram.extensions.mcp.config import MCPServerConfig

    client = MCPClient(MCPServerConfig(name="srv", command=["python"]))
    client._session = object()  # type: ignore[assignment]
    client._ready.set()
    # Without an active supervisor task, injected mock _session is preserved while signalling.
    client._signal_reconnect()
    assert client._session is not None
    assert client._reconnect_signal.is_set()

    # With an active supervisor task, _signal_reconnect clears stale session & readiness.
    client._reconnect_signal.clear()
    client._supervisor_task = SimpleNamespace(done=lambda: False)  # type: ignore[assignment]
    client._signal_reconnect()
    assert client._session is None
    assert not client._ready.is_set()
    assert client._reconnect_signal.is_set()


# ---------------------------------------------------------------------------
# 6. recoverable_delete.restore_deleted manifest validation
# ---------------------------------------------------------------------------

def test_restore_deleted_rejects_escaped_source_and_protected_destination(tmp_path):
    from openprogram.host.sandbox.recoverable_delete import _validate_restore_paths, restore_deleted

    trash = tmp_path / "trash"
    (trash / "items").mkdir(parents=True)
    outside_secret = tmp_path / "host_secret.txt"
    outside_secret.write_text("SECRET", encoding="utf-8")

    valid_item = trash / "items" / "item1"
    valid_item.write_text("safe", encoding="utf-8")

    manifest = trash / "manifest.jsonl"
    manifest.write_text(
        "\n".join([
            json.dumps({
                "id": "escape-src",
                "trash_path": str(outside_secret),
                "original_path": str(tmp_path / "exfil.txt"),
                "kind": "file",
            }),
            json.dumps({
                "id": "protected-dst",
                "trash_path": str(valid_item),
                "original_path": str(tmp_path / ".bashrc"),
                "kind": "file",
            }),
        ]) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError):
        restore_deleted("escape-src", trash_root=trash)
    assert outside_secret.exists()

    with pytest.raises(ValueError):
        restore_deleted("protected-dst", trash_root=trash)
    assert not (tmp_path / ".bashrc").exists()

    with pytest.raises(ValueError):
        _validate_restore_paths(
            trash,
            str(valid_item),
            str(Path.home() / ".config" / "autostart" / "sub" / "evil.desktop"),
        )


# ---------------------------------------------------------------------------
# 7. commands/template.py single-pass substitution
# ---------------------------------------------------------------------------

def test_command_template_render_is_single_pass():
    from openprogram.runtime.commands.template import render

    rendered = render(
        "Args: $ARGUMENTS | Zero: $0 | Named: {{name}} | Env: ${OPENPROGRAM_CWD}",
        raw_args="$0 {{name}} ${OPENPROGRAM_CWD}",
        declared_args=[{"name": "name"}],
        env={"OPENPROGRAM_CWD": "/secret/cwd"},
    )
    assert rendered == (
        "Args: $0 {{name}} ${OPENPROGRAM_CWD} | Zero: $0 | Named: $0 | Env: /secret/cwd"
    )
