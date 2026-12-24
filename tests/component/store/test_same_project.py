"""Which projects of two computers are one: the ``same_as`` value."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from openprogram.state.store.project import project_store as store
from openprogram.state.store.project import registry, same_project
from openprogram.state.store.project.same_project import origin_key, read_repository, same_as_of

ORIGIN = "https://github.com/owner/name.git"


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)


def git(folder: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(folder), *args],
        check=True, capture_output=True, text=True).stdout.rstrip("\n")


def checkout(folder: Path, origin: str = ORIGIN) -> Path:
    folder.mkdir(parents=True)
    git(folder, "init", "--quiet")
    if origin:
        git(folder, "remote", "add", "origin", origin)
    return folder


def values() -> dict[str, str]:
    return {project.name: store.same_as_by_project()[project.id] for project in store.list_projects()}


@pytest.mark.parametrize("address", [
    "https://github.com/owner/name.git",
    "https://github.com/Owner/Name",
    "https://www.github.com/owner/name/",
    "https://user:secret@github.com/owner/name.git",
    "https://secret@github.com:443/owner/name.git?token=secret#secret",
    "git@github.com:owner/name.git",
    "git@github.com:/owner/name.git",
    "ssh://git@github.com/owner/name.git",
    "ssh://git@github.com:22/owner//name.git/",
    "ssh://git@ssh.github.com:443/owner/name.git",
    "git@[github.com:22]:owner/name.git",
    "git+ssh://git@github.com/owner/name",
    "git://github.com/owner/name.git",
])
def test_every_form_of_one_address_is_one_key(address):
    assert origin_key(address) == "github.com/owner/name"


@pytest.mark.parametrize("address", [
    "", "/srv/git/name.git", "../name", "./name:x", "~/name.git", "file:///srv/git/name.git", "file://nas/name.git",
    "C:/work/name", r"C:\work\name", r"\\nas\share\name",
    "http://localhost:3000/owner/name", "ssh://git@127.0.0.1/owner/name", "http://[::1]/owner/name",
    "codecommit::eu-west-1://name", "https://github.com", "https://github.com/", "https://[broken/owner/name",
    # Below a personal account's home folder: another account's is another repository.
    "someone@server:name.git", "server:name.git", "ssh://someone@server/~/name.git",
    # The rest of a password with an unescaped slash is not a path.
    "https://user:sec/ret@github.com/owner/name.git", "https://user:sec/ret#x@github.com/owner/name.git",
    "https://user:12/ret?x@github.com/owner/name.git",
])
def test_an_address_of_one_computer_only_does_not_count(address):
    assert origin_key(address) == ""


def test_other_repositories_have_other_keys():
    keys = [origin_key(address) for address in (
        "https://github.com/owner/name", "https://github.com/fork/name", "https://gitlab.com/owner/name",
        "https://gitlab.com/group/owner/name", "git@git.sr.ht:~owner/name", "https://git.sr.ht/~other/name",
        "alice@server:/srv/owner/name.git")]
    assert all(keys) and len(set(keys)) == len(keys)
    assert origin_key("git@git.sr.ht:~owner/name") == origin_key("https://git.sr.ht/~owner/name")


def test_the_config_is_read_as_git_reads_it(tmp_path):
    folder = checkout(tmp_path / "a", "")
    for text in (
        '[remote "origin"]\n\turl = https://h.example/o/one.git # note\n',
        '[Remote "origin"] URL = "https://h.example/o/t#wo"\n[remote "Origin"]\nurl = https://h.example/x/y\n',
        '[remote "upstream"]\nurl=https://h.example/x/y\n[remote "origin"]\n; url = no\nurl=https://h.example/o/th\\\nree\n',
        '[remote "origin"]\nfetch = +refs/heads/*:refs/remotes/origin/*\nurl = https://h.example/o/4\nurl = https://h.example/o/5\n',
    ):
        (folder / ".git/config").write_text(text)
        assert same_project._origin_address(text) == git(folder, "remote", "get-url", "origin")


def test_a_subfolder_is_a_project_of_its_own(tmp_path):
    root = checkout(tmp_path / "a")
    sub = root / "packages/@scope/my app"
    sub.mkdir(parents=True)
    assert read_repository(root).origin == "git:github.com/owner/name"
    key = read_repository(sub).origin
    assert key == "git:github.com/owner/name#packages/%40scope/my%20app"
    assert same_project.checked_choice(key) == key
    deep = root / "/".join(["long-folder-name"] * 10)
    deep.mkdir(parents=True)
    long_key = read_repository(deep).origin
    assert len(long_key) <= same_project.MAX_LENGTH and same_project.checked_choice(long_key) == long_key


def test_a_repository_that_holds_the_home_folder_does_not_count():
    git(Path.home(), "init", "--quiet")
    git(Path.home(), "remote", "add", "origin", ORIGIN)
    notes = Path.home() / "notes"
    notes.mkdir()
    assert read_repository(notes) == same_project.Repository()


def test_a_home_folder_behind_a_link_does_not_count_either(tmp_path, monkeypatch):
    real = checkout(tmp_path / "disk/home")
    (tmp_path / "link").symlink_to(real)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "link")
    (real / "notes").mkdir()
    assert read_repository(real / "notes") == read_repository(tmp_path / "link/notes") == same_project.Repository()


def test_main_checkout_before_worktree_before_nothing(tmp_path):
    main = checkout(tmp_path / "main")
    git(main, "commit", "--allow-empty", "--quiet", "-m", "first")
    git(main, "worktree", "add", "--quiet", str(tmp_path / "tree"))
    store.resolve_project(tmp_path / "tree")
    assert values()["tree"] == "git:github.com/owner/name"  # the only one of the repository here
    store.resolve_project(main)
    assert values()["main"] == "git:github.com/owner/name"
    assert values()["tree"].startswith("folder:")
    # Hidden, the main checkout is no entry any more.
    store.set_project_hidden(store.resolve_project(main).id, True)
    assert values()["tree"] == "git:github.com/owner/name"


def test_what_cannot_be_read_now_keeps_the_value(tmp_path):
    main = checkout(tmp_path / "main")
    git(main, "commit", "--allow-empty", "--quiet", "-m", "first")
    git(main, "worktree", "add", "--quiet", str(tmp_path / "tree"))
    store.resolve_project(tmp_path / "tree")
    before = values()
    main.rename(tmp_path / "away")
    store.refresh_repositories()
    assert values() == before
    shutil.rmtree(tmp_path / "tree")
    store.refresh_repositories()
    assert values() == before


def test_same_name_fork_and_second_clone_stay_apart(tmp_path):
    for folder, origin in (("a/notes", ORIGIN), ("b/notes", ORIGIN), ("c/notes", "git@github.com:fork/name.git"),
                           ("d/notes", ""), ("e/notes", "/srv/git/name.git")):
        store.resolve_project(checkout(tmp_path / folder, origin))
    found = [store.same_as_by_project()[project.id] for project in store.list_projects()]
    assert found[:3] == ["git:github.com/owner/name", found[1], "git:github.com/fork/name"]
    assert all(value.startswith("folder:") for value in (found[1], *found[3:])) and len(set(found)) == 5


def test_a_synced_folder_and_the_home_project_are_one_on_two_computers(tmp_path, monkeypatch):
    folder = tmp_path / "synced"
    folder.mkdir()
    here = store.resolve_project(folder)
    store.get_default_project()
    first = store.same_as_by_project()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "other")
    there = store.resolve_project(shutil.copytree(folder, tmp_path / "their-copy"))
    store.get_default_project()
    second = store.same_as_by_project()
    assert here.id != there.id and first[here.id] == second[there.id] == f"folder:{_marker(folder)}"
    assert first["default"] == second["default"] == "home"


def _marker(folder: Path) -> str:
    from openprogram.state.store.project.identity import read_marker
    return read_marker(folder).removeprefix("marker:")


def test_a_folder_on_an_ssh_host_has_no_value_but_the_chosen_one():
    project = store._upsert(store.Project(id="ssh", name="x", path="/srv/x", machine_id="host"), capture_identity=True)
    assert store.same_as_by_project() == {project.id: ""}
    store.update_project("ssh", {"same_as_choice": "git:github.com/owner/name"})
    assert store.same_as_by_project() == {"ssh": "git:github.com/owner/name"}


def test_the_choice_comes_before_the_rules(tmp_path):
    first = store.resolve_project(checkout(tmp_path / "first"))
    second = store.resolve_project(checkout(tmp_path / "second", ""))
    key = "git:github.com/owner/name"
    store.update_project(second.id, {"same_as_choice": key})
    assert values() == {"first": f"folder:{_marker(tmp_path / 'first')}", "second": key}
    # The last choice of a value holds; the project before it follows the rules again.
    store.update_project(first.id, {"same_as_choice": key})
    assert store.get_project(second.id).same_as_choice == ""
    assert values()["first"] == key and values()["second"].startswith("folder:")
    store.update_project(first.id, {"same_as_choice": "separate"})
    store.refresh_repositories()
    assert values()["first"] == ""
    # An edit of another field and a restart keep it.
    store.update_project(first.id, {"name": "first"})
    assert store.get_project(first.id).same_as_choice == "separate"
    store.update_project(first.id, {"same_as_choice": ""})
    assert values()["first"] == key


@pytest.mark.parametrize("choice", [
    None, 1, "notes", "git:", "git:user:secret@github.com/o/n", "chosen:a b", "separate ", "home\n", "git:" + "a" * 200])
def test_a_choice_that_is_no_value_is_refused(tmp_path, choice):
    folder = tmp_path / "a"
    folder.mkdir()
    project = store.resolve_project(folder)
    with pytest.raises(ValueError):
        store.update_project(project.id, {"same_as_choice": choice})


def test_an_origin_added_later_is_found_without_a_git_process(tmp_path, monkeypatch):
    """The check behind a listing opens at most the config, of a worktree also
    the two files that lead to it, and writes only the projects that changed."""
    for index in range(20):
        store.resolve_project(checkout(tmp_path / f"p{index}", ""))
    for index in range(20):
        config = tmp_path / f"p{index}/.git/config"
        config.write_text(config.read_text() + f'[remote "origin"]\n\turl = {ORIGIN}{index}\n')

    def no_process(*args, **kwargs):
        raise AssertionError("a process was started")

    opened, writes = [], []
    real_open, real_write = Path.open, registry.save
    monkeypatch.setattr(subprocess, "Popen", no_process)
    monkeypatch.setattr(os, "posix_spawn", no_process, raising=False)
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: opened.append(self) or real_open(self, *a, **k))
    monkeypatch.setattr(registry, "save", lambda row: writes.append(row["path"]) or real_write(row))
    store.refresh_repositories()
    assert [path for path in opened if path.is_relative_to(tmp_path) and "state" not in path.parts] == [
        tmp_path / f"p{index}/.git/config" for index in range(20)]
    assert sorted(writes) == sorted(str(tmp_path / f"p{index}") for index in range(20))
    assert values()["p7"] == "git:github.com/owner/name.git7"
    store.refresh_repositories()
    assert len(writes) == 20


def test_values_of_one_registry_are_given_in_registration_order():
    projects = [store.Project(id=str(index), name="n", path="/x", git_origin="git:h/o/n") for index in range(3)]
    assert same_as_of(projects) == {"0": "git:h/o/n", "1": "", "2": ""}
    projects[0].git_worktree = True
    assert same_as_of(projects)["1"] == "git:h/o/n"
