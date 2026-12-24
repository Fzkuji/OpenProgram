"""What tests/support/executables.py and copies.py hand to the tests."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.support import copies
from tests.support.executables import CHECKED, Checked

posix = pytest.mark.skipif(os.name == "nt", reason="scripts that run by themselves")


@pytest.fixture
def checked(tmp_path) -> Checked:
    checked = Checked(CHECKED._chmod)  # the real chmod: os.chmod is the one of the whole run
    checked.root = tmp_path / "root"
    checked.root.mkdir()
    return checked


def _script(checked: Checked, path: Path, text: str, mode: int = 0o755) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + text)
    checked.chmod(path, mode)
    return path


def _said(path: Path) -> str:
    return subprocess.run([str(path)], capture_output=True, text=True, check=True).stdout


@posix
def test_a_later_test_gets_the_file_of_an_ended_one_with_its_own_contents(checked, tmp_path) -> None:
    first = _script(checked, tmp_path / "one/git", "echo first")
    inode = first.stat().st_ino
    checked.give_back(tmp_path / "one")
    assert not first.exists()

    second = _script(checked, tmp_path / "two/npm", "echo second", 0o750)
    assert (second.stat().st_ino, second.stat().st_mode & 0o777) == (inode, 0o750)
    assert _said(second) == "second\n"


@posix
def test_two_scripts_of_one_test_never_share_a_file(checked, tmp_path) -> None:
    _script(checked, tmp_path / "one/git", "echo first")
    checked.give_back(tmp_path / "one")
    both = [_script(checked, tmp_path / f"two/{name}", f"echo {name}") for name in ("a", "b")]
    assert both[0].stat().st_ino != both[1].stat().st_ino
    assert [_said(path) for path in both] == ["a\n", "b\n"]
    # Written again it stays what it is.
    _script(checked, both[0], "echo again")
    assert [_said(path) for path in both] == ["again\n", "b\n"]


@posix
def test_only_scripts_and_only_files_of_their_own_are_taken(checked, tmp_path) -> None:
    program = tmp_path / "one/program"
    program.parent.mkdir()
    program.write_bytes(b"\xcf\xfa\xed\xfe compiled")
    checked.chmod(program, 0o755)
    linked = tmp_path / "one/linked"
    linked.write_text("#!/bin/sh\n")
    os.link(linked, tmp_path / "one/other-name")
    checked.chmod(linked, 0o755)
    replaced = _script(checked, tmp_path / "one/replaced", "echo one")
    (tmp_path / "one/new").write_text("not the file that was given out")
    os.replace(tmp_path / "one/new", replaced)
    checked.give_back(tmp_path / "one")
    assert program.exists() and linked.exists() and replaced.exists()
    assert not list(checked.root.iterdir())


@pytest.mark.skipif(sys.platform != "darwin", reason="only macOS checks new executable files")
def test_the_run_uses_it(tmp_path) -> None:
    script = tmp_path / "tool"
    script.write_text("#!/bin/sh\necho hello\n")
    script.chmod(0o755)
    assert str(script) in CHECKED._given and _said(script) == "hello\n"


def _git(cwd: Path, *arguments: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *arguments],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_a_copied_repository_and_its_worktree_belong_to_each_other(tmp_path) -> None:
    built = tmp_path / "built"
    (built / "source").mkdir(parents=True)
    _git(built / "source", "init", "-q")
    (built / "source/a").write_text("a")
    _git(built / "source", "add", "a")
    _git(built / "source", "commit", "-qm", "a")
    _git(built / "source", "worktree", "add", "-q", "-b", "side", str(built / "side"))
    target = tmp_path / "copy"
    target.mkdir()

    copies.copy_checkouts(built, target)

    for folder in ("source", "side"):
        assert Path(_git(target / folder, "rev-parse", "--path-format=absolute", "--git-common-dir")).samefile(target / "source/.git")
        # Without looking at the files again, as the plumbing commands do.
        assert _git(target / folder, "diff-files", "--name-only") == ""
    assert str(built) not in _git(target / "source", "worktree", "list")
    (target / "side/a").write_text("changed")
    _git(target / "side", "commit", "-qam", "changed")
    assert (built / "side/a").read_text() == "a"
    assert _git(built / "source", "log", "--format=%s", "side") == "a"


def test_a_folder_is_prepared_once() -> None:
    calls = []

    def build(folder: Path) -> str:
        calls.append(folder)
        (folder / "file").touch()
        return "result"

    assert copies.prepared(build) == copies.prepared(build) == (calls[0], "result")
    assert len(calls) == 1 and (calls[0] / "file").exists()
