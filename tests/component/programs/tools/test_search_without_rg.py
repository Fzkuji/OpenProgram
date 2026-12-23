"""The search tools without a ripgrep of the computer's own: the bundled one, else a walk that follows ignore files."""
from __future__ import annotations

import importlib
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from openprogram.host._platform import ripgrep as search_program
from openprogram.programs.tools.files._ignore_files import IgnoreFiles

grep = importlib.import_module("openprogram.programs.tools.files.grep")
glob = importlib.import_module("openprogram.programs.tools.files.glob")
needs_rg = pytest.mark.skipif(not search_program.ripgrep(), reason="ripgrep is not installed")

FILES = {
    ".gitignore": "\ufeff# comment\r\n*.log\n!keep.log\n/top.txt\nout/\nsub/*.tmp\ndocs/**/private\n"
                  "**/anywhere/x\n\\#literal\ntrailing.md   \n[!a-c].dat\n]].bad[\nwide**name\ncache/**\n",
    "a.py": "hit", "a.log": "hit", "keep.log": "hit", "top.txt": "hit", "#literal": "hit",
    "trailing.md": "hit", "b.dat": "hit", "d.dat": "hit", "widest-name": "hit", "cache/c": "hit",
    "out/a.py": "hit", "deep/out/a.py": "hit", "deep/top.txt": "hit", "deep/keep.log": "hit",
    "sub/a.tmp": "hit", "deep/sub/a.tmp": "hit", "docs/a/b/private": "hit", "docs/private": "hit",
    "deep/anywhere/x": "hit", "anywhere/y": "hit",
    "nested/.gitignore": "*.py\n!a.log\n/only\n", "nested/a.py": "hit", "nested/a.log": "hit",
    "nested/only": "hit", "nested/more/only": "hit", "nested/more/a.py": "hit",
    "excluded.txt": "hit",
}


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")
    return root


@pytest.fixture
def repository(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    root = _write(tmp_path / "repository", FILES)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    _write(root, {".git/info/exclude": "/excluded.txt\n"})
    return root


def _followed(root: Path) -> set[str]:
    ignore_files = IgnoreFiles(str(root))
    found = set()
    for folder, directories, files in os.walk(root):
        directories[:], files = ignore_files.keep(folder, directories, files)
        directories[:] = [name for name in directories if name != ".git"]
        found |= {(Path(folder) / name).relative_to(root).as_posix() for name in files}
    return found


def _named(output: str, root: Path) -> set[str]:
    return {Path(line).relative_to(root).as_posix() for line in output.splitlines()}


def test_the_walk_follows_ignore_files_as_git_does(repository):
    listed = subprocess.run(
        ["git", "-C", str(repository), "ls-files", "-z", "--others", "--exclude-standard"],
        check=True, capture_output=True,
    ).stdout.decode("utf-8")
    followed = _followed(repository)
    assert followed == set(listed.split("\0")) - {""}
    assert "a.py" in followed and "nested/a.log" in followed and "excluded.txt" not in followed
    assert _followed(repository / "nested") == {
        name.removeprefix("nested/") for name in followed if name.startswith("nested/")}


@needs_rg
def test_the_walk_and_ripgrep_search_the_same_files(repository):
    _write(repository, {".ignore": "a.py\n!d.dat\n", "nested/.rgignore": "!a.py\n", "nested/more/.ignore": "a.py\n"})
    for path, glob_pattern in ((repository, None), (repository / "nested", None), (repository, "*.log"), (repository, "!*.log")):
        answers = [_named(run("hit", str(path), glob_pattern, "files_with_matches", False), path)
                   for run in (grep._run_rg, grep._run_python_fallback)]
        assert answers[0] == answers[1], glob_pattern


@needs_rg
def test_a_gitignore_counts_only_inside_its_own_repository(tmp_path):
    _write(tmp_path, {".gitignore": "*.txt\n", "a.txt": "hit", "inner/.git/HEAD": "", "inner/.gitignore": "b.txt\n",
                      "inner/a.txt": "hit", "inner/b.txt": "hit"})
    for run in (grep._run_rg, grep._run_python_fallback):
        assert _named(run("hit", str(tmp_path), None, "files_with_matches", False), tmp_path) == {"a.txt", "inner/a.txt"}
    (tmp_path / ".git").mkdir()
    for run in (grep._run_rg, grep._run_python_fallback):
        assert _named(run("hit", str(tmp_path), None, "files_with_matches", False), tmp_path) == {"inner/a.txt"}


def test_a_linked_worktree_follows_the_exclude_file_of_its_repository(repository, tmp_path):
    def git(*arguments: str) -> None:
        subprocess.run(["git", "-C", str(repository), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "-c", "commit.gpgsign=false", *arguments], check=True, capture_output=True)

    git("commit", "-q", "--allow-empty", "-m", "first")
    git("worktree", "add", "-q", str(tmp_path / "linked"))
    _write(tmp_path / "linked", {"excluded.txt": "hit", "a.txt": "hit"})
    assert _followed(tmp_path / "linked") == {".git", "a.txt"}


def test_glob_without_rg_lists_ignored_files_only_when_asked(repository):
    def found(include_ignored: bool) -> set[str]:
        return {Path(name).relative_to(repository).as_posix() for name in glob._discover_with_walk(
            str(repository), "**/*.py", include_ignored=include_ignored)}

    assert found(False) == {"a.py"}
    assert found(True) == {"a.py", "out/a.py", "deep/out/a.py", "nested/a.py", "nested/more/a.py"}


@pytest.mark.parametrize("mode", ["content", "files_with_matches", "count"])
def test_a_walk_names_the_large_text_files_it_left_out(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(grep, "_MAX_NAMED_LARGE_FILES", 1)
    big = "hit\n" * 600_000
    _write(tmp_path, {"a/big.txt": big, "b/big.txt": big, "small.txt": "hit\n"})
    (tmp_path / "picture.bin").write_bytes(b"\0" * 3_000_000)  # rg reads no binary file either.
    lines = grep._run_python_fallback("hit", str(tmp_path), None, mode, False).splitlines()
    assert len(lines) == 2 and lines[0].startswith(str(tmp_path / "small.txt"))
    first = tmp_path / "a" / "big.txt"
    assert lines[1] == f"[Not searched, larger than 2 MB: {first} and 1 more]"
    assert grep._run_python_fallback("absent", str(first), None, mode, False).splitlines() == [
        "No matches", f"[Not searched, larger than 2 MB: {first}]"]


@pytest.fixture
def bundled(tmp_path, monkeypatch) -> Path:
    """A ``ripgrep-bin`` as an installer leaves it: its record, and the program in the folder for programs."""
    program = tmp_path / "python" / "programs" / ("rg.exe" if os.name == "nt" else "rg")
    record = tmp_path / "python" / "site-packages" / "ripgrep_bin-16.0.0.dist-info"
    program.parent.mkdir(parents=True)
    record.mkdir(parents=True)
    own = search_program.ripgrep()
    if own is None:
        program.write_bytes(b"")
    else:
        shutil.copy(own, program)
    (record / "METADATA").write_text("Metadata-Version: 2.4\nName: ripgrep-bin\nVersion: 16.0.0\n")
    (record / "RECORD").write_text(
        f"ripgrep_bin-16.0.0.dist-info/METADATA,,\n../programs/{program.name},,\nripgrep_bin-16.0.0.dist-info/RECORD,,\n")
    monkeypatch.syspath_prepend(str(record.parent))
    search_program.bundled_ripgrep.cache_clear()
    yield program
    search_program.bundled_ripgrep.cache_clear()


def test_the_computers_own_rg_comes_before_the_bundled_one(bundled, monkeypatch, tmp_path):
    own = str(tmp_path / "own" / "rg")
    monkeypatch.setattr(search_program.shutil, "which", lambda name: own)
    assert search_program.ripgrep() == own
    monkeypatch.setattr(search_program.shutil, "which", lambda name: None)
    assert search_program.ripgrep() == str(bundled.resolve())


def test_there_is_no_rg_when_the_package_is_not_installed(monkeypatch):
    def missing(name):
        raise search_program.importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(search_program.importlib.metadata, "files", missing)
    monkeypatch.setattr(search_program.shutil, "which", lambda name: None)
    search_program.bundled_ripgrep.cache_clear()
    try:
        assert search_program.ripgrep() is None
    finally:
        search_program.bundled_ripgrep.cache_clear()


def _answer(tool, **arguments) -> str:
    import asyncio

    return "".join(block.text for block in asyncio.run(tool.execute("call", arguments, None, None)).content)


@needs_rg
def test_grep_and_glob_run_the_bundled_rg(bundled, monkeypatch, tmp_path):
    project = _write(tmp_path / "project", {"a.txt": "hit"})
    monkeypatch.setattr(search_program.shutil, "which", lambda name: None)
    started = []
    popen = subprocess.Popen

    class Popen(popen):
        def __init__(self, command, *args, **options):
            started.append(command[0])
            super().__init__(command, *args, **options)

    monkeypatch.setattr(subprocess, "Popen", Popen)
    assert _answer(grep.grep, pattern="hit", path=str(project)) == str(project / "a.txt")
    assert str(project / "a.txt") in _answer(glob.glob_tool, pattern="*.txt", path=str(project))
    assert [name for name in started if Path(name).stem == "rg"] == [str(bundled.resolve())] * 2


def test_the_walk_answers_when_the_system_does_not_start_rg(monkeypatch, tmp_path):
    project = _write(tmp_path / "project", {"a.txt": "hit"})
    blocked = str(tmp_path / "absent" / "rg")
    for module in (grep, glob):
        monkeypatch.setattr(module, "ripgrep", lambda: blocked)
    assert _answer(grep.grep, pattern="hit", path=str(project)) == str(project / "a.txt")
    assert str(project / "a.txt") in _answer(glob.glob_tool, pattern="*.txt", path=str(project))
