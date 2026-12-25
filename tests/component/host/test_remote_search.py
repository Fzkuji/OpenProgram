"""Finding files and text on another machine: with its ripgrep, with its Git alone, and with ``find`` and ``grep``.

The machine is this computer's POSIX shell, with only the programs of each case on ``PATH``.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from openprogram.host._platform.ripgrep import ripgrep
from openprogram.programs.tools.files import _remote
from openprogram.programs.tools.files.grep import matching_lines
from tests.component.host.machine_stand_in import shell_folder

pytestmark = pytest.mark.skipif(shell_folder() is None, reason="needs a POSIX shell")

FILES = {
    ".gitignore": "*.log\n/out/\n!keep.log\n",
    "a.py": "import os\nprint('hit 1')\nend\n",
    "b.TXT": "hit 2\n",
    "x.log": "hit 3\n",
    "keep.log": "hit 4\n",
    "out/o.py": "hit 5\n",
    ".github/ci.yml": "hit 6\n",
    "src/deep/c d.py": "hit 7\n",
    "src/e.ts": "none\n",
    "node_modules/left/i.js": "hit 8\n",
    "build/setup.py": "hit 9\n",
}
COVERED = {"a.py", "b.TXT", "keep.log", ".github/ci.yml", "src/deep/c d.py", "build/setup.py"}


@pytest.fixture(params=["rg", "git", "find"])
def machine(request, tmp_path):
    if request.param == "rg" and not ripgrep():
        pytest.skip("ripgrep is not installed")
    root = tmp_path / "project"
    for name, text in FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")
    if request.param != "find":
        subprocess.run(["git", "init", "-q", str(root)], check=True)
    programs = tmp_path / "programs"
    programs.mkdir()
    if request.param == "rg":
        (programs / "rg").write_text(
            f"#!/bin/sh\nexec '{Path(ripgrep()).as_posix()}' \"$@\"\n", encoding="utf-8", newline="")
        (programs / "rg").chmod(0o755)
    shell = Path(shell_folder())
    folders = [str(programs), str(shell), str(shell.parent / "usr" / "bin"), "/usr/bin", "/bin"]
    if git := shutil.which("git"):
        folders.append(str(Path(git).parent))
        # Git Bash reads Git's own ``bin`` as its ``/bin``, where no ``git`` is; ``cmd`` has one too.
        folders.append(str(Path(git).parents[1] / "cmd"))
    folders = [folder for folder in folders if folder == str(programs) or not shutil.which("rg", path=folder)]
    environment = {**os.environ, "PATH": os.pathsep.join(folders), "HOME": str(tmp_path),
                   "GIT_CEILING_DIRECTORIES": str(tmp_path)}

    def run(command: str, timeout: float = 60) -> tuple[int, str, str]:
        done = subprocess.run([shutil.which("sh", path=str(shell)), "-c", command], env=environment,
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout)
        return done.returncode, done.stdout.decode("utf-8"), done.stderr.decode("utf-8", "replace")

    return SimpleNamespace(shell=run, label="box", machine=None, root=root.as_posix(), ignores=request.param != "find",
                           read_bytes=lambda path: Path(path).read_bytes())


@pytest.fixture(autouse=True)
def _own_paths(monkeypatch):
    """``C:/...`` is an absolute path on the stand-in."""
    monkeypatch.setattr(_remote, "resolve_remote", lambda path, fs=None: (path, None))


def _paths(machine, answer: str) -> set[str]:
    return {line.removeprefix(machine.root + "/") for line in answer.splitlines() if not line.startswith("#")}


def test_the_files_are_those_a_search_on_this_computer_covers(machine):
    def found(pattern: str, **options) -> set[str]:
        return _paths(machine, _remote.glob(machine, pattern, machine.root, **options))

    ignored = set() if machine.ignores else {"x.log", "out/o.py"}
    assert found("*") == COVERED | ignored | {".gitignore", "src/e.ts"}
    assert found("*.py") == {name for name in COVERED | ignored if name.endswith(".py")}
    assert found("src/**/*.{py,ts}") == {"src/deep/c d.py", "src/e.ts"}
    assert found(".github/*.yml") == {".github/ci.yml"}
    assert found("node_modules/**/*.js") == {"node_modules/left/i.js"}
    assert {"x.log", "out/o.py", "node_modules/left/i.js"} <= found("*", include_ignored=True)
    assert "include_ignored" in _remote.glob(machine, "*.rs", machine.root)
    assert _remote.glob(machine, "*", machine.root + "/absent").startswith("Error: not a directory")


def test_text_is_found_in_the_same_files(machine):
    def grep(pattern: str, glob=None, mode="files_with_matches", path=machine.root, **options) -> str:
        return _remote.grep(machine, pattern, path, glob, mode, False, **options)

    ignored = set() if machine.ignores else {"x.log", "out/o.py"}
    assert _paths(machine, grep(r"hit \d")) == COVERED | ignored
    assert _paths(machine, grep("hit", "*.{py,yml}")) == {
        name for name in COVERED | ignored if name.endswith((".py", ".yml"))}
    assert _paths(machine, grep("hit", "src/**/*.py")) == {"src/deep/c d.py"}
    assert _paths(machine, grep("hit", "src/**", file_type="py")) == {"src/deep/c d.py"}
    assert _paths(machine, grep("hit", "node_modules/**/*.js")) == {"node_modules/left/i.js"}
    assert _paths(machine, grep("hit", "!*.py")) == {name for name in COVERED | ignored if not name.endswith(".py")}
    assert {"x.log", "node_modules/left/i.js"} <= _paths(machine, grep("hit", include_ignored=True))
    assert _paths(machine, grep("hit", "a.py", "count")) == {"a.py:1"}
    assert grep("hit", "a.py", "content", context_lines=1).splitlines() == [
        f"{machine.root}/a.py-1-import os", f"{machine.root}/a.py:2:print('hit 1')", f"{machine.root}/a.py-3-end"]
    assert grep("hit", mode="content", path=f"{machine.root}/x.log") == f"{machine.root}/x.log:1:hit 3"
    assert "More results follow these 2 lines" in grep("hit", head_limit=2)
    assert grep("print('hit", "a.py", fixed_strings=True) == f"{machine.root}/a.py"
    assert "`include_ignored=true` searches them" in grep("absent text")
    assert grep("absent text", include_ignored=True) == "No matches"
    assert grep("hit", path=machine.root + "/absent").startswith("Error: path not found")


def test_text_in_another_encoding_is_found(machine):
    """The programs there read every file as UTF-8, so such a file is searched on this computer."""
    if machine.shell("command -v rg || printf 1 | grep -P 1")[0]:
        pytest.skip("neither ripgrep nor a grep that reads Perl's syntax: such files are not told apart (search.not_utf_8)")
    root = Path(machine.root)
    (root / "gbk.py").write_bytes("# coding: gbk\nname = '单位'\n".encode("gbk"))
    (root / "utf8.txt").write_text("单位\n", encoding="utf-8", newline="")

    def grep(pattern: str, glob=None, mode="files_with_matches", path=machine.root, **options) -> set[str]:
        return _paths(machine, _remote.grep(machine, pattern, path, glob, mode, False, **options))

    assert grep("单位") == {"gbk.py", "utf8.txt"}
    assert grep("单.", "*.py") == {"gbk.py"} and grep("单位", "!*.py") == {"utf8.txt"}
    assert grep("单位", mode="count") == {"gbk.py:1", "utf8.txt:1"}
    assert grep("单位", "*.py", "content", context_lines=1) == {"gbk.py-1-# coding: gbk", "gbk.py:2:name = '单位'"}
    assert grep("单位", path=f"{machine.root}/gbk.py") == {"gbk.py"}
    # The user's own search reads the same rows.
    lines, more, left_out = matching_lines(machine.root, "单位", fs=machine)
    assert {(line.path, line.number, line.text) for line in lines} == {("gbk.py", 2, "name = '单位'"), ("utf8.txt", 1, "单位")}
    assert not more and not left_out


def test_a_search_over_several_lines_needs_ripgrep(machine):
    answer = _remote.grep(machine, r"import os\nprint", machine.root, None, "files_with_matches", False, multiline=True)
    has_rg = machine.shell("command -v rg")[0] == 0
    assert answer == (f"{machine.root}/a.py" if has_rg
                      else "Error: a multiline search needs ripgrep (rg) on that machine")
