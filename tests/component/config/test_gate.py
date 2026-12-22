"""The test gate judges exactly one change and leaves the shared checkout alone.

Each test works in a scratch repository with the real hooks, gate and test
selector; its one contract test writes down what the gate checked out.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[3]

# Runs in every gate. It writes down the tested tree, and does what a file in
# the control folder asks for while the tests run.
CONTRACT = '''
import json, os, pathlib, subprocess, time

ROOT = pathlib.Path(__file__).resolve().parents[3]
CONTROL = pathlib.Path(os.environ["GATE_CONTROL"])


def test_tree():
    files = {}
    for path in ROOT.rglob("*"):
        name = path.relative_to(ROOT).as_posix()
        if path.is_file() and name != ".git" and "__pycache__" not in name:
            files[name] = path.read_text()
    common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            cwd=ROOT, capture_output=True, text=True).stdout.strip()
    began = time.time()
    lock_held = pathlib.Path(common, "index.lock").exists()
    move = CONTROL / "move-dev"
    if move.exists():
        command = move.read_text()
        move.unlink()
        subprocess.run(command, shell=True, check=True, cwd=pathlib.Path(common).parent)
    (CONTROL / "started").touch()
    while (CONTROL / "hold").exists():
        time.sleep(0.05)
    run = {"files": files, "lock_held": lock_held, "began": began, "ended": time.time()}
    with (CONTROL / "runs").open("a") as stream:
        stream.write(json.dumps(run) + "\\n")
'''

FILES = {
    "scripts/__init__.py": "",
    "scripts/testing/__init__.py": "",
    "scripts/docs_site/check.py": "",
    "scripts/checks/async_blocking.py": "",
    "openprogram/value.py": "VALUE = 1\n",
    "openprogram/other.py": "OTHER = 1\n",
    "tests/contracts/repository/test_tree.py": CONTRACT,
    "tests/unit/test_value.py": (
        "from openprogram.value import VALUE\n\n\n"
        "def test_small():\n    assert VALUE < 10\n\n\n"
        "def test_odd():\n    assert VALUE % 2 == 1\n"),
    "docs/page.html": "<h1>Page</h1>\n",
    ".gitignore": ".venv/\n__pycache__/\n",
}


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class Scratch:
    def __init__(self, folder: Path) -> None:
        self.path = folder / "a repository"
        self.control = folder / "control"
        self.control.mkdir()

    def git(self, *arguments: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *arguments], cwd=cwd or self.path, capture_output=True, text=True)

    def start(self, *arguments: str) -> subprocess.Popen[str]:
        return subprocess.Popen([sys.executable, "-B", "-m", "scripts.testing.gate", *arguments], cwd=self.path,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def gate(self, *arguments: str) -> tuple[int, str]:
        process = self.start(*arguments)
        output, _ = process.communicate(timeout=100)
        return process.returncode, output

    def commit(self, name: str, text: str, message: str = "Change") -> None:
        """Another session's commit; hooks have no say in it."""
        _write(self.path / name, text)
        assert self.git("add", "--", name).returncode == 0
        done = self.git("commit", "--no-verify", "--quiet", "-m", message, "--", name)
        assert done.returncode == 0, done.stderr

    def branch(self, name: str, files: dict[str, str]) -> Path:
        """A linked worktree with one commit."""
        linked = self.path.parent / name
        assert self.git("worktree", "add", "--quiet", "-b", name, str(linked)).returncode == 0
        for relative, text in files.items():
            _write(linked / relative, text)
        assert self.git("add", ".", cwd=linked).returncode == 0
        done = self.git("commit", "--quiet", "-m", f"Work on {name}", cwd=linked)
        assert done.returncode == 0, done.stderr
        return linked

    def runs(self) -> list[dict]:
        log = self.control / "runs"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def head(self) -> str:
        return self.git("rev-parse", "HEAD").stdout.strip()

    def contents(self) -> dict[str, bytes]:
        return {path.relative_to(self.path).as_posix(): path.read_bytes() for path in sorted(self.path.rglob("*"))
                if path.is_file() and ".git" not in path.relative_to(self.path).parts and "__pycache__" not in path.parts}

    def wait_for(self, name: str) -> None:
        deadline = time.monotonic() + 60
        while not (self.control / name).exists():
            assert time.monotonic() < deadline, f"{name} never appeared"
            time.sleep(0.05)


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scratch:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    monkeypatch.setenv("GATE_CONTROL", str(tmp_path / "control"))
    monkeypatch.delenv("OPENPROGRAM_SKIP_GATE", raising=False)
    # They belong to the pytest run this test is part of.
    for name in ("PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT"):
        monkeypatch.delenv(name, raising=False)
    scratch = Scratch(tmp_path)
    subprocess.run(["git", "init", "--quiet", "-b", "dev", str(scratch.path)], check=True)
    for relative, text in FILES.items():
        _write(scratch.path / relative, text)
    for relative in ("scripts/testing/gate.py", "scripts/testing/affected_tests.py", "scripts/git-hooks/pre-commit",
                     "scripts/git-hooks/post-merge", "scripts/git-hooks/install.sh"):
        (scratch.path / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, scratch.path / relative)
    assert scratch.git("add", ".").returncode == 0
    assert scratch.git("commit", "--quiet", "-m", "First").returncode == 0
    python = scratch.path / ".venv/bin/python"
    _write(python, f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    subprocess.run(["sh", str(scratch.path / "scripts/git-hooks/install.sh")], check=True)
    return scratch


# ------------------------------------------------------------ what is tested


def test_only_head_and_the_named_paths_are_tested(scratch: Scratch) -> None:
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")
    _write(scratch.path / "openprogram/new.py", "NEW = 1\n")
    # Another session: one file edited, one staged, one new beside the named ones.
    _write(scratch.path / "openprogram/other.py", "OTHER = (\n")
    _write(scratch.path / "openprogram/staged.py", "STAGED = (\n")
    _write(scratch.path / "openprogram/untracked.py", "UNTRACKED = (\n")
    assert scratch.git("add", "openprogram/staged.py").returncode == 0
    index = (scratch.path / ".git/index").read_bytes()
    before = scratch.contents()

    status, output = scratch.gate("--", "openprogram/value.py", "openprogram/new.py")

    assert status == 0, output
    assert ("git add -- openprogram/new.py && git commit -- openprogram/new.py openprogram/value.py" in output
            ), "Git refuses to commit a new file by its path alone"
    assert (scratch.path / ".git/index").read_bytes() == index
    assert scratch.contents() == before
    (run,) = scratch.runs()
    committed = {name: text for name, text in FILES.items() if name in run["files"]}
    assert run["files"]["openprogram/value.py"] == "VALUE = 3\n"
    assert run["files"]["openprogram/new.py"] == "NEW = 1\n"
    assert run["files"]["openprogram/other.py"] == "OTHER = 1\n" == committed["openprogram/other.py"]
    assert not {"openprogram/staged.py", "openprogram/untracked.py"} & set(run["files"])
    assert run["lock_held"] is False


def test_a_named_folder_takes_only_the_files_git_knows(scratch: Scratch) -> None:
    (scratch.path / "openprogram/other.py").unlink()
    _write(scratch.path / "openprogram/untracked.py", "UNTRACKED = (\n")

    status, output = scratch.gate("--", "openprogram")

    assert status == 0, output
    assert not {"openprogram/other.py", "openprogram/untracked.py"} & set(scratch.runs()[0]["files"])
    assert scratch.gate("--", "nowhere")[0] == 2


# ------------------------------------------------------------------ the hook


def test_a_commit_without_a_record_is_reported_and_goes_through(scratch: Scratch) -> None:
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")

    done = scratch.git("commit", "--quiet", "-m", "Mine", "--", "openprogram/value.py")

    assert done.returncode == 0
    assert ".venv/bin/python -m scripts.testing.gate -- openprogram/value.py" in done.stderr
    assert "only reports" in done.stderr


def test_the_record_belongs_to_the_content_of_the_change(scratch: Scratch) -> None:
    assert scratch.git("config", "openprogram-gate.refuse", "true").returncode == 0
    commit = ("commit", "--quiet", "-m", "Mine", "--", "openprogram/value.py")
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")

    refused = scratch.git(*commit)
    assert refused.returncode != 0
    assert "commit refused" in refused.stderr
    assert ".venv/bin/python -m scripts.testing.gate -- openprogram/value.py" in refused.stderr

    assert scratch.gate("--", "openprogram/value.py")[0] == 0
    _write(scratch.path / "openprogram/value.py", "VALUE = 5\n")
    assert scratch.git(*commit).returncode != 0, "the file was edited after the run"

    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")
    scratch.commit("openprogram/value.py", "VALUE = 7\n", "Another session changes the same file")
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")
    assert scratch.git(*commit).returncode != 0, "the same file changed underneath"

    assert scratch.gate("--", "openprogram/value.py")[0] == 0
    scratch.commit("openprogram/other.py", "OTHER = 2\n", "Another session changes another file")
    done = scratch.git(*commit)
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""
    assert "gate:" not in scratch.gate("--unrecorded", "HEAD~1")[1]


def test_docs_need_no_record_and_a_skip_needs_a_reason(scratch: Scratch, monkeypatch: pytest.MonkeyPatch) -> None:
    assert scratch.git("config", "openprogram-gate.refuse", "true").returncode == 0
    _write(scratch.path / "docs/page.html", "<h1>Better</h1>\n")
    assert scratch.git("commit", "--quiet", "-m", "Docs", "--", "docs/page.html").returncode == 0

    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")
    commit = ("commit", "--quiet", "-m", "Urgent", "--", "openprogram/value.py")
    monkeypatch.setenv("OPENPROGRAM_SKIP_GATE", " ")
    assert scratch.git(*commit).returncode != 0
    monkeypatch.setenv("OPENPROGRAM_SKIP_GATE", "the worker does not start")
    assert scratch.git(*commit).returncode == 0
    monkeypatch.delenv("OPENPROGRAM_SKIP_GATE")

    (line,) = (scratch.path / ".git/openprogram-gate/skipped.jsonl").read_text().splitlines()
    assert json.loads(line)["reason"] == "the worker does not start"
    listed = scratch.gate("--unrecorded", "HEAD~2")[1]
    assert "Urgent  (skipped: the worker does not start)" in listed and "Docs" not in listed


def test_a_gate_that_cannot_run_does_not_block(scratch: Scratch) -> None:
    assert scratch.git("config", "openprogram-gate.refuse", "true").returncode == 0
    _write(scratch.path / "scripts/testing/gate.py", "import nowhere\n")
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")

    done = scratch.git("commit", "--quiet", "-m", "Mine", "--", "openprogram/value.py")

    assert done.returncode == 0 and "gate failed to run; not blocking" in done.stderr


def test_a_worktree_commit_passes_and_is_listed_once_it_is_in_dev(scratch: Scratch) -> None:
    assert scratch.git("config", "openprogram-gate.refuse", "true").returncode == 0
    base = scratch.head()
    scratch.branch("side", {"openprogram/value.py": "VALUE = 3\n"})

    merged = scratch.git("merge", "--ff-only", "side")

    assert merged.returncode == 0
    assert "Work on side" in merged.stdout + merged.stderr, "post-merge reports it"
    status, listed = scratch.gate("--unrecorded", base)
    assert status == 0 and "1 commit(s) entered without a recorded test run" in listed and "Work on side" in listed


# -------------------------------------------------------------------- merges


def test_a_merge_enters_beside_unrelated_changes(scratch: Scratch) -> None:
    base = scratch.head()
    scratch.branch("side", {"openprogram/value.py": "VALUE = 3\n"})
    _write(scratch.path / "openprogram/other.py", "OTHER = (\n")
    _write(scratch.path / "openprogram/staged.py", "STAGED = 1\n")
    assert scratch.git("add", "openprogram/staged.py").returncode == 0

    status, output = scratch.gate("--merge", "side")

    assert status == 0, output
    assert scratch.git("log", "--format=%P %s", "-1").stdout.split()[0] == base
    assert "Merge branch 'side' into dev" in scratch.git("log", "--format=%s", "-1").stdout
    assert (scratch.path / "openprogram/value.py").read_text() == "VALUE = 3\n"
    assert (scratch.path / "openprogram/other.py").read_text() == "OTHER = (\n"
    assert scratch.git("diff", "--cached", "--name-only").stdout.split() == ["openprogram/staged.py"]
    assert "entered without a recorded" not in output + scratch.gate("--unrecorded", base)[1]
    assert "already in dev" in scratch.gate("--merge", "side")[1]


def test_a_merge_names_the_changed_files_it_would_overwrite(scratch: Scratch) -> None:
    linked = scratch.branch("side", {"openprogram/value.py": "VALUE = 3\n", "openprogram/new.py": "NEW = 1\n"})
    base = scratch.head()
    _write(scratch.path / "openprogram/value.py", "VALUE = 7\n")
    _write(scratch.path / "openprogram/new.py", "THEIRS = 1\n")
    _write(scratch.path / "openprogram/other.py", "OTHER = 2\n")

    status, output = scratch.gate("--merge", "side")

    assert status == 1 and scratch.head() == base
    assert output.rstrip().endswith("openprogram/new.py\n  openprogram/value.py")
    assert scratch.runs() == [], "found before the tests run"

    assert scratch.git("checkout", "--", "openprogram").returncode == 0
    (scratch.path / "openprogram/new.py").unlink()
    _write(linked / "openprogram/later.py", "LATER = 1\n")
    status, output = scratch.gate("--merge", "side")
    assert status == 1 and "openprogram/later.py" in output, "the branch has uncommitted work"


def test_a_merge_neither_stashes_nor_overwrites_whatever_git_is_configured_to_do(scratch: Scratch) -> None:
    assert scratch.git("config", "merge.autostash", "true").returncode == 0
    scratch.branch("side", {"openprogram/value.py": "VALUE = 3\n", "local.txt": "theirs\n"})
    base = scratch.head()
    _write(scratch.path / ".git/info/exclude", "local.txt\n")
    _write(scratch.path / "local.txt", "mine\n")
    _write(scratch.path / "openprogram/other.py", "OTHER = 2\n")

    status, output = scratch.gate("--merge", "side")

    assert status == 1 and "local.txt" in output and scratch.head() == base
    assert (scratch.path / "local.txt").read_text() == "mine\n"

    (scratch.path / "local.txt").unlink()
    status, output = scratch.gate("--merge", "side")
    assert status == 0, output
    assert "autostash" not in output
    assert (scratch.path / "openprogram/other.py").read_text() == "OTHER = 2\n"


def test_a_merge_stops_when_the_checkout_left_dev_meanwhile(scratch: Scratch) -> None:
    scratch.branch("side", {"openprogram/value.py": "VALUE = 3\n"})
    base = scratch.head()
    (scratch.control / "move-dev").write_text("git checkout --quiet -b elsewhere")

    status, output = scratch.gate("--merge", "side")

    assert status == 2 and "no longer has dev checked out" in output
    assert scratch.head() == base


def test_a_merge_with_conflicts_names_them(scratch: Scratch) -> None:
    scratch.branch("side", {"openprogram/value.py": "VALUE = 3\n"})
    scratch.commit("openprogram/value.py", "VALUE = 5\n")

    status, output = scratch.gate("--merge", "side")

    assert status == 2 and "side conflicts with dev in:\n  openprogram/value.py" in output


def test_a_merge_is_rebuilt_when_dev_moves_meanwhile(scratch: Scratch) -> None:
    scratch.branch("side", {"openprogram/value.py": "VALUE = 3\n"})
    (scratch.control / "move-dev").write_text(
        "echo OTHER = 2 > openprogram/other.py && git commit --no-verify --quiet -m Meanwhile -- openprogram/other.py")

    status, output = scratch.gate("--merge", "side")

    assert status == 0, output
    assert "dev moved during the run" in output
    assert scratch.git("log", "--first-parent", "--format=%s", "-2").stdout.splitlines() == [
        "Merge branch 'side' into dev", "Meanwhile"]
    assert len(scratch.runs()) == 1, "the commit was to another file, so the record still held"


# ------------------------------------------------------------------ failures


def test_a_failure_from_before_does_not_block_and_a_new_one_does(scratch: Scratch) -> None:
    scratch.commit("openprogram/value.py", "VALUE = 2\n", "Breaks test_odd")
    _write(scratch.path / "openprogram/value.py", "VALUE = 4\n")

    status, output = scratch.gate("--", "openprogram/value.py")

    assert status == 0, output
    assert "already failing on the parent, not counted:\n  tests/unit/test_value.py::test_odd" in output

    _write(scratch.path / "openprogram/value.py", "VALUE = 14\n")
    status, output = scratch.gate("--", "openprogram/value.py")
    assert status == 1
    assert "FAILED because of this change:\n  tests/unit/test_value.py::test_small\n" in output
    records = (scratch.path / ".git/openprogram-gate/passed.jsonl").read_text().splitlines()
    assert [json.loads(line)["already_failing"] for line in records] == [["tests/unit/test_value.py::test_odd"]]


def test_a_new_test_file_that_fails_blocks(scratch: Scratch) -> None:
    _write(scratch.path / "tests/unit/test_new.py", "import nowhere\n")

    status, output = scratch.gate("--", "tests/unit/test_new.py")

    assert status == 1 and "FAILED because of this change:\n  tests/unit/test_new.py" in output


def test_the_parent_is_judged_with_node_packages_after_another_lockfile(
        scratch: Scratch, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    node = tmp_path / "bin/node"
    _write(node, "#!/bin/sh\n")
    node.chmod(0o755)
    monkeypatch.setenv("PATH", f"{node.parent}{os.pathsep}{os.environ['PATH']}")
    _write(scratch.path / ".git/info/exclude", "node_modules/\n")
    _write(scratch.path / "node_modules/package/index.js", "")
    scratch.commit("package-lock.json", "{}\n")
    scratch.commit("tests/unit/test_packages.py",
                   "from pathlib import Path\n\nfrom openprogram.value import VALUE\n\n\n"
                   "def test_package():\n    assert VALUE == 1 and Path('node_modules/package').is_dir()\n")
    _write(scratch.path / "package-lock.json", '{"changed": true}\n')
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")

    status, output = scratch.gate("--", "package-lock.json", "openprogram/value.py")

    assert status == 1, output
    assert "FAILED because of this change:\n  tests/unit/test_packages.py::test_package" in output


def test_tests_of_a_file_that_loads_only_the_second_time_are_judged(scratch: Scratch) -> None:
    _write(scratch.path / "tests/unit/test_loads_late.py",
           "import os, pathlib\n\nmark = pathlib.Path(os.environ['GATE_CONTROL'], 'mark')\n"
           "seen = mark.exists()\nmark.touch()\nassert seen\n\n\ndef test_broken():\n    assert False\n")

    status, output = scratch.gate("--", "tests/unit/test_loads_late.py")

    assert status == 1, output
    assert "FAILED because of this change:\n  tests/unit/test_loads_late.py::test_broken" in output


def test_a_pass_on_the_second_run_is_recorded_as_such(scratch: Scratch) -> None:
    _write(scratch.path / "tests/unit/test_flaky.py",
           "import os, pathlib\n\n\ndef test_once():\n"
           "    mark = pathlib.Path(os.environ['GATE_CONTROL'], 'mark')\n"
           "    seen = mark.exists()\n    mark.touch()\n    assert seen\n")

    status, output = scratch.gate("--", "tests/unit/test_flaky.py")

    assert status == 0, output
    record = json.loads((scratch.path / ".git/openprogram-gate/passed.jsonl").read_text())
    assert record["second_run"] == ["tests/unit/test_flaky.py::test_once"]


def test_a_record_cut_short_does_not_take_the_next_one_with_it(scratch: Scratch) -> None:
    _write(scratch.path / ".git/openprogram-gate/passed.jsonl", '{"key": "ab')
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")

    assert scratch.gate("--", "openprogram/value.py")[0] == 0

    assert "this change passed at" in scratch.gate("--", "openprogram/value.py")[1]


def test_a_worktree_whose_creation_was_killed_is_made_again(scratch: Scratch) -> None:
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")
    assert scratch.gate("--", "openprogram/value.py")[0] == 0
    (tree,) = (scratch.path.parent / "cache/openprogram-gate").glob("*/tree")
    shutil.rmtree(tree)
    (scratch.path / ".git/worktrees/tree/locked").write_text("initializing")
    _write(scratch.path / "openprogram/value.py", "VALUE = 5\n")

    status, output = scratch.gate("--", "openprogram/value.py")

    assert status == 0, output


# ------------------------------------------------------------ one at a time


def test_two_gates_run_one_after_the_other(scratch: Scratch) -> None:
    (scratch.control / "hold").touch()
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")
    first = scratch.start("--", "openprogram/value.py")
    scratch.wait_for("started")
    _write(scratch.path / "openprogram/other.py", "OTHER = 3\n")
    second = scratch.start("--", "openprogram/other.py")
    assert second.stdout is not None
    assert "waiting, position 1" in second.stdout.readline()
    (scratch.control / "hold").unlink()

    for process in (first, second):
        output, _ = process.communicate(timeout=100)
        assert process.returncode == 0, output

    earlier, later = scratch.runs()
    assert earlier["ended"] <= later["began"]


@pytest.mark.parametrize("number", [signal.SIGKILL, signal.SIGTERM])
def test_a_killed_gate_leaves_neither_the_lock_nor_its_tests(scratch: Scratch, number: signal.Signals) -> None:
    (scratch.control / "hold").touch()
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")
    killed = scratch.start("--", "openprogram/value.py")
    scratch.wait_for("started")
    group = json.loads((scratch.path.parent / "cache/openprogram-gate/running.json").read_text())["group"]
    killed.send_signal(number)
    killed.communicate(timeout=30)
    if number is signal.SIGTERM:
        with pytest.raises((ProcessLookupError, PermissionError)):
            os.killpg(group, 0)

    second = scratch.start("--", "openprogram/value.py")
    assert second.stdout is not None
    while "testing 1 changed file(s)" not in second.stdout.readline():
        assert second.poll() is None
    with pytest.raises((ProcessLookupError, PermissionError)):
        os.killpg(group, 0)
    (scratch.control / "hold").unlink()
    output, _ = second.communicate(timeout=100)

    assert second.returncode == 0, output
    assert len(scratch.runs()) == 1, "the tests of the killed gate did not finish"
