from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[3]


def test_child_pytest_configuration_removes_temporary_home() -> None:
    env = os.environ.copy()
    env.pop("OPENPROGRAM_TEST_REAL_HOME", None)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import os, runpy; "
                "runpy.run_path('tests/conftest.py'); "
                "print(os.environ['HOME'])"
            ),
        ],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    child_home = Path(result.stdout.strip().splitlines()[-1])

    assert child_home.name.startswith("openprogram-test-home-")
    assert not child_home.exists()


def test_child_pytest_configuration_drops_an_inherited_git_location() -> None:
    """A run started from a git hook carries GIT_DIR for the real checkout;
    every ``git`` a test ran in its own repository would act on the checkout."""
    env = os.environ.copy() | {"GIT_DIR": str(ROOT / ".git"), "GIT_WORK_TREE": str(ROOT)}
    result = subprocess.run(
        [sys.executable, "-c",
         "import os, runpy; runpy.run_path('tests/conftest.py'); "
         "print(os.environ.get('GIT_DIR'), os.environ.get('GIT_WORK_TREE'))"],
        cwd=ROOT, env=env, check=True, capture_output=True, text=True,
    )
    assert result.stdout.strip().splitlines()[-1] == "None None"


def _guard(tmp_path: Path):
    from tests.support import host_guard

    repo = tmp_path / "checkout"
    (repo / ".git").mkdir(parents=True)
    home = tmp_path / "person"
    (home / ".openprogram-dev").mkdir(parents=True)
    folders = host_guard.Folders([repo / ".git", home], allowed=[home / "AppData" / "Local" / "uv" / "cache"])
    guard = host_guard.Guard([repo], repo / ".git", folders)
    return host_guard, guard, repo, home


def test_the_guard_refuses_changes_to_the_checkout_and_allows_reads(tmp_path: Path) -> None:
    host_guard, guard, repo, _home = _guard(tmp_path)
    nested = repo / "sub" / "dir"
    nested.mkdir(parents=True)

    for argv, cwd in (
        (["git", "worktree", "add", "/elsewhere/wt", "-b", "op/wt/x"], str(nested)),
        (["git", "-C", str(repo), "config", "core.autocrlf", "true"], "/"),
        (["git", "init", "-q", "--bare", str(repo / ".git")], "/"),
        (["git", "--git-dir", str(repo / ".git"), "branch", "op/wt/y"], "/"),
    ):
        with pytest.raises(host_guard.RealStateWrite):
            guard("subprocess.Popen", ("git", argv, cwd, None))
    assert len(guard.take()) == 4

    for argv, cwd in (
        (["git", "rev-parse", "--show-toplevel"], str(repo)),
        (["git", "branch", "--list", "op/wt/*"], str(repo)),
        (["git", "config", "--get", "core.bare"], str(repo)),
        (["git", "worktree", "list"], str(repo)),
        (["git", "init", "-q", str(tmp_path / "own")], str(repo)),
    ):
        guard("subprocess.Popen", ("git", argv, cwd, None))
    assert guard.take() == []


def test_the_guard_refuses_the_persons_keychain(tmp_path: Path, monkeypatch) -> None:
    host_guard, guard, _repo, _home = _guard(tmp_path)
    monkeypatch.setattr(host_guard.sys, "platform", "darwin")
    chrome = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", f"--user-data-dir={tmp_path}"]
    for argv in (["security", "find-generic-password", "-w"], ["/usr/bin/security", "-i"], chrome):
        with pytest.raises(host_guard.RealStateWrite):
            guard("subprocess.Popen", (argv[0], argv, None, None))
    assert len(guard.take()) == 3
    guard("subprocess.Popen", (chrome[0], [*chrome, "--use-mock-keychain"], None, None))
    assert guard.take() == []


def test_the_guard_refuses_writes_to_the_persons_folders(tmp_path: Path) -> None:
    host_guard, guard, repo, home = _guard(tmp_path)
    log = str(home / ".openprogram" / "logs" / "events.jsonl")
    settings = str(home / "AppData" / "Local" / "Claude-3p" / "claude_desktop_config.json")
    own = str(tmp_path / "own")

    refused = [
        ("open", (log, "a", 0)),
        ("open", (settings, None, os.O_RDWR)),
        ("os.mkdir", (str(home / ".openprogram-dev" / "x"), 0o777, -1)),
        ("os.rename", (own, settings, -1, -1)),
        ("os.symlink", (own, settings, -1)),
        ("_winapi.CopyFile2", (own, settings, 0)),
        ("_winapi.CreateFile", (settings, 0x40000000, 0, 3, 0)),
        ("sqlite3.connect", (str(home / "state.db"),)),
        ("subprocess.Popen", ("python", ["python", "-m", "openprogram", "worker"], None, {"PATH": "/bin"})),
        ("subprocess.Popen", ("node", ["node", "x.js"], None, {"HOME": own, "LOCALAPPDATA": str(home / "AppData" / "Local")})),
        ("subprocess.Popen", ("any", ["any"], None, {"HOME": str(home)})),
    ]
    if os.name == "nt":
        refused += [
            ("open", ("\\\\?\\" + settings, "w", 0)),
            ("open", (settings.upper(), "w", 0)),
            ("subprocess.Popen", (None, subprocess.list2cmdline(["git", "-C", str(repo), "gc"]), None, None)),
            ("subprocess.Popen", ("any", ["any"], None, {"HOMEDRIVE": home.drive, "HOMEPATH": str(home)[len(home.drive):]})),
        ]
    for event, args in refused:
        with pytest.raises(host_guard.RealStateWrite):
            guard(event, args)
    found = guard.take()
    assert len(found) == len(refused)
    assert log in found[0] and settings in found[1]

    for event, args in (
        ("open", (log, "r", 0)),
        ("os.remove", (".git", 5)),  # relative to an open directory, not the checkout
        ("open", (str(tmp_path / "personal"), "w", 0)),
        ("open", (str(home / "AppData" / "Local" / "uv" / "cache" / "wheel"), "w", 0)),
        ("open", (str(home / "python" / "Lib" / "__pycache__" / "os.pyc"), "w", 0)),
        ("os.symlink", (str(home / "python" / "python"), own, -1)),
        ("_winapi.CopyFile2", (settings, own, 0)),
        ("_winapi.CreateFile", (settings, 0x80000000, 0, 3, 0)),
        ("sqlite3.connect", ((home / "state.db").as_uri() + "?mode=ro",)),
        ("subprocess.Popen", ("node", ["node", "x.js"], None, {"HOME": own, "PATH": str(home / "bin")})),
    ):
        guard(event, args)
    assert guard.take() == []


_REACHES_THE_PERSONS_FOLDERS = '''
import os, subprocess, sys
from pathlib import Path

import pytest

PERSON = Path(os.environ["STAND_IN_PERSON"])
SETTINGS = PERSON / "Local" / "Claude-3p" / "claude_desktop_config.json"
WRITE = "import sys; open(sys.argv[1], 'w').write('{}')"


def test_swallowed():
    with pytest.raises(OSError):
        SETTINGS.write_text("{}")


def test_in_a_process():
    assert subprocess.run([sys.executable, "-c", WRITE, str(SETTINGS)], capture_output=True).returncode == 1


def test_in_a_process_with_a_path_of_its_own():
    env = {**os.environ, "PYTHONPATH": str(PERSON)}
    assert subprocess.run([sys.executable, "-c", WRITE, str(SETTINGS)], capture_output=True, env=env).returncode == 1
    assert env["PYTHONPATH"] == str(PERSON)


def test_allowed():
    cache = PERSON / "Local" / "uv" / "cache" / "wheel"
    subprocess.run([sys.executable, "-c", WRITE, str(cache)], check=True)
    assert cache.read_text() == "{}"
    assert SETTINGS.read_text() == "the person's"
'''


def test_a_run_names_the_test_that_wrote_a_persons_folder(tmp_path: Path) -> None:
    """The suite's own configuration in an xdist worker, with a stand-in for the person's home."""
    person = tmp_path / "person"
    settings = person / "Local" / "Claude-3p" / "claude_desktop_config.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("the person's")
    (person / "Local" / "uv" / "cache").mkdir(parents=True)
    file = tmp_path / "test_reaches.py"
    file.write_text(_REACHES_THE_PERSONS_FOLDERS)
    env = {**os.environ, "HOME": str(person), "USERPROFILE": str(person), "APPDATA": str(person / "Roaming"),
           "LOCALAPPDATA": str(person / "Local"), "UV_CACHE_DIR": str(person / "Local" / "uv" / "cache"),
           "STAND_IN_PERSON": str(person), "PYTHONPATH": str(ROOT)}
    for name in ("OPENPROGRAM_TEST_REAL_HOME", "PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT"):
        env.pop(name, None)

    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-n", "1", "-p", "tests.conftest", "-p", "no:cacheprovider",
         "--basetemp", str(tmp_path / "t"), str(file)],
        cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=110)

    assert "4 passed, 3 errors" in run.stdout, run.stdout + run.stderr
    named = [line for line in run.stdout.splitlines() if line.endswith(f"open would change {settings}")]
    assert [line.split("::")[1].split(":")[0].split(" ")[0] for line in named] == [
        "test_swallowed", "test_in_a_process", "test_in_a_process_with_a_path_of_its_own"]
    assert settings.read_text() == "the person's"
