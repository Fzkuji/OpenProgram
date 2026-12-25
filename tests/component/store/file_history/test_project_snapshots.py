"""Snapshots of a project folder around a command, and a rewind that reads them."""
from __future__ import annotations

import asyncio
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from openprogram.runtime.conversation.rewinds.rewind import plan_rewind
from openprogram.state.store.snapshot.checkpoint import helpers
from tests.support.bound_project import bind_project
from tests.unit.dag.test_rewind_modes import Session, store  # noqa: F401
from tests.unit.dag.test_rewind_observed import _rewind, _turn


@pytest.fixture
def project(store, tmp_path, monkeypatch):  # noqa: F811
    """A project folder, and a conversation "s" that belongs to it."""
    folder = tmp_path / "project"
    folder.mkdir()
    Session(store, "s")
    bind_project(monkeypatch, folder)
    return folder.resolve()


def _put(folder, files):
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def _files(folder):
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*")
            if path.is_file() and ".git" not in path.relative_to(folder).parts}


def _command(folder, change):
    before = helpers.prepare_bash_checkpoint(str(folder))
    change()
    return helpers.record_bash_mutations(str(folder), before)


def _started(*command):
    return lambda: subprocess.run(command, check=True, stdin=subprocess.DEVNULL, capture_output=True)


def _rewind_all(user="u1"):
    paths = [row["path"] for row in plan_rewind("s", user)["observed"]]
    return _rewind(user, restore_observed=paths)


def _deleting(folder):
    """How a program of each kind deletes ``folder``, an absolute path written out in full."""
    assert folder.is_absolute() and not set("%$'\"*?") & set(str(folder))
    commands = {"python": [sys.executable, "-c", f"import shutil; shutil.rmtree({str(folder)!r})"]}
    if os.name == "nt":
        commands["powershell"] = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                                  f"Remove-Item -LiteralPath '{folder}' -Recurse -Force"]
        commands["cmd"] = ["cmd", "/d", "/c", "rd", "/s", "/q", str(folder)]
    return commands


@pytest.mark.parametrize("program", ["python", *(["powershell", "cmd"] if os.name == "nt" else [])])
def test_a_folder_of_a_hundred_files_comes_back(store, project, program):  # noqa: F811
    files = {f"data/{n % 7}/file{n}.txt": f"content {n}\r\n".encode() * n for n in range(100)}
    _put(project, {**files, "keep.txt": b"k"})
    command = _deleting(project / "data")[program]
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, _started(*command))
    assert _files(project) == {"keep.txt": b"k"}
    _rewind_all()
    assert _files(project) == {**files, "keep.txt": b"k"}


def test_an_overwritten_file_of_three_megabytes_comes_back(store, project):  # noqa: F811
    content = os.urandom(3 * 1024 * 1024)
    _put(project, {"model.bin": content})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, _started(
            sys.executable, "-c", f"open({str(project / 'model.bin')!r}, 'wb').write(b'overwritten')"))
    assert _files(project) == {"model.bin": b"overwritten"}
    _rewind_all()
    assert _files(project) == {"model.bin": content}


def test_what_the_command_tool_runs_is_covered(store, project):  # noqa: F811
    """The whole way: the tool, a shell in a shell, the records, the plan and the restore."""
    files = {f"data/{n}.bin": os.urandom(700_000 if n == 0 else 500) for n in range(100)}
    _put(project, files)
    target = (project / "data").as_posix()
    _deleting(project / "data")  # Refuses a path a shell would change.
    command = (f"powershell -NoProfile -NonInteractive -Command \"Remove-Item -LiteralPath '{target}' -Recurse -Force\""
               if os.name == "nt" else f"'{sys.executable}' -c \"import shutil; shutil.rmtree('{target}')\"")
    bash = importlib.import_module("openprogram.programs.tools.files.bash.bash").bash
    with _turn(store, "u1", "a1", "ROOT"):
        result = asyncio.run(bash.execute("call", {"command": command, "workdir": str(project)}, None, None))
        assert not result.is_error, result.content
    assert _files(project) == {}
    _rewind_all()
    assert _files(project) == files
