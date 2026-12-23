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


def test_the_file_viewer_and_a_drop_use_the_folder_there(distribution, monkeypatch):
    """What the Files panel opens, saves and refuses for a folder that is not on this computer."""
    import hashlib

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openprogram.interfaces.server.routes.files import documents, file_search, upload
    from openprogram.interfaces.server.websocket_actions.files import _resolve, remote

    monkeypatch.setattr(file_search, "_default_root", lambda: distribution.home)
    app = FastAPI()
    for routes in (documents, file_search, upload):
        routes.register(app)
    client = TestClient(app)
    project = projects.resolve_project("app", machine_id="ubuntu")
    asked = {"project_id": project.id, "path": "README.md"}
    file = distribution.home / "app" / "README.md"

    read = client.get("/api/documents/content", params=asked)
    assert read.content == "hello 世界\n".encode()
    assert read.headers["x-document-revision"] == hashlib.sha256(read.content).hexdigest()
    stat = client.get("/api/documents/stat", params=asked).json()
    assert stat == {"version": read.headers["x-document-version"]}
    assert client.get("/api/documents/history", params=asked).json()["entries"] == []

    def save(raw: bytes, baseline: str):
        return client.put("/api/documents/content", params=asked, content=raw, headers={
            "x-baseline-revision": baseline, "idempotency-key": "k", "x-editor-id": "e"})

    saved = save(b"changed\r\n", read.headers["x-document-revision"])
    assert (saved.status_code, saved.json()["status"]) == (200, "committed")
    assert file.read_bytes() == b"changed\r\n"
    assert save(b"changed\r\n", read.headers["x-document-revision"]).status_code == 200  # the same save sent again
    assert save(b"other", read.headers["x-document-revision"]).status_code == 409
    assert file.read_bytes() == b"changed\r\n"
    for path, status in (("missing.md", 404), ("src", 400), ("../x", 400)):
        assert client.get("/api/documents/content", params={**asked, "path": path}).status_code == status

    raw = remote.raw_response(remote.target(project.id), "README.md")
    assert raw.body == b"changed\r\n" and raw.headers["content-security-policy"] == "sandbox"
    # An @ mention names the file by its path there.
    assert client.get("/api/file-resolve", params=asked).json()["path"] == f"{project.path}/README.md"
    # Nothing takes a path of the distribution for one of this computer.
    target, error = _resolve(project.id, "README.md")
    assert target is None and "another machine" in error
    dropped = client.post("/api/files/upload", params={**asked, "path": "new/dropped.txt"}, content=b"x")
    assert dropped.status_code == 409 and not (distribution.home / "app" / "new").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows spellings of a Linux path")
def test_a_file_named_the_windows_way_is_read_there(distribution):
    from openprogram.host.machines.remote import RemoteFS
    from openprogram.programs.tools.files import _remote

    fs = RemoteFS(machines.get_machine("ubuntu"))
    assert _remote.resolve_remote("C:\\Users\\me\\a b.png", fs) == ("/mnt/c/Users/me/a b.png", None)
    path = projects.resolve_project("app", machine_id="ubuntu").path.replace("/", "\\")
    assert "hello 世界" in _remote.read(fs, f"\\\\wsl.localhost\\{DISTRO}{path}\\README.md", 1, 10)


def test_an_image_is_edited_in_the_distribution(distribution, monkeypatch):
    import base64

    from openprogram.host.machines import remote as host_remote
    from openprogram.programs.tools.web.image_generate import image_generate as tool
    from openprogram.programs.tools.web.image_generate.registry import GeneratedImage
    from openprogram.state.worktree.context import reset_worktree, set_worktree

    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aK1UAAAAASUVORK5CYII=")
    app = distribution.home / "app"
    (app / "my 图.png").write_bytes(png)
    sent = []

    class Backend:
        name = "connected"

        def edit(self, prompt, pictures, **_kw):
            sent.extend(pictures)
            return [GeneratedImage(data=png, extras={"model": "m"})]

    monkeypatch.setattr(tool.registry, "get", lambda _name: Backend())
    monkeypatch.setattr(host_remote, "remote_fs", lambda: host_remote.RemoteFS(machines.get_machine("ubuntu")))
    project = projects.resolve_project("app", machine_id="ubuntu")
    token = set_worktree(project.path)
    try:
        result = tool._execute_result(prompt="blue", image_paths=["my 图.png"])
    finally:
        reset_worktree(token)
    assert not result.is_error, result.text
    assert (sent[0]["data"], sent[0]["filename"]) == (png, "my 图.png")
    [saved] = (app / "generated_images").iterdir()
    assert saved.read_bytes() == png and f"- {project.path}/generated_images/{saved.name}" in result.text
