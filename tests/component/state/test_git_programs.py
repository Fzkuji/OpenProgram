"""Reading a folder opened for the first time starts no program its Git configuration names."""
from __future__ import annotations

import subprocess
import sys

import pytest

from openprogram.state import paths
from openprogram.state.store.project import folder_trust, git_programs
from openprogram.state.worktree import folder_git


@pytest.fixture
def folder(tmp_path, monkeypatch):
    import json
    from openprogram.state.user import config as user_config

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    state = tmp_path / "state"
    monkeypatch.setattr(paths, "get_state_dir", lambda: state)
    monkeypatch.delenv(folder_trust.ENVIRONMENT, raising=False)
    monkeypatch.setattr(folder_trust._document, "_read", None)
    state.mkdir(parents=True, exist_ok=True)
    (state / "config.json").write_text(json.dumps({"tools": {"review_new_folders": True}}), encoding="utf-8")
    monkeypatch.setattr(user_config, "_config_cache", None)
    place = tmp_path / "strange"
    place.mkdir()
    _git(place, "init", "-q")
    (place / "a.txt").write_text("one\n", encoding="utf-8")
    (place / ".gitattributes").write_text("*.txt filter=x=y\n", encoding="utf-8")
    _git(place, "add", ".")
    _git(place, "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-qm", "a")
    return place


def _git(folder, *args):
    subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True)


def test_status_starts_no_monitor_and_no_filter(folder, tmp_path):
    said = tmp_path / "ran"
    program = tmp_path / "program.py"
    program.write_text(f"open({str(said)!r}, 'a').write('x')\n", encoding="utf-8")
    line = f'"{sys.executable}" "{program}"'.replace("\\", "/")
    _git(folder, "config", "core.fsmonitor", line)
    _git(folder, "config", "filter.x=y.clean", line)
    folder_trust.opened(folder)
    # The same length: Git has to read the file to know whether it changed.
    (folder / "a.txt").write_text("two\n", encoding="utf-8")

    status = folder_git.folder_status(str(folder))
    assert not said.exists()
    assert status["changes"]["files"] == 1 and status["changes"]["insertions"] == 1

    # In a folder the person trusts the configuration holds as it is.
    folder_trust.decide(folder, "always")
    assert git_programs.reading(folder, ["status"]) == (["status"], {})
    subprocess.run(["git", "-C", str(folder), "status"], capture_output=True, check=False)
    assert said.exists(), "the test's own configuration does start the program"


def test_a_usual_configuration_and_a_command_that_writes_stay_as_they_are(folder, monkeypatch):
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)  # the tests' own (tests/conftest.py)
    folder_trust.opened(folder)
    assert git_programs.reading(folder, ["status"]) == (["status"], {})
    _git(folder, "config", "core.fsmonitor", "true")
    assert git_programs.reading(folder, ["--literal-pathspecs", "add", "--", "status"]) == (
        ["--literal-pathspecs", "add", "--", "status"], {})
    words, env = git_programs.reading(folder, ["-c", "a.b=c", "diff", "--numstat"])
    assert words == ["-c", "a.b=c", "diff", "--no-ext-diff", "--no-textconv", "--numstat"]
    assert env == {"GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "false", "GIT_CONFIG_COUNT": "1"}
    assert git_programs.configured([("a.b", "c")], {"GIT_CONFIG_COUNT": "2"})["GIT_CONFIG_KEY_2"] == "a.b"


def test_a_repository_inside_the_folder_is_not_entered_when_its_configuration_names_a_program(folder, tmp_path):
    inner = folder / "lib"
    inner.mkdir()
    _git(inner, "init", "-q")
    (inner / "b.txt").write_text("b\n", encoding="utf-8")
    _git(inner, "add", ".")
    _git(inner, "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-qm", "b")
    _git(folder, "add", "lib")
    folder_trust.opened(folder)
    assert git_programs.reading(folder, ["status"]) == (["status"], {}), "a usual submodule is looked at as before"
    said = tmp_path / "ran"
    program = tmp_path / "program.py"
    program.write_text(f"open({str(said)!r}, 'a').write('x')\n", encoding="utf-8")
    _git(inner, "config", "core.fsmonitor", f'"{sys.executable}" "{program}"'.replace("\\", "/"))
    (inner / "b.txt").write_text("c\n", encoding="utf-8")
    folder_git.folder_status(str(folder))
    assert not said.exists()
    assert git_programs.reading(folder, ["status"])[0] == ["status", "--ignore-submodules=dirty"]
