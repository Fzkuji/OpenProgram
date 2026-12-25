"""Which files of a project stand in the way of the commit it would go forward to."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from openprogram.operations.own_computers.project_files import _in_the_way


def git(folder: Path, *arguments: str) -> str:
    done = subprocess.run(["git", "-c", "user.name=A", "-c", "user.email=a@example.com", "-C", str(folder), *arguments],
                          capture_output=True, text=True, check=True)
    return done.stdout.strip()


def put(folder: Path, *names: str) -> None:
    for name in names:
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(name, encoding="utf-8")


@pytest.fixture
def folder(tmp_path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    put(tmp_path, "a.txt", "docs/one.md")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "first")
    return tmp_path


def later(folder: Path, *names: str, gone: tuple[str, ...] = ()) -> str:
    """A commit with these files too; the folder stays at the first one."""
    for name in gone:
        (folder / name).unlink()
        if (folder / name).parent != folder:
            (folder / name).parent.rmdir()
    put(folder, *names)
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", "later")
    commit = git(folder, "rev-parse", "HEAD")
    git(folder, "reset", "-q", "--hard", "HEAD~1")
    return commit


@pytest.mark.parametrize(("come", "gone", "mine", "said"), [
    (["new.txt", "a.txt"], (), [], ""),
    (["new.txt"], (), ["other.txt"], ""),
    (["new.txt"], (), ["new.txt"], "new.txt"),
    (["build/out.txt"], (), ["build"], "build"),                         # its folder is a file here
    (["build"], (), ["build/own.txt"], "build/own.txt"),                 # it is a folder here
    (["docs"], ("docs/one.md",), [], ""),                                # a folder of the commit becomes a file
    (["docs"], ("docs/one.md",), ["docs/own.md"], "docs/own.md"),
    (["a.txt/b.txt"], ("a.txt",), [], ""),                               # a file of the commit becomes a folder
])
def test_a_file_in_no_commit_is_in_the_way(folder, come, gone, mine, said):
    commit = later(folder, *come, gone=gone)
    put(folder, *mine)
    assert _in_the_way(folder, "HEAD", (commit,)) == said


def test_a_name_that_only_changes_its_case_is_the_same_file(folder):
    tree = git(folder, "rev-parse", "HEAD^{tree}")
    rows = git(folder, "ls-tree", tree).replace("a.txt", "A.txt")
    other = subprocess.run(["git", "-C", str(folder), "mktree"], input=rows + "\n", capture_output=True, text=True, check=True).stdout.strip()
    assert _in_the_way(folder, "HEAD", (other,)) == ""


@pytest.mark.skipif(os.name == "nt", reason="a link needs a right there")
def test_a_link_in_the_way_is_not_followed(folder, tmp_path_factory):
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    commit = later(folder, "build/out.txt")
    (folder / "build").symlink_to(elsewhere)
    assert _in_the_way(folder, "HEAD", (commit,)) == "build"
