"""A conversation on another machine: its attachments are read from this computer, and a loaded skill's files are copied there."""
from __future__ import annotations

import importlib
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from openprogram.host import machines
from openprogram.programs.tools.files import _remote
from openprogram.programs.tools.runtime import _skill_files
from openprogram.state import attachments

FIXTURES = Path(__file__).resolve().parents[3] / "e2e" / "web" / "files" / "fixtures"
SH = shutil.which("sh")


def tool(name):
    return importlib.import_module(f"openprogram.programs.tools.files.{name}").execute


class There:
    """Another machine's files, by their path."""

    label = "lab"
    machine = SimpleNamespace(id="lab", method="ssh")

    def __init__(self):
        self.files: dict[str, bytes] = {}

    def stat(self, path):
        return SimpleNamespace(exists=path in self.files, is_dir=False)

    def read_bytes(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def write_bytes(self, path, data, **_checked):
        self.files[path] = data


@pytest.fixture
def there(tmp_path, monkeypatch):
    fs = There()
    conversation = tmp_path / "conversations" / "c"
    (conversation / "files").mkdir(parents=True)
    fs.kept = conversation / "files" / "old.doc"
    fs.kept.write_bytes((FIXTURES / "office-legacy.doc").read_bytes())
    monkeypatch.setattr(_remote, "remote_target", lambda: fs)
    monkeypatch.setattr(attachments, "_session_repo_candidates", lambda session: [conversation] if session == "c" else [])
    monkeypatch.setattr("openprogram.runtime.execution.run_control.get_current_session_id", lambda: "c")
    return fs


def test_an_attachment_is_read_from_this_computer(there):
    assert "Legacy document fixture" in tool("read")(str(there.kept))
    outside = there.kept.parents[1] / "record.db"
    outside.write_text("not for reading", encoding="utf-8")
    assert "not for reading" not in str(tool("read")(str(outside))), "only the conversation's files/, not what lies beside them"


def test_an_attachment_and_a_file_made_there_are_published_there(there):
    write = tool("write")
    assert write("/srv/in.doc", source_path=str(there.kept)).startswith("Wrote ") and there.files["/srv/in.doc"] == there.kept.read_bytes()
    there.files["/tmp/made.docx"] = b"\0new"
    assert write("/srv/out.docx", source_path="/tmp/made.docx") == "Wrote 4 bytes to lab:/srv/out.docx"
    there.files["/srv/theirs.docx"] = b"theirs"
    assert "read /srv/theirs.docx" in write("/srv/theirs.docx", source_path="/tmp/made.docx").replace("lab:", "")
    assert there.files["/srv/theirs.docx"] == b"theirs"
    assert "staged file" in write("/srv/out.docx", source_path="/tmp/missing.docx")


class Shell:
    """The machine's shell, here one of this computer with a home of its own."""

    def __init__(self, home: Path):
        self.home, self.calls = home, []

    def run_bytes(self, command, *, data=None, timeout=0):
        self.calls.append(data)
        done = subprocess.run([SH, "-c", command], input=data or b"", capture_output=True, timeout=60,
                              env={**os.environ, "HOME": self.home.as_posix(), "XDG_CACHE_HOME": ""})
        return done.returncode, done.stdout, done.stderr


@pytest.mark.skipif(SH is None, reason="needs a POSIX shell")
def test_a_skills_files_are_copied_once_for_each_version(tmp_path, monkeypatch):
    skill = tmp_path / "skill"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("steps", encoding="utf-8")
    (skill / "scripts" / "a b.py").write_text("print(1)\n", encoding="utf-8")
    (skill / ".secret").write_text("x", encoding="utf-8")
    files = [".secret", "scripts/a b.py"]
    shell = Shell(tmp_path / "home")
    machine = SimpleNamespace(id="lab", remote_shell=True)
    monkeypatch.setattr(machines, "current_environment", lambda: machine)
    monkeypatch.setattr(machines, "get_active_backend", lambda: shell)

    folder, note = _skill_files.directory("tools/office", str(skill), files)
    copied = tmp_path / "home" / ".cache" / "openprogram" / "skills" / folder.rpartition("/")[2]
    assert folder.startswith("/") or os.name == "nt"
    assert (copied / "scripts" / "a b.py").read_text(encoding="utf-8") == "print(1)\n" and (copied / "SKILL.md").is_file()
    assert not (copied / ".secret").exists() and "copied to machine lab" in note
    assert [data is not None for data in shell.calls] == [False, True]
    assert _skill_files.directory("tools/office", str(skill), files)[0] == folder and len(shell.calls) == 3, "nothing is sent again"
    (skill / "scripts" / "a b.py").write_text("print(2)\n", encoding="utf-8")
    assert _skill_files.directory("tools/office", str(skill), files)[0] != folder


def test_a_machine_that_cannot_take_the_files_is_named_and_this_computer_needs_no_copy(tmp_path, monkeypatch):
    (tmp_path / "SKILL.md").write_text("steps", encoding="utf-8")
    (tmp_path / "a.py").write_text("x", encoding="utf-8")
    machine = SimpleNamespace(id="lab", remote_shell=True)
    monkeypatch.setattr(machines, "current_environment", lambda: machine)
    monkeypatch.setattr(machines, "get_active_backend", lambda: SimpleNamespace(run_bytes=lambda *_a, **_k: (255, b"", b"no route to host")))
    folder, note = _skill_files.directory("x", str(tmp_path), ["a.py"])
    assert folder == str(tmp_path) and "could not be copied to machine lab: no route to host" in note
    machine.remote_shell = False
    assert _skill_files.directory("x", str(tmp_path), ["a.py"]) == (str(tmp_path), "")


@pytest.mark.skipif(SH is None, reason="needs a POSIX shell")
def test_a_container_takes_the_files_as_text(tmp_path, monkeypatch):
    (tmp_path / "SKILL.md").write_text("steps", encoding="utf-8")
    (tmp_path / "a.py").write_text("x\n", encoding="utf-8")
    env = {**os.environ, "HOME": (tmp_path / "home").as_posix(), "XDG_CACHE_HOME": ""}

    def run(command, timeout):
        done = subprocess.run([SH, "-c", command], capture_output=True, text=True, timeout=60, env=env)
        return SimpleNamespace(exit_code=done.returncode, stdout=done.stdout, stderr=done.stderr)

    container = SimpleNamespace(run=run, spawn=lambda command: subprocess.Popen(
        [SH, "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env))
    monkeypatch.setattr(machines, "current_environment", lambda: SimpleNamespace(id="box", remote_shell=True))
    monkeypatch.setattr(machines, "get_active_backend", lambda: container)
    folder, note = _skill_files.directory("x", str(tmp_path), ["a.py"])
    assert "copied to machine box" in note
    assert (tmp_path / "home" / ".cache" / "openprogram" / "skills" / folder.rpartition("/")[2] / "a.py").read_text() == "x\n"


def test_a_file_attached_by_its_path_is_kept_for_a_conversation_on_another_machine(tmp_path, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.chat import attachments as chat
    from openprogram.runtime.conversation.session_settings import workdir
    from openprogram.state.messages.attachment_markers import find_markers, format_marker

    kept = tmp_path / "kept.docx"
    machine = SimpleNamespace(remote_files=True, method="ssh")
    monkeypatch.setattr(machines, "resolve_for_session", lambda _session: machine)
    monkeypatch.setattr(workdir, "remote_project_folder", lambda _session: tmp_path.as_posix() + "/project")
    monkeypatch.setattr(attachments, "kept_file", lambda _path, _session: None)
    monkeypatch.setattr(chat, "_keep", lambda _session, raw, name, media_type=None: kept if (raw, name) == (b"here", "a b.docx") else 1 / 0)
    local = tmp_path / "a b.docx"
    local.write_bytes(b"here")
    (tmp_path / "project").mkdir()
    theirs = tmp_path / "project" / "x.docx"
    theirs.write_bytes(b"of the same path here")
    text = f"read {format_marker(local.name, local, 4)} and {format_marker('x.docx', theirs.as_posix(), 4)} and {format_marker('y.docx', '/srv/y.docx', 4)}"
    paths = [path for _marker, _name, path in find_markers(chat.files_of_this_computer("c", text))]
    assert paths == [str(kept), theirs.as_posix(), "/srv/y.docx"]
    machine.remote_files = False
    assert chat.files_of_this_computer("c", text) == text
