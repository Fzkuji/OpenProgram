"""A peer's shell command on a Windows computer: it travels as ``/bin/sh -lc``
and runs in the shell local commands use there."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.host._platform import command_shell
from openprogram.host._platform.processes import process_alive
from openprogram.host.backend.base import RunResult
from openprogram.host.backend.mesh import MeshExecutionBackend
from openprogram.host.machines.remote import RemoteFS
from openprogram.host.sandbox.recoverable_delete import SHIMS_ENV
from openprogram.operations.mesh import pty_bridge, remote_ops, unified_exec
from openprogram.operations.mesh.relay_rpc import build_local_mesh_relay_dispatch
from openprogram.state.mesh_state import MeshStateStore

GIT_BASH = command_shell.ShellProfile("git-bash", "C:\\Git\\bin\\bash.exe", "install")
POWERSHELL = command_shell.ShellProfile("powershell51", "C:\\ps\\powershell.exe", "system", edition="5.1")

ROOT = Path("project")


def _shell_text(text: str) -> list[str]:
    return ["/bin/sh", "-lc", text]


def test_the_shell_is_chosen_by_the_computer_that_runs_it(monkeypatch):
    monkeypatch.setattr(remote_ops.sys, "platform", "win32")
    monkeypatch.setattr(command_shell, "host_shell", lambda: GIT_BASH)
    argv, env, folder = remote_ops._local_argv(_shell_text("cd -- 'a b' && pwd"), {"PATH": "p"}, ROOT)
    assert argv[0] == GIT_BASH.path and folder == ROOT
    assert "cd -- 'a b' && pwd" in env.values() and env["PATH"] == "p"
    # A command given as a program and its arguments starts without a shell.
    monkeypatch.setattr("shutil.which", lambda *_: None)  # Python's own asks Windows itself for "win32".
    assert remote_ops._local_argv(["no-such-program", "a b"], {"PATH": "p"}, ROOT) == (
        ["no-such-program", "a b"], {"PATH": "p"}, ROOT)


@pytest.mark.parametrize("folder", ["src", "a b", "it's", "John\u2019s files", "\u2018a\u201a \u201bb"])
def test_powershell_gets_the_working_folder_in_its_own_words(monkeypatch, folder):
    seen = []
    monkeypatch.setattr(remote_ops.sys, "platform", "win32")
    monkeypatch.setattr(command_shell, "host_shell", lambda: POWERSHELL)
    monkeypatch.setattr("openprogram.host.backend.local.host_shell_invocation",
                        lambda text, env, profile: (seen.append(text) or ["x"], False, env))
    remote_ops._local_argv(_shell_text(f"cd -- {shlex.quote(folder)} && git status"), {}, ROOT)
    # PowerShell ends a quoted string at a typographic apostrophe too.
    quoted = "".join(char * 2 if char in "'\u2018\u2019\u201a\u201b" else char for char in folder)
    assert seen == [f"Set-Location -LiteralPath '{quoted}' -ErrorAction Stop; git status"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX computers")
def test_a_posix_computer_runs_the_command_it_was_sent():
    env = {"PATH": "p"}
    assert remote_ops._local_argv(_shell_text("pwd"), env, ROOT) == (_shell_text("pwd"), env, ROOT)
    assert remote_ops._local_argv(["./tool", "a"], env, ROOT) == (["./tool", "a"], env, ROOT)


def test_a_posix_login_shell_finds_the_commands_that_keep_deleted_files_first(monkeypatch):
    monkeypatch.setattr(remote_ops.sys, "platform", "linux")
    env = {"PATH": "p", SHIMS_ENV: "/shims"}
    assert remote_ops._local_argv(_shell_text("rm a"), env, ROOT) == (
        _shell_text('PATH="$OPENPROGRAM_DELETE_SHIMS:$PATH"; export PATH\nrm a'), env, ROOT)


@pytest.fixture
def peer(tmp_path, monkeypatch):
    """Runs one command in a registered project of this computer."""
    monkeypatch.setattr(remote_ops, "_audit_event", lambda **kwargs: None)
    folder = tmp_path / "project"
    (folder / "a b").mkdir(parents=True)
    store = MeshStateStore(tmp_path / "mesh.sqlite")
    node = store.get_identity().node_id
    store.upsert_projects(node, [{"project_id": "p", "name": "P", "workdir": str(folder),
                                  "repo_fingerprint": "f"}])

    def run(command, timeout=60.0, trash=None):
        return asyncio.run(remote_ops.execute_local_command(
            store, project_id="p", command=command, timeout_s=timeout, trash=trash))

    run.store, run.node, run.folder = store, node, folder
    return run


@pytest.fixture
def without_git_bash(monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Windows PowerShell")
    monkeypatch.setattr(command_shell, "host_shell", lambda platform=None: command_shell.windows_powershell())


def _sent(command, rel_path: str, monkeypatch) -> list[str]:
    """What ``mesh://`` execution sends for ``command`` in a sub-folder."""
    sent = []

    async def dispatch(coord, **request):
        sent.append(request["command"])
        return {}

    monkeypatch.setattr(unified_exec, "dispatch_node_exec", dispatch)
    asyncio.run(unified_exec.execute_mesh_uri_op(
        None, f"mesh://node-b/p/{rel_path}", action="exec", command=command))
    return sent[0]


def test_an_argument_list_runs_in_a_sub_folder_without_git_bash(peer, monkeypatch, without_git_bash):
    arguments = ["say \"hi\"", "$HOME", "it's & more", ""]
    show = "import json, os, sys; print(json.dumps([os.path.basename(os.getcwd()), *sys.argv[1:]]))"
    job = peer(_sent([sys.executable, "-c", show, *arguments], "a b", monkeypatch))
    assert json.loads(job["stdout"]) == ["a b", *arguments], job["stderr"]
    # Shell text written by the caller keeps its operators.
    job = peer(_sent("Write-Output hi | ForEach-Object { $_ + (Split-Path -Leaf $PWD) }", "a b", monkeypatch))
    assert job["stdout"].strip() == "hia b", job["stderr"]
    job = peer(_sent(["cmd", "/c", "exit 0"], "missing", monkeypatch))
    assert job["status"] == "failed" and job["stderr"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch files")
@pytest.mark.parametrize("name", ["mesh-tool", "./mesh-tool.cmd"])
def test_an_argument_list_may_name_a_batch_file(peer, monkeypatch, name):
    (peer.folder / "mesh-tool.cmd").write_text("@echo off\necho [%1]\n", encoding="ascii")
    monkeypatch.setenv("PATH", str(peer.folder) + os.pathsep + os.environ["PATH"])
    assert peer([name, "a & b"])["stdout"].strip() == '["a & b"]'
    assert "line break" in peer([name, "a\nb"])["stderr"]


@pytest.mark.parametrize("text", ["if [ -d . ]; then echo yes; fi", "export NAME=value", "ls -la"])
def test_posix_text_without_git_bash_says_why_it_failed(peer, without_git_bash, text):
    assert "run in PowerShell, not in a POSIX shell" in peer(_shell_text(text))["stderr"]


def test_powershell_text_gets_no_note(peer, without_git_bash):
    job = peer(_shell_text("[Console]::Error.WriteLine('broken'); exit 3"))
    assert (job["exit_code"], job["stderr"].strip()) == (3, "broken")


def test_the_remote_file_tools_say_that_git_bash_is_missing(peer, monkeypatch, without_git_bash):
    backend = MeshExecutionBackend.__new__(MeshExecutionBackend)

    def run(command, timeout=30.0, cwd=None):
        job = peer(_shell_text(command))
        return RunResult(job["exit_code"], job["stdout"], job["stderr"])

    monkeypatch.setattr(backend, "run", run)
    remote = RemoteFS.__new__(RemoteFS)
    remote.machine, remote.backend = SimpleNamespace(id="peer", is_local=True), backend
    for use in (lambda: remote.stat("a"), lambda: remote.read_bytes("a"), lambda: remote.write_bytes("a", b"x")):
        with pytest.raises(ConnectionError, match="need a POSIX shell.*Install Git for Windows"):
            use()


@pytest.mark.skipif(sys.platform != "win32", reason="the shells of Windows")
@pytest.mark.parametrize("powershell", [False, True])
@pytest.mark.parametrize("command", [None, ["/bin/sh"]])
def test_a_terminal_opens_the_host_shell(peer, monkeypatch, powershell, command):
    shell = command_shell.windows_powershell() if powershell else command_shell.host_shell()
    monkeypatch.setattr(command_shell, "host_shell", lambda platform=None: shell)
    manager = pty_bridge.MeshPtyManager(store=peer.store)
    monkeypatch.setattr(pty_bridge, "get_mesh_pty_manager", lambda: manager)
    dispatch = build_local_mesh_relay_dispatch(SimpleNamespace(store=lambda: peer.store))
    sender = SimpleNamespace(node_id="node-b")

    async def session():
        code, answer = await dispatch(
            sender, "POST", f"/api/mesh/nodes/{peer.node}/pty", {"project_id": "p", "command": command})
        assert code == 201, answer
        pty_id = answer["pty"]["pty_id"]
        try:
            _viewer, replay, queue = manager.attach(pty_id)
            seen = replay.decode()
            manager.write_input(pty_id, b'echo "sum$(40+2)"\n' if shell.is_powershell else b"echo sum$((40+2))\n")
            while "sum42" not in seen:
                frame = await asyncio.wait_for(queue.get(), 60)
                assert frame["type"] == "pty.output", (frame, seen)
                seen += frame["data_utf8"]
            return answer["pty"]["command"]
        finally:
            await manager.close_session(pty_id)

    assert asyncio.run(session()) == shell.interactive_argv()


@pytest.mark.skipif(sys.platform != "win32", reason="a Windows Job Object holds the session")
@pytest.mark.parametrize("ended_by", ["exit", "close"])
def test_a_program_left_running_goes_on_when_the_shell_exits(peer, tmp_path, ended_by):
    pid_file = tmp_path / "pid"
    program = "import os, sys, time; open(sys.argv[1], 'w').write(f'{os.getpid()} '); time.sleep(60)"
    # What `nohup program &` is in a shell: it holds none of the session's streams.
    shell = ("import subprocess, sys\n"
             f"subprocess.Popen([sys.executable, '-c', {program!r}, {str(pid_file)!r}], stdin=-3, stdout=-3, stderr=-3)\n"
             "sys.stdin.readline()")
    manager = pty_bridge.MeshPtyManager(store=peer.store)

    async def session():
        pty_id = (await manager.spawn_session(project_id="p", command=[sys.executable, "-c", shell]))["pty_id"]
        ended = manager._sessions[pty_id].wait_task
        deadline = time.monotonic() + 60
        while not (pid_file.exists() and pid_file.read_text().endswith(" ")):
            assert time.monotonic() < deadline
            await asyncio.sleep(0.05)
        if ended_by == "exit":
            manager.write_input(pty_id, b"\n")
            await asyncio.wait_for(ended, 60)
        else:
            await manager.close_session(pty_id)

    asyncio.run(session())
    pid = int(pid_file.read_text())
    try:
        deadline = time.monotonic() + (1 if ended_by == "exit" else 10)  # an ended job takes a moment to end its members
        while process_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert process_alive(pid) is (ended_by == "exit")
    finally:
        if process_alive(pid):
            os.kill(pid, signal.SIGTERM)


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows pseudo console")
def test_a_session_has_a_terminal_with_a_size(peer):
    program = ("import os, sys; print('tty', sys.stdin.isatty(), sys.stdout.isatty(), *os.get_terminal_size(), flush=True); "
               "input('again? '); print('now', *os.get_terminal_size()); raise SystemExit(6)")
    manager = pty_bridge.MeshPtyManager(store=peer.store)

    async def session():
        pty_id = (await manager.spawn_session(
            project_id="p", command=[sys.executable, "-c", program], cols=100, rows=30))["pty_id"]
        _viewer, replay, queue = manager.attach(pty_id)
        seen, resized = replay.decode(), False
        while True:
            if "again?" in seen and not resized:  # The replay can hold the question already.
                resized = True
                manager.resize(pty_id, 90, 20)
                manager.write_input(pty_id, b"\n")
            frame = await asyncio.wait_for(queue.get(), 60)
            seen += frame.get("data_utf8", "")
            if frame["type"] == "pty.exit":
                return seen, frame["exit_code"]

    seen, code = asyncio.run(session())
    assert "tty True True 100 30" in seen and "now 90 20" in seen and code == 6


@pytest.mark.parametrize("shell", ["host", "powershell"])
def test_ptc_code_runs_on_this_computer_and_calls_the_senders_tools(peer, monkeypatch, shell):
    from openprogram.runtime.ptc import runner

    if shell == "powershell":
        if sys.platform != "win32":
            pytest.skip("Windows PowerShell")
        monkeypatch.setattr(command_shell, "host_shell", lambda platform=None: command_shell.windows_powershell())
    monkeypatch.delenv("OPENPROGRAM_MESH_PYTHON", raising=False)

    def run(self, command, timeout=30.0, cwd=None):
        job = peer(_shell_text(command), timeout)
        return RunResult(job["exit_code"], job["stdout"], job["stderr"])

    monkeypatch.setattr(MeshExecutionBackend, "run", run)

    class Broker:
        ops_used = 0

        async def call(self, name, arguments):
            self.ops_used += 1
            return {"name": name, **arguments}

        async def end_calls(self):
            pass

    # Longer than a Windows command line holds.
    filler = "# " + "x" * 40_000
    code = (f"{filler}\nimport os\nanswer = await tools.call('read', path='it\\'s \u5b57')\n"
            "print('out \u5b57', input() if False else '')\n[os.path.basename(os.getcwd()), answer]")
    result = asyncio.run(runner.run_ptc_code(code, broker=Broker(), mesh_node_id="node-b", workspace_id="p", timeout_s=60))
    assert result.ok, result.error
    assert result.return_value == ["project", {"name": "read", "path": "it's \u5b57"}]
    assert "out \u5b57" in result.stdout


def test_only_the_runners_own_command_gets_openprograms_python(monkeypatch):
    sent = "python3 -I -B -X utf8 -c "
    monkeypatch.setattr(remote_ops.sys, "platform", "win32")
    assert remote_ops._sent_python(_shell_text(sent + shlex.quote("print('a')\n")), ROOT) == (
        ["-I", "-B", "-X", "utf8"], "print('a')\n", ROOT)
    assert remote_ops._sent_python(_shell_text("cd 'a b' || exit\npython3 -X utf8 -c 'print(1)'"), ROOT) == (
        ["-X", "utf8"], "print(1)", ROOT / "a b")
    for other in ("python3 tool.py", sent + "'print(1)' | cat", sent + "'a' 'b'", sent + "'open"):
        assert remote_ops._sent_python(_shell_text(other), ROOT) is None
    assert remote_ops._sent_python(["python3", "-I"], ROOT) is None
    monkeypatch.setattr(remote_ops.sys, "platform", "linux")
    assert remote_ops._sent_python(_shell_text(sent + "'print(1)'"), ROOT) is None


@pytest.mark.parametrize("line_end", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_a_handoff_patch_applies_to_the_same_files(tmp_path, line_end):
    folders = [tmp_path / "a", tmp_path / "b"]
    old = line_end.join(["one", "two \u5b57", "three", ""]).encode()
    for folder in folders:
        folder.mkdir()
        (folder / "f.txt").write_bytes(old)
        for command in (["init", "-q"], ["config", "core.autocrlf", "false"], ["add", "."],
                        ["-c", "user.name=n", "-c", "user.email=e@e", "commit", "-qm", "m"]):
            subprocess.run(["git", *command], cwd=folder, check=True, capture_output=True)
    new = old.replace(b"three", b"four")
    (folders[0] / "f.txt").write_bytes(new)
    patch = remote_ops._extract_git_patch(str(folders[0]))
    assert remote_ops._apply_git_patch(str(folders[1]), patch)
    assert (folders[1] / "f.txt").read_bytes() == new


def _git_project(folder: Path) -> Path:
    folder.mkdir()
    (folder / "old.txt").write_bytes(b"old\n")
    for command in (["init", "-q"], ["config", "core.autocrlf", "false"], ["add", "."],
                    ["-c", "user.name=n", "-c", "user.email=e@e", "commit", "-qm", "m"]):
        subprocess.run(["git", *command], cwd=folder, check=True, capture_output=True)
    return folder


ADDED = "diff --git a/{0} b/{0}\nnew file mode 100644\n--- /dev/null\n+++ b/{0}\n@@ -0,0 +1 @@\n+new\n"
DELETED = "diff --git a/old.txt b/old.txt\ndeleted file mode 100644\n--- a/old.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n"


def test_a_handoff_patch_adds_and_deletes_files(tmp_path):
    folder = _git_project(tmp_path / "a")
    assert remote_ops._apply_git_patch(str(folder), ADDED.format("sub/new.txt") + DELETED)
    assert (folder / "sub" / "new.txt").read_bytes() == b"new\n" and not (folder / "old.txt").exists()
    for name in ("/etc/x", "/dev/null/x", "../x", ".git/config"):
        with pytest.raises(PermissionError):
            remote_ops._validate_safe_git_patch(ADDED.format("x").replace("+++ b/x", "+++ " + name))
    with pytest.raises(PermissionError):
        remote_ops._validate_safe_git_patch("diff --git /dev/null b/x\n")


@pytest.fixture
def junctions(peer, tmp_path):
    """The project with a junction to itself, one to a folder outside it and one to its .git."""
    if sys.platform != "win32":
        pytest.skip("junctions")
    import _winapi

    (tmp_path / "outside").mkdir()
    (peer.folder / ".git").mkdir()
    (peer.folder / "a b" / "f.txt").write_text("needle", encoding="utf-8")
    for name, target in {"loop": peer.folder, "out": tmp_path / "outside", "git": peer.folder / ".git"}.items():
        _winapi.CreateJunction(str(target), str(peer.folder / name))
    return peer


def test_a_junction_in_a_project_is_no_folder_of_it(junctions, monkeypatch):
    from openprogram.operations.mesh import workspace_sync

    # A walk that enters the junctions meets the file once more on every round.
    seen = []
    matcher = "openprogram.state.code_index.load_ignore_matcher"
    monkeypatch.setattr(matcher, lambda root: lambda rel, folder=False: seen.append(rel))
    assert list(workspace_sync.compute_workspace_merkle(junctions.folder).files) == ["a b/f.txt"]
    assert seen == ["a b", "a b/f.txt"]

    def ask(action, path="", **options):
        return remote_ops.execute_local_file_op(junctions.store, project_id="p", action=action, path=path, **options)

    assert [entry["name"] for entry in ask("list")["entries"]] == ["a b"]
    monkeypatch.setattr(remote_ops, "_grep_with_rg", lambda *a, **k: None)
    assert [match["path"] for match in ask("grep", pattern="needle")["matches"]] == ["a b/f.txt"]
    for path in ("loop/a b/f.txt", "out/new.txt", "git/config"):
        with pytest.raises(PermissionError):
            ask("write", path, content="x")


def test_a_handoff_patch_writes_through_no_junction(tmp_path):
    if sys.platform != "win32":
        pytest.skip("git refuses a path beyond a symbolic link itself")
    import _winapi

    folder, outside = _git_project(tmp_path / "a"), tmp_path / "outside"
    outside.mkdir()
    _winapi.CreateJunction(str(outside), str(folder / "link"))
    assert not remote_ops._apply_git_patch(str(folder), ADDED.format("link/new.txt"))
    assert list(outside.iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="names Windows does not allow")
@pytest.mark.parametrize("name", ["what?.md", "a|b.txt", "12:30.md", "trail.", "new/dir?/x.txt"])
def test_a_file_name_windows_does_not_allow_is_refused_by_name(peer, name):
    from openprogram.operations.mesh import workspace_sync

    before = sorted(peer.folder.rglob("*"))
    for action, content in (("write", "x"), ("read", None)):
        with pytest.raises(PermissionError, match="Windows"):
            remote_ops.execute_local_file_op(peer.store, project_id="p", action=action, path=name, content=content)
    with pytest.raises(PermissionError, match="Windows"):
        workspace_sync._write_confined_bytes(peer.folder, name, b"x")
    assert sorted(peer.folder.rglob("*")) == before


@pytest.mark.parametrize("name", ["what?.md", "a|b.txt"])
def test_a_handoff_goes_on_without_a_patch_for_a_name_windows_does_not_allow(tmp_path, monkeypatch, name):
    files, hand_over = _two_computers_with(tmp_path, b"one\n")
    monkeypatch.setattr(remote_ops, "_extract_git_patch", lambda workdir: ADDED.format(name))
    answer = hand_over()
    assert answer["patch_applied"] is (sys.platform != "win32")
    assert (files[1].parent / "f.txt").read_bytes() == b"one\n"


@pytest.fixture
def on_the_peer(peer, monkeypatch):
    """``(name, arguments)`` calls a tool in a conversation on the machine ``peer``; ``folder`` is the conversation's."""
    from openprogram.host import machines
    from openprogram.programs.tools.code import execute_code

    bash = importlib.import_module("openprogram.programs.tools.files.bash.bash")
    limits, bound = [], []

    def request(self, method, path, body=None, *, timeout_s=None):
        limits.append(body["timeout_s"])
        return 200, peer(body["command"], body["timeout_s"], body.get("trash"))

    backend = MeshExecutionBackend("node-b", "p")
    monkeypatch.setattr(MeshExecutionBackend, "_request_json", request)
    for module in (machines, bash):
        monkeypatch.setattr(module, "get_active_backend", lambda: backend)
    monkeypatch.setattr("openprogram.host.processes.current_owner", lambda: ("s", None, None))
    for module in (bash, importlib.import_module("openprogram.state.worktree.context")):
        monkeypatch.setattr(module, "current_worktree_path", lambda: bound[0] if bound else None)

    def call(name, folder=None, **arguments):
        bound[:] = [command_shell.msys_path(str(folder)) if sys.platform == "win32" else str(folder)] if folder else []
        if name == "bash":
            result = asyncio.run(bash.bash.execute("call", arguments, None, None))
            return result.content[0].text, bool(result.is_error)
        result = execute_code.execute(**arguments)
        return (result, False) if isinstance(result, str) else (result.text, result.is_error)

    call.limits, call.backend = limits, backend
    return call


def test_the_bash_tool_runs_on_a_mesh_machine(peer, on_the_peer, monkeypatch):
    text, failed = on_the_peer("bash", command="pwd; echo two")
    assert "exit_code=0 (backend=mesh)" in text and "/project\ntwo" in text and not failed
    assert on_the_peer.limits == [120.0]
    text, _ = on_the_peer("bash", folder=peer.folder / "a b", command="pwd")
    assert "/project/a b\n" in text + "\n"
    text, failed = on_the_peer("bash", folder=peer.folder / "missing", command="echo ran; exit 0")
    assert failed and "\nran" not in text
    text, failed = on_the_peer("bash", command="exit 3")
    assert failed and "exit_code=3" in text
    text, failed = on_the_peer("bash", command="echo ran", tty=True)
    assert failed and "tty needs the local backend" in text

    monkeypatch.setattr(on_the_peer.backend, "run", lambda *a, **k: RunResult(-1, "part", "", timed_out=True))
    text, failed = on_the_peer("bash", command="sleep 200")
    assert failed and "timeout after 120.0s via mesh" in text and "keeps no command running" in text


def test_python_code_runs_on_a_mesh_machine(peer, on_the_peer):
    code = "import os, sys\nprint(os.path.basename(os.getcwd()), 'it\\'s \u5b57', file=sys.stdout)\n"
    text, failed = on_the_peer("execute_code", folder=peer.folder / "a b", code=code)
    assert "a b it's \u5b57" in text and "exit=0" in text and "backend=mesh" in text and not failed
    text, failed = on_the_peer("execute_code", code="import os; print(os.path.basename(os.getcwd())); raise SystemExit('no')")
    assert failed and "exit=1" in text and "project" in text and "## stderr\nno" in text


def test_a_working_folder_for_powershell_is_read_from_both_spellings(monkeypatch):
    seen = []
    monkeypatch.setattr(remote_ops.sys, "platform", "win32")
    monkeypatch.setattr(command_shell, "host_shell", lambda: POWERSHELL)
    monkeypatch.setattr("openprogram.host.backend.local.host_shell_invocation",
                        lambda text, env, profile: (seen.append(text) or ["x"], False, env))
    remote_ops._local_argv(_shell_text("cd 'a b' || exit\ngit status"), {}, ROOT)
    assert seen == ["Set-Location -LiteralPath 'a b' -ErrorAction Stop; git status"]


def _two_computers_with(tmp_path, content: bytes):
    """A session's owner and another computer, both with a clone of one project; handing over is ``hand_over()``."""
    stores = [MeshStateStore(tmp_path / f"{name}.sqlite") for name in "ab"]
    ids = [store.get_identity().node_id for store in stores]
    files = []
    for name, store, node in zip("ab", stores, ids):
        folder = tmp_path / name
        folder.mkdir()
        for file in ("f.txt", "g.txt"):
            (folder / file).write_bytes(content)
        for command in (["init", "-q"], ["config", "core.autocrlf", "false"], ["add", "."],
                        ["-c", "user.name=n", "-c", "user.email=e@e", "commit", "-qm", "m"]):
            subprocess.run(["git", *command], cwd=folder, check=True, capture_output=True)
        store.upsert_projects(node, [{"project_id": "p", "name": "P", "workdir": str(folder), "repo_fingerprint": "f"}])
        files.append(folder / "f.txt")
    stores[0].upsert_sessions(ids[0], [{"session_id": "s", "project_id": "p", "title": "S"}])
    stores[0].upsert_peer(node_id=ids[1], mesh_id=stores[0].get_identity().mesh_id, display_name="b", routes=[])

    async def broadcast(*_args, **_options):
        return None

    async def post(_peer, _path, body, **_options):
        body = json.loads(json.dumps(body, ensure_ascii=False).encode("utf-8"))
        answer = await remote_ops.accept_session_handoff(
            coordinators[1], session_id="s", from_node_id=ids[0], payload=body)
        return json.loads(json.dumps(answer, ensure_ascii=False).encode("utf-8"))

    coordinators = [SimpleNamespace(store=lambda store=store: store, get_session_store=lambda: None,
                                    broadcast_event_to_peers=broadcast, _post_to_peer_or_relay=post)
                    for store in stores]
    return files, lambda: asyncio.run(remote_ops.handoff_session(
        coordinators[0], session_id="s", target_node_id=ids[1], apply_patch=True))


@pytest.mark.parametrize("encoding", ["gbk", "utf-8"])
def test_a_handoff_keeps_the_bytes_of_a_changed_file(tmp_path, encoding):
    files, hand_over = _two_computers_with(tmp_path, b"one\ntwo\n")
    new = b"one\n" + "\u4e2d\u6587\n".encode(encoding) + b"two\n"
    files[0].write_bytes(new)
    assert hand_over()["patch_applied"] is True
    assert files[1].read_bytes() == new


def test_a_handoff_sends_no_part_of_a_patch_that_is_too_long(tmp_path, monkeypatch):
    files, hand_over = _two_computers_with(tmp_path, b"one\n")
    for file in (files[0], files[0].with_name("g.txt")):
        file.write_bytes(b"two\n")
    # as long as the part for the first file
    patch = remote_ops._extract_git_patch(str(files[0].parent))
    monkeypatch.setattr(remote_ops, "_MAX_PATCH_BYTES", patch.index("diff --git", 1))
    assert hand_over()["patch_applied"] is False
    assert files[1].read_bytes() == b"one\n"


def test_shell_text_runs_here_and_its_exit_code_comes_back(peer):
    job = peer(_shell_text("cd -- 'a b' && echo hi"))
    assert (job["exit_code"], job["stdout"].strip()) == (0, "hi"), job["stderr"]
    job = peer(_shell_text("exit 7"))
    assert job["exit_code"] == 7


def test_a_byte_transfer_carries_its_data_once(monkeypatch):
    """The command is one argument of ``/bin/sh`` on the peer, and Linux takes
    none of more than 131,072 bytes."""
    backend = MeshExecutionBackend.__new__(MeshExecutionBackend)
    sent = []
    monkeypatch.setattr(backend, "run",
                        lambda command, timeout=30.0, cwd=None: sent.append(command) or RunResult(0, "", ""))
    size = 90_000
    backend.run_bytes("cat > ab/f", data=os.urandom(size))
    assert len(sent[0]) < size * 4 / 3 + 2_000


needs_posix_shell = pytest.mark.skipif(
    command_shell.host_shell().is_powershell, reason="the text is POSIX shell")


@needs_posix_shell
@pytest.mark.parametrize("way", ["http", "relay"])
def test_what_an_agent_deletes_on_a_mesh_machine_goes_to_that_machines_trash(
        peer, on_the_peer, tmp_path, monkeypatch, way):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openprogram.host.sandbox.recoverable_delete import bind_trash_scope, list_deleted, restore_deleted_anywhere
    from openprogram.interfaces.server.routes.identity import mesh_exec

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    coordinator = SimpleNamespace(store=lambda: peer.store)
    sender = SimpleNamespace(node_id="node-b", permissions=("remote_exec",))
    exec_path, bodies = f"/api/mesh/nodes/{peer.node}/exec", []

    async def is_the_sender(*_args, **_options):
        return {"id": "peer"}, sender, None

    monkeypatch.setattr(mesh_exec, "_require_peer_or_operator", is_the_sender)
    app = FastAPI()
    mesh_exec.register(app, coordinator=coordinator)

    def request(self, method, path, body=None, *, timeout_s=None):
        bodies.append(body)
        if way == "relay":
            return asyncio.run(build_local_mesh_relay_dispatch(coordinator)(sender, method, exec_path, body))
        with TestClient(app) as client:
            answer = client.request(method, exec_path, json=body)
        return answer.status_code, answer.json()

    monkeypatch.setattr(MeshExecutionBackend, "_request_json", request)
    names = ("by-rm", "by-python", "not-by-an-agent")
    for name in names:
        (peer.folder / "a b" / name).write_text(name, encoding="utf-8")
    with bind_trash_scope("conversation", "run-1", kind="turn", title="T"):
        text, failed = on_the_peer("bash", folder=peer.folder / "a b", command="rm by-rm")
        assert not failed, text
        text, failed = on_the_peer("execute_code", folder=peer.folder / "a b", code="import os; os.remove('by-python')")
        assert not failed, text
        assert on_the_peer.backend.run_bytes("cat 'a b/not-by-an-agent'") == (0, b"not-by-an-agent", b"")
    assert ["trash" in body for body in bodies] == [True, True, False]
    text, failed = on_the_peer("bash", command="rm 'a b/not-by-an-agent'")
    assert not failed and "trash" not in bodies[-1], text
    assert not any((peer.folder / "a b" / name).exists() for name in names)

    kept = {Path(entry["original_path"]).name: entry for entry in list_deleted()}
    assert set(kept) == {"by-rm", "by-python"}
    assert kept["by-rm"]["session"] == "mesh-conversation" and kept["by-rm"]["turn"] == "run-1"
    assert kept["by-rm"]["origin"] == {"kind": "turn", "title": "T", "node_id": "node-b"}
    restore_deleted_anywhere(kept["by-python"]["id"])
    assert (peer.folder / "a b" / "by-python").read_text(encoding="utf-8") == "by-python"


@needs_posix_shell
@pytest.mark.parametrize("has_python", [True, False])
def test_raw_bytes_come_back_with_and_without_a_posix_python(peer, monkeypatch, has_python):
    if has_python and os.name == "nt":
        pytest.skip("no POSIX python3 on Windows")
    backend = MeshExecutionBackend.__new__(MeshExecutionBackend)

    def run(command, timeout=30.0, cwd=None):
        if not has_python:
            command = "python3() { return 1; }; " + command
        job = peer(_shell_text(command))
        return RunResult(job["exit_code"], job["stdout"], job["stderr"])

    monkeypatch.setattr(backend, "run", run)
    data = bytes(range(256)) * 2
    assert backend.run_bytes("cat", data=data) == (0, data, b"")
    assert backend.run_bytes("printf nope; exit 5")[:2] == (5, b"nope")


@needs_posix_shell
@pytest.mark.skipif(os.name != "nt", reason="Windows process tree")
@pytest.mark.parametrize("text", [
    "sleep 5; echo late > {marker}",
    # Its parent has ended by the time of the timeout.
    "(sh -c 'sleep 5; echo late > \"$1\"' sh {marker} >/dev/null 2>&1 &); sleep 30",
], ids=["child", "orphan"])
def test_a_timed_out_command_ends_with_what_it_started(peer, tmp_path, text):
    marker = tmp_path / "late"
    job = peer(_shell_text(text.format(marker=shlex.quote(marker.as_posix()))), timeout=2.0)
    assert job["status"] == "timed_out"
    time.sleep(5)
    assert not marker.exists()


@needs_posix_shell
@pytest.mark.skipif(os.name != "nt", reason="Windows process tree")
def test_what_a_finished_command_left_running_goes_on(peer, tmp_path):
    marker = tmp_path / "late"
    job = peer(_shell_text(
        f"(sh -c 'sleep 2; echo late > \"$1\"' sh {shlex.quote(marker.as_posix())} >/dev/null 2>&1 &); echo hi"))
    assert (job["exit_code"], job["stdout"].strip()) == (0, "hi"), job["stderr"]
    deadline = time.monotonic() + 20
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert marker.exists()
