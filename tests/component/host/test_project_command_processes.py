"""The commands of a project as processes: their state, their output, stopping them, and new worktrees."""
from __future__ import annotations

import subprocess
import sys
import time

import pytest

from openprogram.host import project_commands
from openprogram.host.processes import ProcessStore
from openprogram.runtime.execution.run_control import reset_current_session_id, set_current_session_id
from openprogram.state import paths
from openprogram.state.store.project import command_settings


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(command_settings._document, "_read", None)
    (tmp_path / "state").mkdir()
    folder = tmp_path / "project"
    folder.mkdir()
    token = set_current_session_id("commands-session")
    yield folder
    project_commands.leave_folder(str(tmp_path))
    reset_current_session_id(token)


def _python(folder, name, code):
    (folder / f"{name}.py").write_text(code, encoding="utf-8")
    from openprogram.host._platform.command_shell import resolve_shell

    return resolve_shell().program_line([sys.executable, "-I", "-u", f"{name}.py"])


def _button(folder, name, code):
    command_settings.set_button(folder, name, _python(folder, name, code))


def _run_of(folder, name):
    return next(row["run"] for row in project_commands.listed(folder)["commands"] if row["name"] == name)


def test_a_command_passes_and_another_fails_with_its_output_for_the_agent(project):
    _button(project, "good", "print('fine')")
    _button(project, "bad", "print('```'); print('line 3 is wrong'); raise SystemExit(4)")
    assert _run_of(project, "good") is None

    good, bad = project_commands.run(project, "good"), project_commands.run(project, "bad")
    assert project_commands.wait(good["id"], 60)["status"] == "passed"
    ended = project_commands.wait(bad["id"], 60)
    assert (ended["status"], ended["exit_code"]) == ("failed", 4)
    # Another reader, as after a restart, finds the same.
    command_settings._document._read = None
    assert _run_of(project, "bad")["status"] == "failed" and _run_of(project, "good")["status"] == "passed"

    asked = project_commands.question(project, "bad")
    assert "exit code 4" in asked and "line 3 is wrong" in asked and "\n````\n" in asked
    assert "退出码 4" in project_commands.question(project, "bad", chinese=True)
    # No turn is started for it.
    assert ProcessStore().get(bad["id"])["reported"] is True
    # A record that is gone leaves no state behind.
    ProcessStore().remove(bad["id"])
    assert _run_of(project, "bad") is None and project_commands.question(project, "bad") == ""


def test_one_that_runs_is_not_started_twice_and_stops(project):
    _button(project, "serve", "import time\nprint('up')\ntime.sleep(120)")
    first = project_commands.run(project, "serve")
    assert project_commands.run(project, "serve")["id"] == first["id"]
    assert _run_of(project, "serve")["status"] == "running"
    assert project_commands.stop(project, "serve")["status"] == "stopped"
    assert project_commands.stop(project, "nothing") is None
    assert project_commands.run(project, "serve")["id"] != first["id"]


def test_an_unknown_command_and_a_missing_folder(project):
    with pytest.raises(project_commands.NotStarted) as raised:
        project_commands.run(project, "none")
    assert raised.value.code == "not_found"
    command_settings.set_button(project, "gone", "x", below="missing")
    with pytest.raises(project_commands.NotStarted) as raised:
        project_commands.run(project, "gone")
    assert raised.value.code == "folder_missing"


def _git(folder, *args):
    subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b.c", *args], cwd=folder, check=True,
                   capture_output=True)


def test_a_new_worktree_is_prepared_and_can_be_removed_while_it_is(project, tmp_path):
    from openprogram.state.worktree.manager import get_manager

    code = ("import os, pathlib, time\n"
            "pathlib.Path('made.txt').write_text(os.environ['OPENPROGRAM_SOURCE_FOLDER'])\n"
            "print('ready')\ntime.sleep(120)\n")
    command = _python(project, "setup", code)
    _git(project, "init")
    _git(project, "add", ".")
    _git(project, "commit", "-m", "a")
    command_settings.set_folder(project, prepare=command, prepare_new=True)

    tree = get_manager().create_worktree(str(project), label="t", parent_session="commands-session")
    state = project_commands.prepare_new(tree.worktree_path)
    assert state["status"] == "running" and state["name"] == project_commands.PREPARE
    from pathlib import Path

    made, deadline = Path(tree.worktree_path) / "made.txt", time.monotonic() + 60
    while time.monotonic() < deadline and not (made.exists() and made.read_text()):
        time.sleep(0.1)
    assert Path(made.read_text()) == project.resolve()
    shown = project_commands.listed(tree.worktree_path)
    assert shown["worktree"] is True and shown["prepare"]["due"] is False
    assert shown["prepare"]["run"]["id"] == state["id"]

    get_manager().discard_worktree(tree.id, force=True)
    assert not Path(tree.worktree_path).exists()
    assert ProcessStore().get(state["id"])["status"] == "stopped"
    assert command_settings.runs(tree.worktree_path) == {}


def test_a_failed_preparation_leaves_the_worktree_usable(project):
    command_settings.set_folder(project, prepare=_python(project, "setup", "raise SystemExit(2)"), prepare_new=True)
    state = project_commands.prepare_new(project)
    assert project_commands.wait(state["id"], 60)["status"] == "failed"
    prepare = project_commands.listed(project)["prepare"]
    assert prepare["run"]["exit_code"] == 2 and prepare["due"] is True
    assert project.is_dir()
