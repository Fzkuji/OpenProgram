"""A patch with LF lines, as a model writes it, applied by git to files stored with CRLF."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from openprogram.operations.mesh import remote_ops
from openprogram.runtime.execution.forge_solver import DefaultForgeRepairRunner, ForgeRepairRequest
from openprogram.runtime.execution.speculative_agent_executor import git_apply
from openprogram.state.files.patch_line_endings import with_crlf_of_files

# The first file ends without a line break; the empty line is an empty context line.
PATCH = """--- a/crlf.txt
+++ b/crlf.txt
@@ -1,4 +1,4 @@
 one
-two
+2

-three
\\ No newline at end of file
+3
\\ No newline at end of file
--- a/lf.txt
+++ b/lf.txt
@@ -1,2 +1,3 @@
 one
+more
 two
--- /dev/null
+++ b/new.txt
@@ -0,0 +1 @@
+fresh
"""
BEFORE = {"crlf.txt": b"one\r\ntwo\r\n\r\nthree", "lf.txt": b"one\ntwo\n"}
AFTER = {"crlf.txt": b"one\r\n2\r\n\r\n3", "lf.txt": b"one\nmore\ntwo\n", "new.txt": b"fresh\n"}


def _git(repo: Path, *arguments: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *arguments], check=True, capture_output=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    for name, value in (("user.email", "t@example.com"), ("user.name", "T"), ("core.autocrlf", "false")):
        _git(root, "config", name, value)
    for name, content in BEFORE.items():
        (root / name).write_bytes(content)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _files(repo: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in repo.iterdir() if path.is_file()}


def test_a_speculative_patch(repo):
    checked = git_apply(repo, PATCH, True)
    assert checked["exit_code"] == 0, checked
    assert _files(repo) == BEFORE
    assert git_apply(repo, PATCH, False)["exit_code"] == 0
    assert _files(repo) == AFTER


def test_a_patch_that_does_not_fit_is_still_refused(repo):
    refused = git_apply(repo, PATCH.replace("-two", "-other"), False)
    assert refused["exit_code"] != 0 and "patch failed" in refused["stderr"]
    assert _files(repo) == BEFORE


def test_a_patch_from_another_computer(repo):
    # A patch that adds a file is refused there.
    changes = PATCH[:PATCH.index("--- /dev/null")]
    assert remote_ops._apply_git_patch(str(repo), changes) is True
    assert _files(repo) == {name: AFTER[name] for name in BEFORE}


def _repair(repo: Path, passed: bool = True):
    runner = DefaultForgeRepairRunner(lambda *_: {"patch": PATCH, "commit_message": "fix"})
    request = ForgeRepairRequest(workspace_id="w", repo_full_name="a/b", repo_path=str(repo), branch="main",
                                 base_branch="main")
    return runner(request, "fix it", verifier_fn=lambda _context: {"passed": passed})


def test_a_forge_repair_changes_and_commits_only_its_lines(repo):
    done = _repair(repo)
    assert done.healed, done.summary
    assert _files(repo) == AFTER
    assert _git(repo, "show", "HEAD:crlf.txt") == AFTER["crlf.txt"]


def test_a_forge_repair_that_fails_its_checks_is_undone(repo):
    assert not _repair(repo, passed=False).healed
    assert _files(repo) == BEFORE


@pytest.mark.skipif(os.name != "nt", reason="Git for Windows converts line endings by default")
def test_a_forge_repair_commits_lf_where_git_converts_the_checkout(repo, tmp_path, monkeypatch):
    settings = tmp_path / "gitconfig"
    settings.write_text("[core]\n\tautocrlf = true\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    _git(repo, "config", "--unset", "core.autocrlf")
    (repo / "crlf.txt").write_bytes(BEFORE["crlf.txt"].replace(b"\r\n", b"\n"))
    _git(repo, "add", "--renormalize", ".")
    _git(repo, "commit", "-q", "-m", "lf")
    for name in BEFORE:
        (repo / name).unlink()
    _git(repo, "checkout", "--", ".")
    assert (repo / "lf.txt").read_bytes() == b"one\r\ntwo\r\n"
    done = _repair(repo)
    assert done.healed, done.summary
    assert {name: _git(repo, "show", f"HEAD:{name}") for name in AFTER} == {
        name: content.replace(b"\r\n", b"\n") for name, content in AFTER.items()}


def test_only_hunks_of_crlf_files_change(tmp_path):
    (tmp_path / "old.txt").write_bytes(b"a\r\n-- b\r\n")
    (tmp_path / "mixed.txt").write_bytes(b"a\r\nb\n")
    renamed = "--- a/old.txt\n+++ b/new.txt\n@@ -1,2 +1 @@\n a\n--- b\n"
    mixed = "--- a/mixed.txt\n+++ b/mixed.txt\n@@ -1 +1 @@\n-a\n+c\n"
    outside = "--- a/../old.txt\n+++ b/../old.txt\n@@ -1 +1 @@\n-a\n+c\n"
    assert with_crlf_of_files(renamed + mixed, tmp_path) == (
        "--- a/old.txt\n+++ b/new.txt\n@@ -1,2 +1 @@\n a\r\n--- b\r\n" + mixed)
    (tmp_path / "sub").mkdir()
    assert with_crlf_of_files(mixed, tmp_path) is None
    assert with_crlf_of_files(outside, tmp_path / "sub") is None


def test_a_name_git_writes_in_quotes(repo):
    name = "\u4e2d \u6587.txt"
    (repo / name).write_bytes(b"one\r\ntwo\r\n")
    header = '"a/\\344\\270\\255 \\346\\226\\207.txt"'
    patch = f"--- {header}\n+++ {header.replace('a/', 'b/')}\n@@ -1,2 +1,2 @@\n one\n-two\n+2\n"
    assert remote_ops._apply_git_patch(str(repo), patch) is True
    assert (repo / name).read_bytes() == b"one\r\n2\r\n"


@pytest.mark.parametrize("name", ["//server/share/x", "\\\\server\\share\\x", '"a/\\\\\\\\server\\\\share\\\\x"',
                                  '"a/\\056\\056/old.txt"', "C:/old.txt"])
def test_a_patch_opens_no_file_outside_the_folder(tmp_path, monkeypatch, name):
    folder = tmp_path / "sub"
    folder.mkdir()
    (tmp_path / "old.txt").write_bytes(b"a\r\n")
    opened = []
    is_file = Path.is_file

    def seen(path):
        # On POSIX a backslash and a colon are parts of a file name in the folder.
        if not path.is_relative_to(folder) or ".." in path.parts:
            opened.append(path)
            return False
        return is_file(path)

    monkeypatch.setattr(Path, "is_file", seen)
    header = name if name.startswith('"') else f"a/{name}"
    assert with_crlf_of_files(f"--- {header}\n+++ {header}\n@@ -1 +1 @@\n-a\n+c\n", folder) is None
    assert opened == []
