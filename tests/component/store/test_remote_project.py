"""A project is a folder on one machine.

A folder on an SSH host is checked, listed and changed on that host through
its shell; nothing looks for it on this computer's disk. Here the "host" is
a shell on this computer in its own folder, so the commands really run.
"""
from __future__ import annotations

import json
import os
import posixpath
import shutil
import subprocess

import pytest

from openprogram.host import machines
from openprogram.host.backend.base import long_command
from openprogram.host.machines import here, status
from openprogram.state.store.project import project_store as projects
from tests.component.host.machine_stand_in import shell_folder


def _there(path) -> str:
    """How the shell names a folder of this computer: Git Bash writes ``C:\\x`` as ``/c/x``."""
    drive, rest = os.path.splitdrive(os.path.realpath(path))
    return f"/{drive[0].lower()}{rest}".replace("\\", "/") if drive else rest


def _here(path: str) -> str:
    """The folder ``path`` of the shell, as this computer names it."""
    return f"{path[1].upper()}:{path[2:]}" if os.name == "nt" else path


class _ShellHere:
    """An SSH host's backend that runs each command in a local shell, with its own home."""

    def __init__(self, home):
        self.home = str(home)
        self.commands: list[str] = []
        self.down = False

    def run_bytes(self, command, *, data=None, timeout=60.0):
        self.commands.append(command)
        if self.down:
            return 255, b"", b"ssh: connect to host devbox port 22: Connection refused"
        programs = os.pathsep.join([str(shell_folder()), os.environ.get("PATH", "")])
        argv, script = long_command([str(shutil.which("bash", path=programs)), "-c", command])
        proc = subprocess.run(argv, input=(script or b"") + (data or b""), capture_output=True,
                              timeout=timeout, cwd=self.home, env={**os.environ, "HOME": _there(self.home), "PATH": programs})
        return proc.returncode, proc.stdout, proc.stderr


@pytest.fixture
def host(tmp_path, monkeypatch):
    if shell_folder() is None:
        pytest.skip("needs a POSIX shell")
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")
    os.chmod(config, 0o600)
    monkeypatch.setattr("openprogram.state.paths.get_config_path", lambda: config)
    monkeypatch.setattr("openprogram.state.user.config.get_config_path", lambda: config)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(here, "own_names", lambda: {"studio"})
    monkeypatch.setattr(here, "_resolve", lambda name: set())
    monkeypatch.setattr(machines, "_remove_instances_later", lambda machine_id: None)
    monkeypatch.setattr(status, "_check", lambda machine: None)
    status.forget()
    home = tmp_path / "devbox-home"
    (home / "app" / "src").mkdir(parents=True)
    (home / "app" / "README.md").write_bytes(b"hello\n")
    (home / "app" / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
    backend = _ShellHere(home)
    monkeypatch.setattr("openprogram.host.backend.backend_for", lambda machine: backend)
    machines.save_machine({"id": "devbox", "name": "Dev box",
                           "connection": {"kind": "ssh", "target": "me@devbox", "workdir": _there(home)}})
    yield backend
    status.forget()


def test_a_folder_on_a_host_is_a_project_there(host):
    project = projects.resolve_project("app", machine_id="devbox")
    folder = _there(os.path.join(host.home, "app"))
    assert (project.machine_id, project.path, project.name) == ("devbox", folder, "app")
    assert not projects.folder_is_here(project)
    assert machines.resolve_for_project(project).id == "devbox"
    # Opening it again is the same project; a missing folder is refused.
    assert projects.resolve_project(folder, machine_id="devbox").id == project.id
    with pytest.raises(projects.ProjectStoreError, match="not a folder on Dev box"):
        projects.resolve_project("nowhere", machine_id="devbox")
    # Local-only features say no instead of reaching for this computer's disk.
    with pytest.raises(ValueError, match="folders on this computer"):
        projects.create_project_worktree(project.id, "/tmp/feature", "feature")


def test_a_host_that_cannot_be_reached_is_named(host):
    host.down = True
    with pytest.raises(projects.ProjectStoreError, match="cannot be reached"):
        projects.resolve_project("app", machine_id="devbox")
    assert status.state_of(machines.get_machine("devbox"), refresh=False)["state"] == "error"


def test_a_machine_that_is_off_or_unknown_takes_no_project(host):
    with pytest.raises(projects.ProjectStoreError, match="unknown machine"):
        projects.resolve_project("app", machine_id="ghost")
    machines.set_enabled("devbox", False)
    with pytest.raises(projects.ProjectStoreError, match="switched off"):
        projects.resolve_project("app", machine_id="devbox")


def test_a_local_folder_is_one_project_whatever_machine_runs_it(host, tmp_path):
    machines.save_machine({"id": "box", "connection": {"kind": "docker"}})
    folder = tmp_path / "work"
    folder.mkdir()
    project = projects.resolve_project(folder, machine_id="box")
    assert project.machine_id == "box" and projects.folder_is_here(project)
    with pytest.raises(projects.ProjectStoreError):
        projects.resolve_project(folder)


def test_browsing_a_hosts_folders(host):
    from openprogram.host.machines.remote import list_folders
    folder, names = list_folders(machines.get_machine("devbox"), "")
    assert folder == _there(host.home) and names == ["app"]
    assert list_folders(machines.get_machine("devbox"), "missing") == (None, [])


def test_the_files_panel_reads_and_changes_the_folder_on_the_host(host):
    from openprogram.interfaces.server.websocket_actions.files import remote
    project = projects.resolve_project("app", machine_id="devbox")
    target = remote.target(project.id)
    assert target is not None

    entries, _ = remote.directory(target, "")
    assert [(row["name"], row["type"]) for row in entries] == [("src", "dir"), ("README.md", "file")]
    rows, _ = remote.search(target, "", 100)
    assert sorted(row[3] for row in rows) == ["README.md", "src", "src/main.py"]

    read = remote.read_file(target, "README.md")
    assert read["content"] == "hello\n"
    assert remote.write_file(target, "README.md", "changed\n", "stale")["conflict"] is True
    assert remote.write_file(target, "README.md", "changed\n", read["revision"])["ok"]
    assert remote.read_file(target, "README.md")["content"] == "changed\n"

    assert remote.create_entry(target, "docs", "dir") == {"ok": True}
    assert "already exists" in remote.create_entry(target, "docs", "dir")["error"]
    assert remote.rename_entry(target, "README.md", "docs/README.md") == {"ok": True}
    assert remote.copy_entry(target, "src", "lib") == {"ok": True}
    assert remote.delete_entry(target, "lib") == {"ok": True}
    assert remote.read_file(target, "../outside")["error"] == "path escapes project root"
    assert remote.delete_entry(target, "")["error"] == "refusing to delete project root"
    entries, _ = remote.directory(target, "")
    assert [row["name"] for row in entries] == ["docs", "src"]
    # A deleted entry waits in the host's own trash, recorded like any other deletion there.
    files = os.path.join(host.home, ".openprogram", "trash", "files")
    [project_trash] = os.listdir(files)
    with open(os.path.join(files, project_trash, "manifest.jsonl"), encoding="utf-8") as manifest:
        [entry] = [json.loads(line) for line in manifest]
    assert entry["original_path"] == posixpath.join(_there(host.home), "app", "lib")
    assert entry["kind"] == "directory"
    assert os.listdir(_here(entry["trash_path"])) == ["main.py"]


def test_a_folder_on_the_host_does_not_go_into_itself(tmp_path):
    from types import SimpleNamespace

    from openprogram.host._platform.command_shell import host_shell
    from openprogram.interfaces.server.websocket_actions.files import remote

    profile = host_shell()
    if profile.is_powershell:
        pytest.skip("needs a POSIX shell")

    def shell(command, timeout):
        done = subprocess.run([profile.path, "-c", command], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=timeout, cwd=tmp_path)
        return done.returncode, done.stdout, done.stderr

    source = tmp_path / "app" / "src"
    (source / "deep").mkdir(parents=True)
    (source / "main.py").write_text("print(1)", encoding="utf-8")
    (tmp_path / "app" / "src-other").mkdir()
    target = remote.Remote(SimpleNamespace(path="app"), SimpleNamespace(shell=shell))
    for change in (remote.copy_entry, remote.rename_entry):
        for destination in ("src/src", "src/deep/src"):
            assert change(target, "src", destination)["error"] == \
                "invalid destination: a folder cannot go into itself"
    assert sorted(os.listdir(source)) == ["deep", "main.py"] and os.listdir(source / "deep") == []
    # A folder whose name only begins the same is another folder, and a file goes anywhere.
    assert remote.copy_entry(target, "src", "src-other/src") == {"ok": True}
    assert remote.copy_entry(target, "src/main.py", "src/deep/main.py") == {"ok": True}
    assert sorted(os.listdir(tmp_path / "app" / "src-other" / "src")) == ["deep", "main.py"]


def test_a_local_project_never_goes_through_a_shell(host, tmp_path):
    from openprogram.interfaces.server.websocket_actions.files import remote
    folder = tmp_path / "here"
    folder.mkdir()
    project = projects.resolve_project(folder)
    assert remote.target(project.id) is None
    assert host.commands == []
