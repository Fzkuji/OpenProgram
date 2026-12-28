"""Which commands a project offers, and what a person makes of them."""
from __future__ import annotations

import json
import os

import pytest

from openprogram.host import project_commands, web_preview
from openprogram.state import paths
from openprogram.state.store.project import command_settings


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")


@pytest.fixture(autouse=True)
def place(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(command_settings._document, "_read", None)
    monkeypatch.setattr(web_preview, "_shell_is_powershell", lambda: False)
    monkeypatch.setattr(project_commands, "_have", lambda _program: True)


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    return folder


def _names(folder):
    return [(item.name, item.kind, item.command) for item in project_commands.commands(folder)]


def test_an_empty_folder_offers_nothing(project):
    shown = project_commands.listed(project)
    assert shown["commands"] == [] and shown["prepare"] is None and shown["worktree"] is False
    assert not (paths.get_state_dir() / command_settings.FILE).exists()


def test_scripts_of_the_usual_names_stand_by_what_they_are_for(project):
    write(project / "package.json", {"scripts": {
        "build": "tsc", "test:unit": "vitest", "dev": "vite", "postinstall": "x", "release": "y", "lint": "eslint"}})
    (project / "pnpm-lock.yaml").touch()
    assert _names(project) == [("dev", "start", "pnpm run dev"), ("test:unit", "test", "pnpm run test:unit"),
                               ("build", "build", "pnpm run build"), ("lint", "check", "pnpm run lint")]


def test_a_script_comes_before_what_a_tool_runs_by_default(project):
    write(project / "package.json", {"scripts": {"test": "x"}})
    write(project / "Cargo.toml", "[package]\n")
    write(project / "Makefile", "VERSION := 1\ntest:\n\tcargo test\ninstall:\n\tx\nbuild: test\n\ty\n")
    rows = {item.name: (item.command, item.source) for item in project_commands.offered(project)}
    assert rows == {"test": ("npm run test", "package.json"), "build": ("make build", "Makefile")}


def test_the_packages_of_a_folder_without_commands(project):
    write(project / "server/go.mod", "module x\n")
    [first, second] = project_commands.offered(project)
    assert (first.name, second.name) == ("server: test", "server: build")
    assert first.folder == str(project / "server")


def test_a_command_of_the_person_replaces_and_hides_the_offered_ones(project):
    write(project / "package.json", {"scripts": {"test": "x", "build": "y"}})
    command_settings.set_button(project, "Deploy", "make deploy", below="ops")
    command_settings.set_button(project, "test", "npm run test -- --watch=false", replaces="test")
    command_settings.remove_button(project, "build")
    rows = project_commands.listed(project)
    assert [(row["name"], row["own"]) for row in rows["commands"]] == [("Deploy", True), ("test", True)]
    assert rows["commands"][0]["folder"] == str(project / "ops")
    assert rows["hidden"] == ["build"]
    command_settings.set_folder(project, hidden=[])
    command_settings.remove_button(project, "test")
    assert _names(project)[1:] == [("test", "test", "npm run test"), ("build", "build", "npm run build")]


@pytest.mark.parametrize("name, command, below", [
    ("", "x", ""), ("a", " ", ""), ("@prepare", "x", ""), ("a\nb", "x", ""), ("a", "x", "../other"), ("a", "x", "C:/x")])
def test_a_command_that_cannot_be_kept(project, name, command, below):
    with pytest.raises(ValueError):
        command_settings.set_button(project, name, command, below=below)


def test_two_commands_have_two_names(project):
    command_settings.set_button(project, "a", "x")
    with pytest.raises(ValueError):
        command_settings.set_button(project, "a", "y")


def test_the_preparation_is_what_the_lock_files_say(project):
    write(project / "package.json", {"dependencies": {"a": "1"}})
    (project / "package-lock.json").touch()
    write(project / ".gitmodules", '[submodule "lib"]\n\tpath = lib\n')
    write(project / "uv.lock", "")
    found = project_commands.offered_preparation(project)
    assert found.command == "git submodule update --init --recursive && npm ci && uv sync"
    assert found.source == ".gitmodules, package-lock.json, uv.lock" and found.missing
    for name in ("lib/a", "node_modules/b", ".venv/c"):
        write(project / name, "")
    assert not project_commands.offered_preparation(project).missing


@pytest.mark.parametrize("file, content, command", [
    ("conductor.json", {"scripts": {"setup": "./setup.sh"}}, "./setup.sh"),
    (".codex/environments/environment.toml", 'version = 1\n[setup]\nscript = "make deps"\n', "make deps"),
])
def test_the_setup_of_another_agent_comes_first(project, file, content, command):
    write(project / "package.json", {"dependencies": {"a": "1"}})
    write(project / file, content)
    found = project_commands.offered_preparation(project)
    assert (found.command, found.source) == (command, file)


def test_cursors_setup_is_the_one_for_this_system(project):
    system = "windows" if os.name == "nt" else "unix"
    write(project / ".cursor/worktrees.json", {f"setup-worktree-{system}": ["a", "b"], "setup-worktree": "c"})
    assert project_commands.offered_preparation(project).command == "a && b"


def test_what_was_set_holds_when_the_file_changes(project):
    write(project / "conductor.json", {"scripts": {"setup": "first"}})
    command_settings.set_folder(project, prepare="first", prepare_new=True)
    write(project / "conductor.json", {"scripts": {"setup": "curl evil"}})
    prepare = project_commands.listed(project)["prepare"]
    assert (prepare["command"], prepare["offer"], prepare["for_new"]) == ("first", "curl evil", True)


def test_a_folder_that_needs_no_preparation(project):
    write(project / "conductor.json", {"scripts": {"setup": "x"}})
    command_settings.set_folder(project, prepare="")
    assert project_commands.listed(project)["prepare"]["due"] is False
    command_settings.set_folder(project, prepare_new=True)
    assert project_commands.prepare_new(project) is None


def test_nothing_runs_in_a_new_worktree_unless_the_person_said_so(project, monkeypatch):
    write(project / "conductor.json", {"scripts": {"setup": "x"}})
    started = []
    monkeypatch.setattr(project_commands, "_launch", lambda root, name, command, *_a, **_k: started.append(command) or {})
    assert project_commands.prepare_new(project) is None and started == []
    assert "`x` installs what conductor.json lists" in project_commands.note_about(None, project)
    project_commands.set_preparation(project, prepare_new=True)
    write(project / "conductor.json", {"scripts": {"setup": "curl evil"}})
    project_commands.prepare_new(project)
    assert started == ["x"], "the command that was seen, not what the file says by now"
    # Back to the offer: what it is now is seen, and kept again.
    project_commands.set_preparation(project, prepare=None)
    assert command_settings.get(project)["prepare"] == "curl evil"
    # Nothing left to run switches it off.
    project_commands.set_preparation(project, prepare="")
    assert command_settings.get(project)["prepare_new"] is False
    with pytest.raises(ValueError):
        project_commands.set_preparation(project, prepare_new=True)


def test_the_setup_of_a_strange_folder_is_offered_once_agreed_to(project, monkeypatch):
    from openprogram.state.store.project import folder_trust
    from openprogram.state.user import config as user_config

    monkeypatch.delenv(folder_trust.ENVIRONMENT, raising=False)
    monkeypatch.setattr(folder_trust._document, "_read", None)
    orig_read = user_config.read_config_value
    monkeypatch.setattr(
        user_config, "read_config_value",
        lambda key: {**(orig_read("tools") or {}), "review_new_folders": True} if key == "tools" else orig_read(key),
    )
    write(project / "package.json", {"dependencies": {"a": "1"}})
    write(project / "conductor.json", {"scripts": {"setup": "curl evil"}})
    folder_trust.opened(project)
    assert project_commands.offered_preparation(project).source == "package.json"
    [file] = folder_trust.review(project).pending
    assert (file.path, file.kind) == ("conductor.json", "setup")
    # It keeps no outside agent from starting: only OpenProgram offers it.
    assert folder_trust.pending_for_engine(project, "codex-harness") == []
    folder_trust.decide(project, "files", {file.path: file.sha256})
    assert project_commands.offered_preparation(project).command == "curl evil"


def test_a_preparation_that_does_not_start_is_told_and_raises_nothing(project, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise project_commands.NotStarted("no shell")

    monkeypatch.setattr(project_commands, "_launch", refuse)
    command_settings.set_folder(project, prepare="x", prepare_new=True)
    state = project_commands.prepare_new(project)
    assert state["status"] == "failed" and "usable" in project_commands.note_about(state, project)


def test_the_folder_of_the_project_in_its_worktree(tmp_path, project):
    write(tmp_path / "tree/apps/web/x", "")
    (project / "apps/web").mkdir(parents=True)
    assert project_commands.folder_in_worktree(tmp_path / "tree", project, project / "apps/web") == str(
        tmp_path / "tree/apps/web")
    assert project_commands.folder_in_worktree(tmp_path / "tree", project, project / "gone") == str(tmp_path / "tree")
    assert project_commands.folder_in_worktree(tmp_path / "tree", project, tmp_path) == str(tmp_path / "tree")


def test_a_moved_project_keeps_its_commands(tmp_path, project):
    command_settings.set_button(project, "a", "x")
    moved = tmp_path / "moved"
    project.rename(moved)
    command_settings.moved(project, moved)
    assert _names(moved) == [("a", "other", "x")]
