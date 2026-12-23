"""The test gate judges exactly one change and leaves the shared checkout alone.

Each test works in a scratch repository with the real hooks, gate and test
selector; its one contract test writes down what the gate checked out.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

import pytest

if os.name == "nt":
    pytest.skip("the gate holds its lock with fcntl and does not run on Windows", allow_module_level=True)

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
    # Stands in for the counted work: what a file says is over its budget.
    "scripts/testing/perf/__init__.py": "",
    "scripts/testing/perf/__main__.py": (
        "import os, pathlib, sys\n"
        "over = pathlib.Path('openprogram/over.txt')\n"
        "if over.exists():\n"
        "    name, count = over.read_text().strip().rsplit(' ', 1)\n"
        "    count = int(count) + os.getpid() % 3  # moves a little between runs\n"
        "    print(f'{name}\\n    budget 10 (up to 12 passes), now {count}; grew most: a.py read: 9, was 1')\n"
        "    sys.exit(1)\n"),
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
        try:
            output, _ = process.communicate(timeout=100)
        finally:
            process.kill()  # nothing once it ended; its tests end with the next gate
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
    for name in ("PYTHONPATH", "OPENPROGRAM_TEST_PROCESSES", "PYTEST_ADDOPTS", "PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT"):
        monkeypatch.delenv(name, raising=False)
    scratch = Scratch(tmp_path)
    subprocess.run(["git", "init", "--quiet", "-b", "dev", str(scratch.path)], check=True)
    for relative, text in FILES.items():
        _write(scratch.path / relative, text)
    for relative in ("scripts/testing/gate.py", "scripts/testing/affected_tests.py",
                     "scripts/testing/source_facts.py", "scripts/testing/record.py", "scripts/testing/source_units.py",
                     "scripts/testing/executed_code.py", "scripts/testing/record_executed.py",
                     "scripts/testing/in_child/sitecustomize.py", "scripts/git-hooks/pre-commit",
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
    assert scratch.gate("--all-recorded", base)[0] == 1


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
    assert scratch.gate("--all-recorded", base)[0] == 0
    assert scratch.gate("--all-recorded", "side")[0] == 0 and scratch.gate("--all-recorded", "0" * 40)[0] == 1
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


def test_work_over_its_budget_blocks_with_its_numbers_unless_the_parent_does_as_much(scratch: Scratch) -> None:
    """The numbers move a little between two runs; the count is still the same failure."""
    over = "send: files_opened is over its budget"
    scratch.branch("slower", {"openprogram/over.txt": f"{over} 20\n"})
    status, output = scratch.gate("--merge", "slower")
    assert status == 1
    refused = output[output.index("FAILED because of this change"):]
    assert f"{over}\n      budget 10 (up to 12 passes), now 2" in refused
    assert "grew most: a.py read: 9, was 1" in refused

    scratch.commit("openprogram/over.txt", f"{over} 20\n", "Another session's slow change")
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")
    status, output = scratch.gate("--", "openprogram/value.py")
    assert status == 0, output
    assert f"already failing on the parent, not counted:\n  {over}" in output

    # A parent that is over already excuses what it does, not what comes on top.
    _write(scratch.path / "openprogram/over.txt", f"{over} 40\n")
    status, output = scratch.gate("--", "openprogram/over.txt")
    assert status == 1, output
    assert f"FAILED because of this change:\n  {over}" in output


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


#: Fails in the runs whose numbers are given, whatever the code does.
UNSTEADY = """
import os, pathlib


def test_unsteady():
    with open(pathlib.Path(os.environ["GATE_CONTROL"], "unsteady"), "a+") as log:
        log.write("x")
        log.seek(0)
        assert len(log.read()) not in FAILS
"""


def _unsteady_runs(scratch: Scratch) -> int:
    return len((scratch.control / "unsteady").read_text())


def test_what_passes_alone_and_fails_among_others_again_is_held_against_the_parent(scratch: Scratch) -> None:
    test = "tests/unit/test_unsteady.py"
    _write(scratch.path / test, UNSTEADY.replace("FAILS", "(1, 3)"))
    status, output = scratch.gate("--", test)
    assert status == 1 and f"FAILED because of this change:\n  {test}::test_unsteady" in output, output

    # The parent does the same: the fourth run.
    (scratch.control / "unsteady").unlink()
    scratch.commit(test, "from openprogram import other\n" + UNSTEADY.replace("FAILS", "(1, 3, 4)"))
    _write(scratch.path / "openprogram/other.py", "OTHER = 2\n")
    status, output = scratch.gate("--", "openprogram/other.py")
    assert status == 0 and "already failing on the parent, not counted" in output, output
    assert _unsteady_runs(scratch) == 4


def test_a_third_run_that_stops_early_excuses_nothing(scratch: Scratch) -> None:
    test = "tests/unit/test_unsteady.py"
    _write(scratch.path / test, UNSTEADY.replace("import os, pathlib", "import os, pathlib, signal").replace(
        "        assert len(log.read()) not in FAILS",
        "        runs = len(log.read())\n    if runs == 3:\n        os.kill(os.getppid(), signal.SIGKILL)\n    assert runs != 1"))
    status, output = scratch.gate("--", test)
    assert status == 1 and "FAILED because of this change:\n  pytest: exit -9 without naming what failed" in output, output


def test_what_executed_nothing_of_the_change_and_passes_alone_runs_no_third_time(scratch: Scratch) -> None:
    scratch.commit("tests/contracts/repository/test_unsteady.py", UNSTEADY.replace("FAILS", "(2,)"))
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")
    assert scratch.gate("--", "openprogram/value.py")[0] == 0, "it passes and is recorded"
    _write(scratch.path / "openprogram/other.py", "OTHER = 2\n")

    status, output = scratch.gate("--", "openprogram/other.py")

    assert status == 0 and "passed alone, not counted:\n  tests/contracts/repository/test_unsteady.py" in output, output
    assert _unsteady_runs(scratch) == 3


def test_a_test_that_executed_nothing_of_the_change_does_not_run(scratch: Scratch) -> None:
    """Two tests import the module; the record of the first run says which function each executed."""
    scratch.commit("openprogram/pair.py", "def left():\n    return 1\n\n\ndef right():\n    return 2\n")
    for name in ("left", "right"):
        scratch.commit(f"tests/unit/test_{name}.py", (
            "import os, pathlib\n\nfrom openprogram import pair\n\n\ndef test_part():\n"
            "    with open(pathlib.Path(os.environ['GATE_CONTROL'], 'parts'), 'a') as ran:\n"
            f"        ran.write('{name} ')\n    assert pair.{name}()\n"))
    _write(scratch.path / "openprogram/pair.py", "def left():\n    return 3\n\n\ndef right():\n    return 4\n")
    assert scratch.gate("--", "openprogram/pair.py")[0] == 0
    assert sorted(_ran(scratch)) == ["left", "right"]
    scratch.commit("openprogram/pair.py", (scratch.path / "openprogram/pair.py").read_text())
    _write(scratch.path / "openprogram/pair.py", "def left():\n    return 3\n\n\ndef right():\n    return 5\n")

    status, output = scratch.gate("--", "openprogram/pair.py")

    assert status == 0 and _ran(scratch) == ["right"], output
    assert "python tests: 2 chosen, 3 by imports alone; 1 executed changed code, 0 have no usable record" in output


def test_a_test_over_its_time_limit_is_named_and_the_others_are_judged(scratch: Scratch) -> None:
    scratch.commit("pyproject.toml", '[tool.pytest.ini_options]\ntimeout = 3\ntimeout_method = "thread"\n')
    _write(scratch.path / "tests/unit/test_new.py",
           "import os, pathlib, time\n\n\ndef test_first():\n    assert True\n\n\n"
           "def test_hangs():\n    time.sleep(60)\n\n\n"
           "def test_broken():\n    assert False\n\n\n"
           "def test_once():\n"
           "    mark = pathlib.Path(os.environ['GATE_CONTROL'], 'mark')\n"
           "    seen = mark.exists()\n    mark.touch()\n    assert seen\n")

    status, output = scratch.gate("--", "tests/unit/test_new.py")

    assert status == 1, output
    assert "passed alone, not counted:\n  tests/unit/test_new.py::test_once\n" in output
    broken = output.partition("FAILED because of this change:\n")[2]
    assert broken.startswith("  tests/unit/test_new.py::test_broken\n  tests/unit/test_new.py::test_hangs\n") \
        or broken.startswith("  tests/unit/test_new.py::test_hangs\n  tests/unit/test_new.py::test_broken\n")
    assert "without naming" not in output


#: Stands in for a check that reads files and nothing else; notes what it was asked about.
CHECK = """
import os, pathlib, sys

asked = sys.argv[1:]
with open(pathlib.Path(os.environ["GATE_CONTROL"], "checks"), "a") as log:
    print(*asked, file=log)
if pathlib.Path("openprogram/value.py").read_text() != "VALUE = 1\\n":
    print("openprogram/value.py: time.sleep 1, the baseline allows 0")
    sys.exit(1)
"""


def test_what_reads_only_files_is_not_asked_twice_and_the_parent_only_about_what_failed(scratch: Scratch) -> None:
    scratch.commit("scripts/checks/async_blocking.py", CHECK)
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")
    _write(scratch.path / "openprogram/other.py", "OTHER = 3\n")

    status, output = scratch.gate("--", "openprogram/value.py", "openprogram/other.py")

    assert status == 1, output
    assert "FAILED because of this change:\n  openprogram/value.py: time.sleep 1, the baseline allows 0\n" in output
    assert (scratch.control / "checks").read_text().splitlines() == [
        "openprogram/other.py openprogram/value.py", "openprogram/value.py"]
    assert re.search(r"first part took \d+ s with 1 test processes, pytest \d+", output)


# ------------------------------------------------------ after a failed run


#: Two parts of a product with a test each, and a third that is broken on the branch.
PARTS = {f"openprogram/{name}.py": f"{name.upper()} = 1\n" for name in ("one", "two", "three")}
PART_TESTS = {
    f"tests/unit/test_{name}.py": (
        "import os, pathlib\n\nfrom openprogram import NAME\n\n\n"
        "def test_part():\n    with open(pathlib.Path(os.environ['GATE_CONTROL'], 'parts'), 'a') as ran:\n"
        "        ran.write('NAME ')\n    assert NAME.UPPER == 2\n").replace("NAME.UPPER", f"{name}.{name.upper()}").replace("NAME", name)
    for name in ("one", "two", "three")}


@pytest.fixture
def broken(scratch: Scratch) -> Path:
    """A branch that changes three parts and forgot one; its gate has failed once."""
    for name, text in {**PARTS, **{path: text.replace("== 2", ">= 1") for path, text in PART_TESTS.items()},
                       "tests/conftest.py": "", "uv.lock": "one\n"}.items():
        scratch.commit(name, text)
    linked = scratch.branch("side", {
        **{path: text.replace("= 1", "= 2") for path, text in PARTS.items() if "three" not in path},
        "openprogram/three.py": "THREE = 0\n"})
    status, output = scratch.gate("--merge", "side")
    assert status == 1 and "tests/unit/test_three.py::test_part" in output.partition("FAILED because")[2], output
    assert sorted(_ran(scratch)) == ["one", "three", "three", "three", "two"], "the failure again, and on the parent"
    return linked


def _ran(scratch: Scratch) -> list[str]:
    log = scratch.control / "parts"
    ran = log.read_text().split() if log.exists() else []
    log.unlink(missing_ok=True)
    return ran


def _correct(scratch: Scratch, linked: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        _write(linked / name, text)
    assert scratch.git("add", ".", cwd=linked).returncode == 0
    assert scratch.git("commit", "--quiet", "-m", "Correct", cwd=linked).returncode == 0


def test_a_correction_runs_only_what_failed_and_what_it_reaches(scratch: Scratch, broken: Path) -> None:
    contracts = len(scratch.runs())
    _correct(scratch, broken, {"openprogram/three.py": "THREE = 2\n"})

    status, output = scratch.gate("--merge", "side")

    assert status == 0, output
    assert _ran(scratch) == ["three"]
    assert len(scratch.runs()) == contracts + 1, "contracts judge the whole tree, every time"
    assert "proven by earlier runs and not reached since: 2 python" in output
    first, _second = output.split("second part:")
    assert "tests/unit/test_three.py" in first, "what failed runs first"


def test_a_correction_reaches_further_than_the_failure(scratch: Scratch, broken: Path) -> None:
    _correct(scratch, broken, {"openprogram/three.py": "THREE = 2\n", "openprogram/one.py": "ONE = 3\n"})
    assert scratch.gate("--merge", "side")[0] == 0
    assert sorted(_ran(scratch)) == ["one", "three"]


@pytest.mark.parametrize("name", ["uv.lock", "tests/conftest.py"])
def test_a_change_that_can_turn_any_result_runs_everything_again(scratch: Scratch, broken: Path, name: str) -> None:
    _correct(scratch, broken, {"openprogram/three.py": "THREE = 2\n", name: "# another\n"})
    assert scratch.gate("--merge", "side")[0] == 0
    assert sorted(_ran(scratch)) == ["one", "three", "two"]


def test_another_environment_runs_everything_again(scratch: Scratch, broken: Path) -> None:
    for path in (scratch.path / ".git/openprogram-gate/runs").glob("*.json"):
        path.write_text(json.dumps({**json.loads(path.read_text()), "environment": "another Python"}))
    _correct(scratch, broken, {"openprogram/three.py": "THREE = 2\n"})
    assert scratch.gate("--merge", "side")[0] == 0
    assert sorted(_ran(scratch)) == ["one", "three", "two"]


def test_another_node_runs_everything_again(scratch: Scratch, broken: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    node = scratch.path.parent / "node/node"
    _write(node, "#!/bin/sh\necho v0.0.1\n")
    node.chmod(0o755)
    monkeypatch.setenv("PATH", f"{node.parent}{os.pathsep}{os.environ['PATH']}")
    _correct(scratch, broken, {"openprogram/three.py": "THREE = 2\n"})
    assert scratch.gate("--merge", "side")[0] == 0
    assert sorted(_ran(scratch)) == ["one", "three", "two"]


def test_a_file_the_first_part_leaves_is_no_change_in_the_second(scratch: Scratch) -> None:
    scratch.branch("side", {
        "openprogram/value.py": "VALUE = 3\n",
        "tests/unit/test_new.py": "def test_new():\n    open('tests/unit/test_left.py', 'w').write('assert False')\n"})
    status, output = scratch.gate("--merge", "side")
    assert status == 0, output
    assert output.count("changed files: 2\n") == 2 and "test_left" not in output


def test_an_interrupted_run_proves_nothing(scratch: Scratch, monkeypatch: pytest.MonkeyPatch) -> None:
    scratch.branch("side", {"openprogram/value.py": "VALUE = 3\n"})
    (scratch.control / "hold").touch()
    process = scratch.start("--merge", "side")
    scratch.wait_for("started")
    process.send_signal(signal.SIGTERM)
    process.communicate(timeout=60)
    assert not list((scratch.path / ".git/openprogram-gate").glob("runs/*"))
    (scratch.control / "hold").unlink()
    status, output = scratch.gate("--merge", "side")
    assert status == 0 and "proven by earlier runs" not in output


def test_a_failure_in_the_first_part_ends_the_run(scratch: Scratch) -> None:
    base = scratch.head()
    linked = scratch.branch("side", {"openprogram/value.py": "VALUE = 3\n",
                                     "tests/unit/test_new.py": "def test_new():\n    assert False\n"})
    status, output = scratch.gate("--merge", "side")

    assert status == 1 and scratch.head() == base
    assert output.index("failing now: tests/unit/test_new.py::test_new") < output.index("FAILED tests/unit/test_new.py"
                                                                                        ), "named when it happens"
    assert "the rest of the selected tests has not run" in output and "tests/unit/test_value.py" not in output

    # The rest was never proven, so it runs once the first part passes; now the test
    # that uses the changed value is known and is among the first.
    _correct(scratch, linked, {"tests/unit/test_new.py": "def test_new():\n    assert True\n"})
    status, output = scratch.gate("--merge", "side")
    assert status == 0, output
    assert "tests/unit/test_value.py" in output


def test_a_failure_of_the_parent_is_found_out_once(scratch: Scratch) -> None:
    scratch.commit("tests/unit/test_value.py", FILES["tests/unit/test_value.py"].replace("< 10", "< 0"), "Broken on dev")
    for name in ("side", "other"):
        scratch.branch(name, {f"openprogram/{name}.py": f"import openprogram.value  # {name}\n",
                              "tests/unit/test_value.py": (scratch.path / "tests/unit/test_value.py").read_text() + f"# {name}\n"})
    status, output = scratch.gate("--merge", "side")
    assert status == 0 and output.count("running it on the parent") == 1, output
    assert "tests/unit/test_value.py::test_small" in scratch.gate("--status")[1].partition("open defects of dev")[2]
    assert scratch.git("reset", "--quiet", "--hard", "HEAD~1").returncode == 0

    status, output = scratch.gate("--merge", "other")

    assert status == 0, output
    assert "running it on the parent" not in output and "running what failed once more" not in output
    assert "already failing on the parent, not counted:\n  tests/unit/test_value.py::test_small" in output


def test_the_slowest_files_are_listed_with_the_load(scratch: Scratch) -> None:
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")
    _write(scratch.path / "tests/unit/test_slow.py", "import time\n\n\ndef test_slow():\n    time.sleep(0.4)\n")
    assert scratch.gate("--", "openprogram/value.py", "tests/unit/test_slow.py")[0] == 0
    listed = scratch.gate("--status")[1].splitlines()
    assert listed[0].startswith("slowest of 3 measured test files")
    seconds, tests, load, file = listed[1].split()
    assert file == "tests/unit/test_slow.py" and float(seconds) >= 0.4 and tests == "1" and float(load) >= 0


# ----------------------------------------------------------- one run at a time


def test_the_next_run_finds_the_files_the_last_one_compiled(scratch: Scratch, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")  # as the shells of the agents set it
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")
    assert scratch.gate("--", "openprogram/value.py")[0] == 0
    (folder,) = (scratch.path.parent / "cache/openprogram-gate").glob("*/bytecode-*")

    def compiled() -> dict[Path, int]:
        # Where this test is itself run by the gate, what starts its processes stands in a tree of that name too.
        around = str(ROOT).lstrip("/")
        found = {path: path.stat().st_mtime_ns for path in folder.rglob("tree/**/*.pyc") if around not in str(path)}
        assert {"value", "test_value", "test_tree", "affected_tests"} <= {path.name.split(".")[0] for path in found}
        return found

    first = compiled()
    assert not list(folder.parent.glob("tree/**/*.pyc")), "outside the tree, where cleaning does not reach"
    stray = folder / "private/tmp/pytest-1/module.pyc"
    _write(stray, "compiled from a temporary folder")

    _write(scratch.path / "openprogram/value.py", "VALUE = 5\n")
    assert scratch.gate("--", "openprogram/value.py")[0] == 0
    second = compiled()
    again = [path.name.split(".")[0] for path in first if second[path] != first[path]]
    assert again == ["value"], "only the changed file is compiled again"
    assert not stray.exists() and not stray.parent.exists()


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
