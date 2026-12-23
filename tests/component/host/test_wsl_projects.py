"""A project in a WSL distribution: its commands, files, search and Git run there.

``wsl.exe`` is a stand-in (``fake_wsl.py``) that runs what follows ``--exec``
with this computer's POSIX shell, so the commands really run while the
boundary is the command line of ``wsl.exe``. No distribution is started.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from openprogram.host import machines
from openprogram.host._platform import environment
from openprogram.host.backend import backend_for, wsl
from openprogram.host.machines import MachineError, here, kinds, shells, status
from openprogram.state.store.project import project_store as projects

DISTRO = "Ubuntu-24.04"


def _shell_folder() -> str | None:
    if os.name != "nt":
        found = shutil.which("sh")
        return str(Path(found).parent) if found else None
    from openprogram.host._platform.command_shell import host_shell
    profile = host_shell()
    return str(Path(profile.path).parent) if profile.kind == "git-bash" else None


pytestmark = pytest.mark.skipif(_shell_folder() is None, reason="needs a POSIX shell")


class Wsl:
    def __init__(self, root: Path) -> None:
        self.home = root / "linux-home"
        self.home.mkdir()
        self.running = True

    def client(self) -> list[str]:
        return [sys.executable, str(Path(__file__).with_name("fake_wsl.py")), str(self.home),
                "1" if self.running else "0", str(_shell_folder())]

    def calls(self) -> list[dict]:
        path = self.home.parent / "calls.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


@pytest.fixture
def distribution(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")
    os.chmod(config, 0o600)
    monkeypatch.setattr("openprogram.state.paths.get_config_path", lambda: config)
    monkeypatch.setattr("openprogram.state.user.config.get_config_path", lambda: config)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(machines, "_remove_instances_later", lambda machine_id: None)
    monkeypatch.setattr(here, "own_names", lambda: {"studio"})
    monkeypatch.setattr(here, "_resolve", lambda name: set())
    monkeypatch.setattr(status, "_check", lambda machine: None)
    monkeypatch.setitem(kinds._kinds, "wsl", shells.WSL)
    status.forget()
    fake = Wsl(tmp_path)
    monkeypatch.setattr(wsl, "client", fake.client)
    monkeypatch.setattr(wsl, "distributions", lambda: [DISTRO, "Debian"])
    app = fake.home / "app"
    (app / "src").mkdir(parents=True)
    (app / "README.md").write_bytes("hello 世界\n".encode())
    (app / "src" / "main.py").write_bytes(b"print(1)\n")
    machines.save_machine({"id": "ubuntu", "name": "Ubuntu", "connection": {"kind": "wsl", "distro": DISTRO}})
    yield fake
    status.forget()


def test_a_distribution_is_a_machine(distribution):
    machine = machines.get_machine("ubuntu")
    assert machines.usable_as_environment(machine) and machine.remote_files
    assert machine.describe() == f"WSL distribution {DISTRO}"
    assert shells.wsl_distributions_to_add() == ["Debian"]
    with pytest.raises(MachineError, match="no distribution named 'Arch'; installed: Ubuntu-24.04, Debian"):
        machines.save_machine({"id": "arch", "connection": {"kind": "wsl", "distro": "Arch"}})
    with pytest.raises(MachineError):
        machines.save_machine({"id": "bad", "connection": {"kind": "wsl", "distro": "--shutdown"}})


def test_commands_run_in_the_distribution(distribution):
    backend = backend_for(machines.get_machine("ubuntu"))
    result = backend.run("pwd; printf '%s' '$HOME \"quoted\" 世界'; exit 7", timeout=60)
    first, rest = result.stdout.split("\n", 1)
    assert (result.exit_code, rest) == (7, '$HOME "quoted" 世界')
    assert first.endswith("/linux-home")
    call = distribution.calls()[-1]
    assert call["args"][:4] == ["--distribution", DISTRO, "--exec", "sh"] and call["utf8"] == "1"
    # A command too long for a Windows command line arrives whole, and the folder is where it starts.
    folder = first + "/app"
    result = backend.run(f": {'x' * 9000}\ncat README.md", timeout=60, cwd=folder)
    assert result.stdout == "hello 世界\n", result.stderr
    # Nothing runs where the folder is missing.
    result = backend.run("echo ran", timeout=60, cwd=first + "/missing")
    assert result.exit_code != 0 and "ran" not in result.stdout


def test_a_background_command_streams(distribution):
    backend = backend_for(machines.get_machine("ubuntu"))
    process = backend.spawn(f": {'x' * 9000}\nread line; echo \"got $line\"")
    out, _ = process.communicate("input\n", timeout=60)
    assert out.strip() == "got input"
    spec = backend.spawn_spec("true")
    assert json.dumps(spec) and spec["env"]["WSL_UTF8"] == "1"


def test_a_distribution_that_is_gone_is_named(distribution, monkeypatch):
    backend = backend_for(machines.get_machine("ubuntu"))
    before = len(distribution.calls())
    monkeypatch.setattr(wsl, "distributions", lambda: ["Debian"])
    result = backend.run("true", timeout=5)
    assert result.exit_code == 255 and "no distribution named 'Ubuntu-24.04'" in result.stderr
    with pytest.raises(RuntimeError, match="no distribution"):
        backend.spawn_spec("true")
    # wsl.exe is not started for it: without a distribution it can wait for its setup.
    assert len(distribution.calls()) == before
    if os.name == "nt":
        debian = wsl.WslBackend("Debian")  # registered, but wsl.exe does not know it
        code, _, err = debian.run_bytes("true")
        assert code == 255 and err.decode() == "There is no distribution with the supplied name."


def test_a_check_leaves_a_stopped_distribution_stopped(distribution):
    machine = machines.get_machine("ubuntu")
    distribution.running = False
    assert shells._check_wsl(machine) == (True, "Installed; starts when it is used")
    assert [call["args"][0] for call in distribution.calls()] == ["--list"]
    distribution.running = True
    ok, message = shells._check_wsl(machine)
    assert ok and message.endswith("/linux-home")
    assert machines.get_machine("ubuntu").system == "linux"


def test_a_project_in_the_distribution(distribution):
    from openprogram.host.machines.remote import list_folders
    from openprogram.interfaces.server.websocket_actions.files import remote

    folder, names = list_folders(machines.get_machine("ubuntu"), "")
    assert names == ["app"]
    project = projects.resolve_project("app", machine_id="ubuntu")
    assert project.path == f"{folder}/app" and "\\" not in project.path
    assert not projects.folder_is_here(project)
    target = remote.target(project.id)
    assert remote.read_file(target, "README.md")["content"] == "hello 世界\n"
    revision = remote.read_file(target, "README.md")["revision"]
    assert remote.write_file(target, "README.md", "line\n", revision)["ok"]
    assert (distribution.home / "app" / "README.md").read_bytes() == b"line\n"
    rows, _ = remote.search(target, "", 100)
    assert sorted(row[3] for row in rows) == ["README.md", "src", "src/main.py"]


def test_the_file_tools_work_there(distribution):
    from openprogram.host.machines.remote import RemoteFS
    from openprogram.programs.tools.files import _remote
    from openprogram.state.worktree.context import reset_worktree, set_worktree

    fs = RemoteFS(machines.get_machine("ubuntu"))
    project = projects.resolve_project("app", machine_id="ubuntu")
    token = set_worktree(project.path)
    try:
        # The stand-in may find this computer's own rg, which writes backslashes on Windows.
        assert "src/main.py:1:print(1)" in _remote.grep(fs, "print", None, None, "content", False).replace("\\", "/")
        assert f"{project.path}/src/main.py" in _remote.glob(fs, "**/*.py", None)
        _remote.read(fs, "src/main.py", 1, 100)
        assert _remote.edit(fs, "src/main.py", "print(1)", "print(2)", False).startswith("Edited ubuntu:")
        assert (distribution.home / "app" / "src" / "main.py").read_bytes() == b"print(2)\n"
    finally:
        reset_worktree(token)


def _git(folder: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=T", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


def test_git_of_the_distribution_reads_its_folder(distribution):
    from openprogram.host.machines.remote import RemoteFS
    from openprogram.state.worktree import folder_git

    app = distribution.home / "app"
    _git(app, "init", "-q", "-b", "main")
    _git(app, "config", "core.autocrlf", "false")
    _git(app, "add", ".")
    _git(app, "commit", "-q", "-m", "init")
    _git(app, "branch", "feature")
    (app / "README.md").write_bytes(b"one\ntwo\n")
    (app / "new file.txt").write_bytes(b"a\nb\nc")
    fs = RemoteFS(machines.get_machine("ubuntu"))
    path = projects.resolve_project("app", machine_id="ubuntu").path
    with folder_git.on_machine(fs.run):
        read = folder_git.folder_status(path, include_branches=True)
        assert (read["is_repo"], read["remote"], read["branch"], read["repo_name"]) == (True, True, "main", "app")
        assert (read["changes"]["files"], read["changes"]["insertions"], read["changes"]["deletions"]) == (2, 5, 1)
        assert sorted(read["branches"]) == ["feature", "main"] and "worktrees" not in read
        assert folder_git.switch_branch(path, "feature")["branch"] == "feature"
        assert folder_git.folder_status(path.removesuffix("/app"))["is_repo"] is False
        with pytest.raises(folder_git.FolderGitError, match="only for folders on this computer"):
            folder_git.create_worktree(path, "other")
        with pytest.raises(folder_git.FolderGitError, match="only for folders on this computer"):
            folder_git.create_pull_request(path)


def test_an_unreachable_machine_is_not_a_folder_without_a_repository():
    from openprogram.state.worktree import folder_git

    def down(command, data, timeout):
        raise ConnectionError("no")

    with folder_git.on_machine(down):
        read = folder_git.folder_status("/home/me/app")
    assert read["is_repo"] is True and read["error"]


@pytest.mark.parametrize("given, expected", [
    ("\\\\wsl.localhost\\Ubuntu\\home\\me\\app", "/home/me/app"),
    ("//wsl$/Ubuntu/home/me", "/home/me"),
    ("\\\\wsl.localhost\\Ubuntu", "/"),
    ("C:\\work\\a b", "/mnt/c/work/a b"),
    ("/home/me", None),
    ("\\\\server\\share\\x", None),
    ("app", None),
])
def test_a_windows_spelling_of_a_linux_folder(given, expected):
    assert environment.windows_path_in_wsl(given) == expected


def test_the_websocket_reads_git_on_the_machine(distribution):
    import asyncio
    from openprogram.interfaces.server.websocket_actions import folder_git as actions

    app = distribution.home / "app"
    _git(app, "init", "-q", "-b", "main")
    path = projects.resolve_project("app", machine_id="ubuntu").path

    class _WS:
        frames: list[dict] = []

        async def send_text(self, text):
            self.frames.append(json.loads(text))

    ws = _WS()
    asyncio.run(actions.handle_git_folder_status(
        ws, {"action": "git_folder_status", "path": path, "machine_id": "ubuntu", "request_id": "r"}))
    data = ws.frames[-1]["data"]
    assert data["path"] == path and data["status"]["branch"] == "main" and data["status"]["remote"] is True
