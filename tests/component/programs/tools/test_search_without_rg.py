"""What the search tools cover: the same files with ripgrep, with the bundled one, and with a walk that follows ignore files."""
from __future__ import annotations

import asyncio
import importlib
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from openprogram.host._platform import ripgrep as search_program
from openprogram.state.files.ignore_files import IgnoreFiles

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


def _answer(tool, **arguments) -> str:
    return "".join(block.text for block in asyncio.run(tool.execute("call", arguments, None, None)).content)


def _named(output: str, root: Path) -> set[str]:
    return {Path(line).relative_to(root).as_posix() for line in output.splitlines() if line != "No matches"}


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
    _write(repository, {".env": "hit", ".github/ci.yml": "hit", "node_modules/a.py": "hit", "build/b.py": "hit", "x.TSX": "hit"})
    for path, glob_pattern in ((repository, None), (repository / "nested", None), *(
            (repository, pattern) for pattern in (
                "*.log", "!*.log", "**/*.py", "nested/**/*.py", "nested/*", "/nested/a.log", "./deep/**", "**", ".github/*",
                "*.{log,yml}", "{deep,nested/more}/*", "[a-c]*.py", "node_modules/*.py", "out/*.py"))):
        answers = [_named(run("hit", str(path), glob_pattern, "files_with_matches", False), path)
                   for run in (grep._run_rg, grep._run_python_fallback)]
        assert answers[0] == answers[1], glob_pattern
        answers = [{Path(name).relative_to(path).as_posix() for name in run(
            str(path), glob_pattern or "*", include_ignored=ignored)}
            for ignored in (False, True) for run in (glob._discover_with_rg, glob._discover_with_walk)]
        assert answers[0] == answers[1] and answers[2] == answers[3] and answers[0] <= answers[2], glob_pattern


@pytest.fixture(params=[pytest.param("rg", marks=needs_rg), "walk"])
def searching(request, monkeypatch):
    if request.param == "walk":
        for module in (grep, glob):
            monkeypatch.setattr(module, "ripgrep", lambda: None)


def _globbed(root: Path, pattern: str, **options) -> set[str]:
    return {Path(line).relative_to(root).as_posix() for line in
            _answer(glob.glob_tool, pattern=pattern, path=str(root), **options).splitlines() if not line.startswith("#")}


def test_a_file_pattern_brings_back_no_ignored_file(repository, searching):
    assert _globbed(repository, "**/*.log") == {"keep.log", "deep/keep.log", "nested/a.log"}
    assert _globbed(repository, "*.log", include_ignored=True) == {"a.log", "keep.log", "deep/keep.log", "nested/a.log"}
    found = _named(_answer(grep.grep, pattern="hit", path=str(repository), glob="**/*.log"), repository)
    assert found == {"keep.log", "deep/keep.log", "nested/a.log"}
    found = _named(_answer(grep.grep, pattern="hit", path=str(repository), glob="*.log", include_ignored=True), repository)
    assert found == {"a.log", "keep.log", "deep/keep.log", "nested/a.log"}
    # A file that is named is searched, and a list without a match says how to see the others.
    assert _answer(grep.grep, pattern="hit", path=str(repository / "a.log")) == str(repository / "a.log")
    assert "`include_ignored=true` lists them" in _answer(glob.glob_tool, pattern="out/*.py", path=str(repository))


def test_hidden_files_are_covered_and_packages_and_git_data_are_not(tmp_path, searching):
    root = _write(tmp_path / "project", {name: "hit" for name in (
        ".env.example", ".github/ci.yml", "build/setup.py", ".git/config", "node_modules/a/i.js", ".venv/x.py", "sub/__pycache__/x")})
    covered = {".env.example", ".github/ci.yml", "build/setup.py"}
    assert _named(_answer(grep.grep, pattern="hit", path=str(root)), root) == covered
    assert _globbed(root, "*") == covered and _globbed(root, ".github/**/*.yml") == {".github/ci.yml"}
    assert _globbed(root, "node_modules/**/*.js") == {"node_modules/a/i.js"}
    assert _globbed(root, "*", include_ignored=True) == covered | {"node_modules/a/i.js", ".venv/x.py", "sub/__pycache__/x"}


def test_hidden_files_of_the_home_folder_are_left_out(tmp_path, monkeypatch, searching):
    home = _write(tmp_path / "home", {".cache-of-a-program/a.txt": "hit", ".profile": "hit", "notes/.draft": "hit", "notes/a.txt": "hit"})
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", str(home))
    for pattern in (None, "**/*"):
        assert _named(_answer(grep.grep, pattern="hit", path=str(home), glob=pattern), home) == {"notes/a.txt"}
    assert _named(_answer(grep.grep, pattern="hit", path=str(home / "notes")), home) == {"notes/a.txt", "notes/.draft"}


@pytest.mark.parametrize("setting", ["~/.gitconfig", "~/.config/git/config", None])
def test_the_users_own_ignore_file_counts_in_every_repository(tmp_path, monkeypatch, searching, setting):
    home = tmp_path / "home"
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    if setting is None:
        _write(home, {".config/git/ignore": "*.swp\n"})  # Where Git looks when nothing names a file.
    else:
        _write(home, {setting[2:]: "[core]\n\texcludesFile = ~/ignored\n", "ignored": "*.swp\n"})
    names = {"a.swp": "hit", "a.txt": "hit", "kept/.gitignore": "!b.swp\n", "kept/b.swp": "hit"}
    outside = _write(tmp_path / "outside", names)
    project = _write(tmp_path / "project", {**names, ".git/HEAD": ""})
    assert _named(_answer(grep.grep, pattern="hit", path=str(project)), project) == {"a.txt", "kept/b.swp"}
    assert _named(_answer(grep.grep, pattern="hit", path=str(outside)), outside) == {"a.swp", "a.txt", "kept/b.swp"}


def test_a_file_type_means_the_same_with_and_without_rg(tmp_path, searching):
    names = {name: "hit" for name in ("a.ts", "b.tsx", "C.TSX", "d.py", "e.pyi", "f.zig", "g.js")}
    root = _write(tmp_path / "project", names)
    for file_type, found in {"tsx": {"b.tsx", "C.TSX"}, "ts": {"a.ts", "b.tsx", "C.TSX"}, "py": {"d.py", "e.pyi"},
                             "zig": {"f.zig"}}.items():
        assert _named(_answer(grep.grep, pattern="hit", path=str(root), file_type=file_type), root) == found
    assert _named(_answer(grep.grep, pattern="hit", path=str(root), file_type="ts", glob="a*"), root) == {"a.ts"}


def test_a_glob_that_is_not_closed_is_an_error(tmp_path, searching):
    assert "is not closed" in _answer(glob.glob_tool, pattern="*.{ts", path=str(tmp_path))
    assert "is not closed" in _answer(grep.grep, pattern="hit", glob="[a", path=str(tmp_path))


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
        program.chmod(0o755)    # Homebrew's is for reading only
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


def test_commands_find_the_bundled_rg_and_nothing_else_of_the_runtime(bundled, monkeypatch, tmp_path):
    system = tmp_path / "system"
    system.mkdir()
    monkeypatch.setenv("PATH", str(system))
    monkeypatch.setattr(search_program, "_offered", set())
    folder = tmp_path / "state" / "commands"
    (bundled.parent / "python.exe").write_bytes(b"")
    assert search_program.offer_bundled_ripgrep(folder)
    assert os.environ["PATH"].split(os.pathsep) == [str(system), str(folder)]
    assert [path.name for path in folder.iterdir()] == [bundled.name]
    assert Path(shutil.which("rg")) == folder / bundled.name
    # The tools go on with the program itself, and a second start changes nothing.
    assert search_program.ripgrep() == str(bundled.resolve())
    assert not search_program.offer_bundled_ripgrep(folder)
    # An update of the runtime brings another program.
    bundled.write_bytes(b"newer")
    monkeypatch.setenv("PATH", str(system))
    assert search_program.offer_bundled_ripgrep(folder)
    assert (folder / bundled.name).read_bytes() == b"newer" and len(list(folder.iterdir())) == 1
    # So it does for a Worker started from a terminal of the one before, which has the folder on its PATH already.
    bundled.write_bytes(b"newest")
    monkeypatch.setattr(search_program, "_offered", set())
    assert search_program.offer_bundled_ripgrep(folder)
    assert (folder / bundled.name).read_bytes() == b"newest"
    assert os.environ["PATH"].split(os.pathsep) == [str(system), str(folder)]
    assert search_program.ripgrep() == str(bundled.resolve())


def test_the_computers_own_rg_needs_no_offer(bundled, monkeypatch, tmp_path):
    monkeypatch.setattr(search_program.shutil, "which", lambda name: str(tmp_path / "rg"))
    assert not search_program.offer_bundled_ripgrep(tmp_path / "commands") and not (tmp_path / "commands").exists()


def test_the_walk_answers_when_the_system_does_not_start_rg(monkeypatch, tmp_path):
    project = _write(tmp_path / "project", {"a.txt": "hit"})
    blocked = str(tmp_path / "absent" / "rg")
    for module in (grep, glob):
        monkeypatch.setattr(module, "ripgrep", lambda: blocked)
    assert _answer(grep.grep, pattern="hit", path=str(project)) == str(project / "a.txt")
    assert str(project / "a.txt") in _answer(glob.glob_tool, pattern="*.txt", path=str(project))
