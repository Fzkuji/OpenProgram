"""A local sandbox runs commands in the host shell and keeps files inside its folder."""
from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from openprogram.operations import sandbox_manager
from openprogram.operations.sandbox_manager import SandboxManager

windows_only = pytest.mark.skipif(os.name != "nt", reason="behaviour of Windows")
PATCH = "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"


@pytest.fixture
def manager(tmp_path):
    found = SandboxManager(db_path=tmp_path / "sandboxes.sqlite", root_dir=tmp_path / "root")
    yield found
    found.close()


def _sandbox(manager, **options) -> dict:
    return manager.create_sandbox(driver="local_cow", network_enabled=True, **options)


def _run(manager, sandbox: dict, command: str, **options) -> dict:
    return manager.exec_command(sandbox["sandbox_id"], command, timeout_s=options.pop("timeout_s", 60), **options)


def _python(code: str) -> str:
    # The interpreter by a name both bash and PowerShell find on PATH.
    return f'python -c "{code}"'


@pytest.fixture
def python_on_path(monkeypatch):
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])


def test_files_are_written_read_and_listed(manager):
    sandbox = _sandbox(manager)
    key = sandbox["sandbox_id"]
    data = b"first\r\nsecond\n\x1a\x00end"
    manager.write_file(key, "a/b/data.bin", data)
    manager.write_file(key, "a/b/data.bin", data + b"!")
    assert base64.b64decode(manager.read_file(key, "a/b/data.bin")["content_b64"]) == data + b"!"
    assert (Path(sandbox["workdir"]) / "a" / "b" / "data.bin").read_bytes() == data + b"!"
    assert [entry["path"] for entry in manager.list_files(key, "a/b")] == ["a/b/data.bin"]
    assert [entry["path"] for entry in manager.list_files(key)] == ["a"]
    with pytest.raises(FileNotFoundError):
        manager.read_file(key, "a/missing.txt")
    with pytest.raises(PermissionError):
        manager.write_file(key, "a", b"a folder")
    with pytest.raises(PermissionError):
        manager.write_file(key, "a/b/data.bin/child", b"below a file")


@windows_only
@pytest.mark.parametrize("path", ["C:outside.txt", "C:/outside.txt", "file.txt:stream", "a/C:x"])
def test_a_drive_or_a_stream_is_no_path_of_the_sandbox(manager, path):
    sandbox = _sandbox(manager)
    with pytest.raises(PermissionError):
        manager.write_file(sandbox["sandbox_id"], path, b"x")
    with pytest.raises(PermissionError):
        manager.read_file(sandbox["sandbox_id"], path)


@windows_only
def test_a_junction_does_not_lead_out_of_the_sandbox(manager, tmp_path):
    import _winapi

    sandbox = _sandbox(manager)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    _winapi.CreateJunction(str(outside), str(Path(sandbox["workdir"]) / "link"))
    key = sandbox["sandbox_id"]
    with pytest.raises(PermissionError):
        manager.read_file(key, "link/secret.txt")
    with pytest.raises(PermissionError):
        manager.write_file(key, "link/new.txt", b"x")
    assert manager.list_files(key) == []
    assert [entry.name for entry in outside.iterdir()] == ["secret.txt"]


def test_python_in_a_sandbox_can_open_a_socket_loop(manager, python_on_path):
    done = _run(manager, _sandbox(manager), _python("import asyncio; asyncio.run(asyncio.sleep(0)); print('ran')"))
    assert (done["exit_code"], done["stdout"].strip()) == (0, "ran"), done["stderr"]


@windows_only
def test_the_environment_has_the_systems_variables_and_no_user_folder(manager, monkeypatch):
    monkeypatch.setenv("EXAMPLE_SECRET", "s3cret")
    environment = SandboxManager._scrubbed_local_env(r"C:\work")
    assert environment["SYSTEMROOT"] == os.environ["SYSTEMROOT"]
    assert environment["PATHEXT"] == os.environ["PATHEXT"]
    assert {environment[name] for name in ("HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR")} == {r"C:\work"}
    assert "EXAMPLE_SECRET" not in environment and "APPDATA" not in environment


@windows_only
def test_windows_powershell_starts_in_a_sandbox(manager):
    done = _run(manager, _sandbox(manager), "powershell.exe -NoProfile -NonInteractive -Command 1+1")
    assert (done["exit_code"], done["stdout"].strip()) == (0, "2"), done["stderr"]


@windows_only
def test_a_command_runs_in_the_host_shell(manager, monkeypatch):
    from openprogram.host._platform import command_shell

    if command_shell.host_shell().kind == "git-bash":
        done = _run(manager, _sandbox(manager), "x='a b'; for i in 1 2; do echo \"$x $i\"; done | tail -1; exit 3")
        assert (done["exit_code"], done["stdout"]) == (3, "a b 2\n"), done["stderr"]
    monkeypatch.setattr(command_shell, "host_shell", lambda platform=None: command_shell.windows_powershell())
    done = _run(manager, _sandbox(manager), "$x = 'é'; Write-Output \"$x 1\"; exit 3")
    assert (done["exit_code"], done["stdout"].strip()) == (3, "é 1"), done["stderr"]


@windows_only
def test_a_timeout_ends_what_the_command_started(manager, python_on_path):
    sandbox = _sandbox(manager)
    marker = Path(sandbox["workdir"]) / "late.txt"
    started = time.monotonic()
    done = _run(manager, sandbox, _python("import time; time.sleep(6); open('late.txt', 'w').close()"), timeout_s=1.5)
    assert done["timed_out"] and time.monotonic() - started < 6
    time.sleep(max(0.0, 7.5 - (time.monotonic() - started)))
    assert not marker.exists()


def _repository(folder: Path) -> None:
    (folder / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "first"]):
        subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True)


def test_a_winning_patch_is_applied_to_the_base_sandbox(manager):
    from openprogram.interfaces.server.routes.execution import speculative
    from openprogram.runtime.execution.speculative_search import SpeculativeSearchConfig

    sandbox = _sandbox(manager)
    folder = Path(sandbox["workdir"])
    _repository(folder)
    config = SpeculativeSearchConfig.from_dict({"prompt": "fix", "base_sandbox_id": sandbox["sandbox_id"]})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sandbox_manager, "get_sandbox_manager", lambda: manager)
        *_, executor, _judge, promote = speculative._build_default_hooks(cfg=config, workspace_id="default")
    run = {"config": {"base_sandbox_id": sandbox["sandbox_id"]}, "workspace_id": "default"}
    branch = {"verifier_report": {"metadata": {"diff_text": PATCH}}}
    assert asyncio.run(promote(run, branch))["mode"] == "git_apply"
    assert "return a + b" in (folder / "calc.py").read_text(encoding="utf-8")
    # A second time the lines are gone: a real conflict is still one.
    with pytest.raises(ValueError, match="winning diff conflict"):
        asyncio.run(promote(run, branch))

    executor.model_caller = lambda *_args: {"output_text": "back", "patch": PATCH.replace("-    return a - b\n+    return a + b", "-    return a + b\n+    return a * b")}
    result = asyncio.run(executor({"model_id": "m", "prompt": "p", "sandbox_id": sandbox["sandbox_id"],
                                   "workspace_id": "default"}))
    assert result.test_results["patch::git_apply"] is True
    assert "return a * b" in (folder / "calc.py").read_text(encoding="utf-8")


def _new_file(name: str) -> str:
    return f"--- /dev/null\n+++ b/{name}\n@@ -0,0 +1 @@\n+x\n"


def _rename(old: str, new: str) -> str:
    return f"diff --git a/{old} b/{new}\nsimilarity index 100%\nrename from {old}\nrename to {new}\n"


@windows_only
@pytest.mark.parametrize("patch", [
    _new_file("link/new.txt"),
    _new_file("link/deep/new.txt"),
    _new_file("fine.txt") + _new_file("link/new.txt"),
    _rename("own.txt", "link/moved.txt"),
    _rename("link/secret.txt", "moved.txt"),
    "--- a/link/secret.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-secret\n",
], ids=["create", "create-deeper", "second-file", "rename-into", "rename-out-of", "delete"])
def test_a_patch_does_not_follow_a_junction(manager, tmp_path, patch):
    import _winapi

    sandbox = _sandbox(manager)
    folder = Path(sandbox["workdir"])
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret\n")
    (folder / "own.txt").write_bytes(b"own\n")
    _winapi.CreateJunction(str(outside), str(folder / "link"))
    for check in (True, False):
        done = manager.apply_patch(sandbox["sandbox_id"], patch, check)
        assert done["exit_code"] != 0 and "junction" in done["stderr"]
    assert [entry.name for entry in outside.iterdir()] == ["secret.txt"]
    assert (outside / "secret.txt").read_bytes() == b"secret\n"
    assert sorted(entry.name for entry in folder.iterdir()) == ["link", "own.txt"]


@windows_only
def test_a_patch_names_files_of_the_sandbox_below_another_repository(manager, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True)
    sandbox = _sandbox(manager)
    folder = Path(sandbox["workdir"])
    (folder / "own.txt").write_bytes(b"own\n")
    (folder / "a").write_bytes(b"x\n")
    patch = (_new_file("new dir/\u6587 b.txt") + "--- a/a\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
             + _new_file("a/b.txt") + _rename("own.txt", "c/own.txt"))
    done = manager.apply_patch(sandbox["sandbox_id"], patch, False)
    assert done["exit_code"] == 0, done["stderr"]
    assert sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()) == [
        "a/b.txt", "c/own.txt", "new dir/\u6587 b.txt"]


@pytest.mark.parametrize("patch_fn", [None, lambda *_args: None], ids=["no-function", "function-declines"])
def test_a_long_winning_patch_is_applied_by_a_command(patch_fn):
    from openprogram.runtime.execution.speculative_agent_executor import build_sandbox_winner_promoter

    commands: list[str] = []

    def run_command(_sandbox_id, command, _workspace_id):
        commands.append(command)
        return {"exit_code": 0}

    # The parameter exists only where a sandbox applies patches without a command.
    options = {"sandbox_patch_fn": patch_fn} if patch_fn else {}
    promote = build_sandbox_winner_promoter(sandbox_exec_fn=run_command, **options)
    branch = {"verifier_report": {"metadata": {"diff_text": _new_file("x" * 40_000)}}}
    run = {"config": {"base_sandbox_id": "base"}, "workspace_id": "default"}
    assert asyncio.run(promote(run, branch))["mode"] == "git_apply"
    assert ["--check" in command for command in commands] == [True, False]


def test_a_long_branch_patch_is_refused_before_a_command():
    from openprogram.runtime.execution.speculative_agent_executor import SpeculativeAgentExecutor

    commands: list[str] = []
    executor = SpeculativeAgentExecutor(
        model_caller=lambda *_args: {"output_text": "long", "patch": _new_file("x" * 40_000)},
        sandbox_exec_fn=lambda _sandbox_id, command, _workspace_id: commands.append(command) or {"exit_code": 0},
        allow_patch_apply=True,
    )
    result = asyncio.run(executor({"model_id": "m", "prompt": "p", "sandbox_id": "s", "workspace_id": "default"}))
    assert result.test_results["patch::git_apply"] is False
    assert commands == []


def test_deleting_a_sandbox_removes_its_repository(manager):
    sandbox = _sandbox(manager)
    _repository(Path(sandbox["workdir"]))
    assert manager.delete_sandbox(sandbox["sandbox_id"])
    assert not Path(sandbox["workdir"]).exists()


@windows_only
@pytest.mark.parametrize("powershell", [False, True])
def test_a_session_without_a_command_opens_the_host_shell(manager, monkeypatch, powershell):
    from openprogram.host._platform import command_shell

    shell = command_shell.windows_powershell() if powershell else command_shell.host_shell()
    monkeypatch.setattr(sandbox_manager, "host_shell", lambda: shell)
    monkeypatch.setenv("SHELL", "/usr/bin/bash")
    stream = manager.open_pty_stream(_sandbox(manager)["sandbox_id"])

    async def session() -> bytes:
        await stream.start()
        await stream.write("echo sum$((40+2))\n" if not shell.is_powershell else "echo \"sum$(40+2)\"\n")
        await stream.write("exit\n")
        seen = b""
        async for chunk in stream.stream_chunks():
            seen += chunk
        await stream.close()
        return seen

    assert b"sum42" in asyncio.run(asyncio.wait_for(session(), 60))


@windows_only
def test_a_session_has_a_terminal_with_a_size(manager):
    program = ("import os, sys; print('tty', sys.stdin.isatty(), sys.stdout.isatty(), *os.get_terminal_size(), flush=True); "
               "input('again? '); print('now', *os.get_terminal_size()); raise SystemExit(6)")
    stream = manager.open_pty_stream(_sandbox(manager)["sandbox_id"], argv=[sys.executable, "-c", program], cols=100, rows=30)

    async def session() -> tuple[bytes, int | None]:
        await stream.start()
        seen, resized = b"", False
        async for chunk in stream.stream_chunks():
            seen += chunk
            if b"again?" in seen and not resized:
                resized = True
                assert await stream.resize(90, 20)
                await stream.write("\n")
        return seen, await stream.close()

    seen, code = asyncio.run(asyncio.wait_for(session(), 60))
    assert b"tty True True 100 30" in seen and b"now 90 20" in seen and code == 6


@windows_only
@pytest.mark.parametrize("command", [
    "python late.py\n",
    # The shell itself is gone when the session closes.
    "python late.py &\nexit\n",
], ids=["running", "background"])
def test_closing_a_session_ends_what_it_started(manager, python_on_path, command):
    from openprogram.host._platform import command_shell

    if "&" in command and command_shell.host_shell().is_powershell:
        pytest.skip("Windows PowerShell has no background operator")
    sandbox = _sandbox(manager)
    folder = Path(sandbox["workdir"])
    (folder / "late.py").write_text(
        "import time\nopen('started.txt', 'w').close()\ntime.sleep(8)\nopen('late.txt', 'w').close()\n",
        encoding="utf-8")
    stream = manager.open_pty_stream(sandbox["sandbox_id"])

    async def session() -> float:
        await stream.start()
        await stream.write(command)
        while not (folder / "started.txt").exists():
            await asyncio.sleep(0.05)
        if "exit" in command:
            while stream._is_running_sync():
                await asyncio.sleep(0.05)
        started = time.monotonic()
        await stream.close()
        return time.monotonic() - started

    took = asyncio.run(asyncio.wait_for(session(), 60))
    assert took < 5
    time.sleep(9 - took)
    assert not (folder / "late.txt").exists()


def test_a_session_that_cannot_start_says_why(manager, monkeypatch, tmp_path):
    from fastapi import FastAPI
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from openprogram.interfaces.server.routes.execution import sandboxes
    from openprogram.operations import sandbox_hibernator

    class Awake:
        async def ensure_awake_async(self, *_args, **_options):
            return None

    monkeypatch.setattr(sandbox_hibernator, "get_sandbox_hibernator", lambda: Awake())
    monkeypatch.setattr(sandboxes, "get_sandbox_manager", lambda: manager, raising=False)
    monkeypatch.setattr(sandbox_manager, "get_sandbox_manager", lambda: manager)
    app = FastAPI()
    sandboxes.register(app)

    async def owner(scope, receive, send):
        if scope["type"] == "websocket":
            scope.setdefault("state", {})["authority"] = {"kind": "owner", "scopes": ["*"], "role": "owner"}
        await app(scope, receive, send)

    monkeypatch.setattr("openprogram.state.authority.authority_has_scope", lambda *_args: True)
    monkeypatch.setattr(sandboxes, "caller_tenant", lambda _authority: ("default", "default", True, "owner"))
    key = _sandbox(manager)["sandbox_id"]
    with TestClient(owner).websocket_connect(f"/api/sandboxes/{key}/pty?cmd=no-such-program-here") as socket:
        message = socket.receive_json()
        assert message["type"] == "error" and "no-such-program-here" in message["error"]
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_json()
    assert closed.value.code == 1011
