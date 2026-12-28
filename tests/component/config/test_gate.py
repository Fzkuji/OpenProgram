"""The test gate judges exactly one change and leaves the shared checkout alone.

Each test works in a scratch repository with the real hooks, gate and test
selector; its one contract test writes down what the gate checked out.
"""

from __future__ import annotations

import hashlib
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

from scripts.testing import gate
from tests.support.copies import copy_folder, remove_folder

if os.name == "nt":
    pytest.skip("the gate holds its lock with fcntl and does not run on Windows", allow_module_level=True)

ROOT = Path(__file__).resolve().parents[3]
needs_lsof = pytest.mark.skipif(shutil.which("lsof") is None, reason="nothing tells what processes use")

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
        time.sleep(0.01)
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
        "open(pathlib.Path(os.environ['GATE_CONTROL'], 'counted'), 'a').write('counted ')\n"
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
        self.control.mkdir(exist_ok=True)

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
        self.commit_files({name: text}, message)

    def commit_files(self, files: dict[str, str], message: str) -> None:
        for name, text in files.items():
            _write(self.path / name, text)
        assert self.git("add", "--", *files).returncode == 0
        done = self.git("commit", "--no-verify", "--quiet", "-m", message, "--", *files)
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
            time.sleep(0.01)


@pytest.fixture(scope="session")
def compiled_packages(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """What Python compiled of its library and of the installed packages, laid out as
    ``PYTHONPYCACHEPREFIX`` lays it out: every scratch repository has a cache of its own,
    and its first gate would compile pytest and the library again."""
    folder = tmp_path_factory.mktemp("compiled-packages")
    for module in list(sys.modules.values()):
        source, compiled = getattr(module, "__file__", None), getattr(module, "__cached__", None)
        if not isinstance(source, str) or not isinstance(compiled, str) or not Path(compiled).is_file():
            continue
        if Path(source).is_relative_to(sys.prefix) or Path(source).is_relative_to(sys.base_prefix):
            target = folder / Path(source).parent.relative_to("/") / Path(compiled).name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(compiled, target)
    return folder


def _git_of_the_tests(patch: pytest.MonkeyPatch) -> None:
    patch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    patch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    for role in ("AUTHOR", "COMMITTER"):
        patch.setenv(f"GIT_{role}_NAME", "test")
        patch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")


@pytest.fixture(scope="session")
def first_commit(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The repository every test starts from, with its hooks installed; each test gets a copy."""
    scratch = Scratch(tmp_path_factory.mktemp("gate"))
    with pytest.MonkeyPatch.context() as patch:
        _git_of_the_tests(patch)
        subprocess.run(["git", "init", "--quiet", "-b", "dev", str(scratch.path)], check=True)
        for relative, text in FILES.items():
            _write(scratch.path / relative, text)
        # The gate and what it imports beside it; the gate would run the checks among the others.
        others = {"always_on_weekly_report", "harness", "layer_check", "live_tests", "update_drill",
                  "worker_responsiveness", "worker_responsiveness_seed"}
        for relative in (*(path.relative_to(ROOT).as_posix() for path in sorted((ROOT / "scripts/testing").glob("*.py"))
                           if path.stem not in others),
                         "scripts/testing/in_child/sitecustomize.py", "scripts/git-hooks/pre-commit",
                         "scripts/git-hooks/post-merge", "scripts/git-hooks/install.sh"):
            (scratch.path / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / relative, scratch.path / relative)
        # Map this scratch repository's synthetic sentinel contracts and package path so default
        # local selection exercises the full gate lifecycle without disabling production scoping.
        selector = scratch.path / "scripts/testing/affected_tests.py"
        marker = '\nif __name__ == "__main__":'
        patch = (
            '\nREPOSITORY_CONTRACT_SCOPES["tests/contracts/repository/test_tree.py"] = ("",)\n'
            'REPOSITORY_CONTRACT_SCOPES["tests/contracts/repository/test_unsteady.py"] = ("",)\n'
            '_WORKER_WORK_PATHS = (*_WORKER_WORK_PATHS, "openprogram/")\n'
        )
        text = selector.read_text(encoding="utf-8")
        assert marker in text
        selector.write_text(text.replace(marker, patch + marker, 1), encoding="utf-8")
        # Tighten polling sleeps inside the scratch copy of gate.py only.
        scratch_gate = scratch.path / "scripts/testing/gate.py"
        gate_text = scratch_gate.read_text(encoding="utf-8")
        gate_text = gate_text.replace("time.sleep(0.5)", "time.sleep(0.02)").replace("time.sleep(0.1)", "time.sleep(0.01)")
        scratch_gate.write_text(gate_text, encoding="utf-8")
        assert scratch.git("add", ".").returncode == 0
        assert scratch.git("commit", "--quiet", "-m", "First").returncode == 0
        asked = subprocess.run([sys.executable, "-I", "-c", gate._ASK_INTERPRETER], check=True, capture_output=True, text=True).stdout
        interpreter_json = scratch.path.parent / "interpreter.json"
        interpreter_json.write_text(asked, encoding="utf-8")
        python = scratch.path / ".venv/bin/python"
        _write(python, (
            '#!/bin/sh\n'
            'case "$1 $2 $3" in\n'
            '  "-I -c "*importlib.metadata*)\n'
            f'    cat "{interpreter_json}"\n'
            '    exit 0\n'
            '    ;;\n'
            'esac\n'
            f'exec "{sys.executable}" "$@"\n'
        ))
        python.chmod(0o755)
        subprocess.run(["sh", str(scratch.path / "scripts/git-hooks/install.sh")], check=True)
        # A gate gives way to everything else, also to the run this test is part of: at that
        # priority most of a test's time on a busy machine would be waiting for a processor.
        nice = scratch.path.parent / "bin/nice"
        _write(nice, '#!/bin/sh\n[ "$1 $2" = "-n 10" ] || exit 9\nshift 2\nexec "$@"\n')
        nice.chmod(0o755)
        node = scratch.path.parent / "bin/node"
        node_ver = subprocess.run([shutil.which("node"), "--version"], capture_output=True, text=True).stdout.strip() if shutil.which("node") else ""
        if node_ver:
            _write(node, f'#!/bin/sh\necho "{node_ver}"\n')
            node.chmod(0o755)
    return scratch.path


def _surroundings(patch: pytest.MonkeyPatch, folder: Path, first_commit: Path) -> None:
    """The variables of a gate that works in ``folder`` and nowhere else."""
    _git_of_the_tests(patch)
    patch.setenv("PATH", f"{first_commit.parent / 'bin'}{os.pathsep}{os.environ['PATH']}")
    patch.setenv("XDG_CACHE_HOME", str(folder / "cache"))
    # pytest removes the folders of earlier runs when it ends, and in the machine's common
    # place those are the thousands of files other runs left there.
    (folder / "pytest").mkdir(exist_ok=True)
    patch.setenv("PYTEST_DEBUG_TEMPROOT", str(folder / "pytest"))
    # The gate uses these two; looking for others and loading them takes half of pytest's start.
    patch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    patch.setenv("PYTEST_PLUGINS", "xdist.plugin,pytest_timeout")
    patch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    patch.setenv("GATE_CONTROL", str(folder / "control"))
    patch.delenv("OPENPROGRAM_SKIP_GATE", raising=False)
    # They belong to the pytest run this test is part of.
    for name in ("PYTHONPATH", "OPENPROGRAM_TEST_PROCESSES", "PYTEST_ADDOPTS", "PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT"):
        patch.delenv(name, raising=False)


def _copy_of(first_commit: Path, folder: Path, compiled_packages: Path) -> Scratch:
    scratch = Scratch(folder)
    copy_folder(first_commit, scratch.path)
    _give_compiled(scratch, compiled_packages)
    return scratch


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_commit: Path, compiled_packages: Path) -> Scratch:
    _surroundings(monkeypatch, tmp_path, first_commit)
    return _copy_of(first_commit, tmp_path, compiled_packages)


def _give_compiled(scratch: Scratch, compiled_packages: Path) -> None:
    """Let the gate's cache of compiled files (scripts/testing/gate.py, CandidateTree) start with the packages'."""
    common = (scratch.path / ".git").resolve()
    folder = scratch.path.parent / "cache/openprogram-gate" / hashlib.sha256(str(common).encode()).hexdigest()[:16] / f"bytecode-{sys.implementation.cache_tag}"
    for root in {sys.prefix, sys.base_prefix}:
        inside = folder / root.lstrip("/")
        shared = compiled_packages / root.lstrip("/")
        shared.mkdir(parents=True, exist_ok=True)
        inside.parent.mkdir(parents=True, exist_ok=True)
        inside.symlink_to(shared)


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


@needs_lsof
def test_a_merge_removes_the_worktree_of_the_branch(scratch: Scratch) -> None:
    linked = scratch.branch("side", {"openprogram/value.py": "VALUE = 3\n"})
    _write(linked / "openprogram/__pycache__/value.cpython-313.pyc", "")
    _write(linked / ".venv/bin/python", "")
    status, output = scratch.gate("--merge", "side")
    assert status == 0 and f"removed the worktree {linked}" in output, output
    assert not linked.exists() and str(linked) not in scratch.git("worktree", "list").stdout
    assert scratch.git("rev-parse", "--verify", "side").returncode == 0, "the branch stays"


@needs_lsof
@pytest.mark.parametrize("name, why", [("notes.txt", "it holds what no commit has: notes.txt"), (None, "a process ")])
def test_a_worktree_somebody_may_need_stays_after_the_merge(scratch: Scratch, name: str | None, why: str) -> None:
    linked = scratch.branch("side", {"openprogram/value.py": "VALUE = 3\n", ".gitignore": FILES[".gitignore"] + "notes.txt\n"})
    worker = None
    if name:
        _write(linked / name, "written by hand, and ignored")    # Git would remove it with the worktree
    else:
        worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(100)"], cwd=linked)
    try:
        status, output = scratch.gate("--merge", "side")
    finally:
        if worker is not None:
            worker.kill()
            worker.wait()
    assert status == 0 and why in output and "git worktree remove" in output, output
    assert (linked / (name or ".git")).exists()


@pytest.fixture
def in_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Whether a worktree with a name outside ASCII is in use while a process started like this runs; in the C locale."""
    checkout = tmp_path / "项目 副本"
    for folder in (checkout, tmp_path / "项目 副本 2"):
        _write(folder / "mod.py", "import sys, time\nprint(flush=True)\ntime.sleep(100)\n")
    monkeypatch.setenv("LC_ALL", "C")

    def ask(*command: str, cwd: Path = tmp_path, **environment: str) -> str | None:
        if not command:
            return gate._used_by_a_process(checkout)
        process = subprocess.Popen([sys.executable, *command], cwd=cwd, env={**os.environ, **environment},
                                   stdout=subprocess.PIPE)
        try:
            assert process.stdout is not None and process.stdout.readline()
            # What this process started itself is over when it asks, so ask as another one.
            told = subprocess.run([sys.executable, "-c", "import sys; from pathlib import Path; from scripts.testing import gate; "
                                   "print(gate._used_by_a_process(Path(sys.argv[1])))", str(checkout)],
                                  cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"},
                                  capture_output=True, text=True)
            assert told.returncode == 0, told.stderr
            return None if told.stdout.strip() == "None" else told.stdout.strip()
        finally:
            process.kill()
            process.communicate()

    ask.checkout = checkout
    return ask


SLEEP = "print(flush=True); import time; time.sleep(100)"


@needs_lsof
def test_a_worktree_is_in_use_by_what_works_in_it_or_was_started_from_it(in_use, tmp_path: Path) -> None:
    checkout = in_use.checkout
    assert in_use("-c", SLEEP, cwd=checkout) == "a process works in it"
    assert in_use("-c", "held = open('项目 副本/mod.py'); " + SLEEP) == "a process works in it"
    assert in_use(str(checkout / "mod.py")) == "a process was started from it"
    assert in_use("-c", SLEEP, PYTHONPATH=f"{tmp_path}{os.pathsep}{checkout}") == "a process was started from it"

    beside = tmp_path / "项目 副本 2"
    assert in_use("mod.py", cwd=beside, OLDPWD=str(checkout)) is None


def test_a_worktree_stays_when_nothing_tells_who_uses_it(in_use, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unknown = "nothing tells whether a process uses it"
    tools = tmp_path / "tools"
    tools.mkdir()
    monkeypatch.setenv("PATH", str(tools))
    assert in_use() == unknown, "there is no lsof"
    for name in ("lsof", "ps"):
        _write(tools / name, "#!/bin/sh\nexit 1\n")
        (tools / name).chmod(0o755)
    assert in_use() == unknown, "lsof says nothing"


def test_the_status_names_worktrees_whose_work_is_in_dev(scratch: Scratch) -> None:
    made = {name: scratch.branch(name, {f"openprogram/{name}.py": "X = 1\n"}) for name in ("merged", "recent", "open", "dirty")}
    for name in ("merged", "recent", "dirty"):
        assert scratch.git("merge", "--quiet", "--no-edit", name).returncode == 0
    _write(made["dirty"] / "openprogram/new.py", "X = 1\n")
    for name in ("merged", "open", "dirty"):
        log = scratch.git("rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD", cwd=made[name]).stdout.strip()
        os.utime(log, (time.time() - 3 * 86400,) * 2)
    status, output = scratch.gate("--status")
    assert status == 0
    assert re.findall(r"git worktree remove (.+)", output) == [str(made["merged"])], output
    assert all(path.exists() for path in made.values())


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


def test_a_merge_is_tested_again_when_dev_changed_a_test_that_judged_it(scratch: Scratch) -> None:
    scratch.branch("side", {"openprogram/value.py": "VALUE = 13\n"})
    small = FILES["tests/unit/test_value.py"]
    scratch.commit("tests/unit/test_value.py", small.replace("< 10", "< 20"))
    text = scratch.control / "text"
    text.write_text(small)
    (scratch.control / "move-dev").write_text(
        f"cp '{text}' tests/unit/test_value.py && git commit --no-verify --quiet -m Meanwhile -- tests/unit/test_value.py")
    base = scratch.head()

    status, output = scratch.gate("--merge", "side")

    assert status == 1, output
    assert "dev has changed tests of it since: tests/unit/test_value.py" in output
    assert "FAILED because of this change:\n  tests/unit/test_value.py::test_small" in output
    assert scratch.git("rev-parse", "HEAD~1").stdout.strip() == base


def test_a_merge_that_waited_is_tested_on_dev_as_it_is_then(scratch: Scratch) -> None:
    (scratch.control / "hold").touch()
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\n")
    first = scratch.start("--", "openprogram/value.py")
    scratch.wait_for("started")
    scratch.branch("side", {"openprogram/new.py": "NEW = 1\n"})
    second = scratch.start("--merge", "side")
    assert second.stdout is not None
    assert "waiting, position 1" in second.stdout.readline()
    scratch.commit("openprogram/other.py", "OTHER = 7\n", "Meanwhile")
    (scratch.control / "hold").unlink()
    for process in (first, second):
        output, _ = process.communicate(timeout=100)
        assert process.returncode == 0, output
    assert scratch.runs()[-1]["files"]["openprogram/other.py"] == "OTHER = 7\n", "tested together with what came meanwhile"
    assert "moved during the run" not in output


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


def test_the_work_is_counted_when_nothing_else_runs(scratch: Scratch) -> None:
    scratch.branch("slower", {
        "openprogram/over.txt": "send: files_opened is over its budget 20\n",
        "tests/unit/test_long.py": "import os, pathlib, time\n\n\ndef test_long():\n"
                                   "    counted = open(pathlib.Path(os.environ['GATE_CONTROL'], 'counted'), 'a', buffering=1)\n"
                                   "    counted.write('begin\\n')\n    time.sleep(0.25)\n    counted.write('end\\n')\n"})
    status, output = scratch.gate("--merge", "slower")
    assert status == 1 and "FAILED because of this change:\n  send: files_opened is over its budget" in output, output
    assert (scratch.control / "counted").read_text().split() == ["counted", "begin", "end", "counted", "counted"], (
        "first, once more, and on the parent")
    assert "tests/unit/test_long.py" in _kept(scratch)["passed"]["python"], "the tests ran to their end meanwhile"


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


def test_only_the_failed_tests_run_again_also_where_the_parent_lacks_one(scratch: Scratch) -> None:
    """pytest-xdist runs nothing and says nothing when one of the tests it is given does not exist."""
    noted = ("import os, pathlib\n\nfrom openprogram.value import VALUE\n\n\n"
             "def note(name):\n    open(pathlib.Path(os.environ['GATE_CONTROL'], 'parts'), 'a').write(name + ' ')\n\n\n"
             "def test_passes():\n    note('passes')\n\n\ndef test_old():\n    note('old')\n    assert VALUE < 0\n")
    scratch.commit("tests/unit/test_mixed.py", noted)
    _write(scratch.path / "tests/unit/test_mixed.py", noted + "\n\ndef test_added():\n    note('added')\n    assert VALUE < 0\n")

    status, output = scratch.gate("--", "tests/unit/test_mixed.py")

    assert status == 1, output
    assert "already failing on the parent, not counted:\n  tests/unit/test_mixed.py::test_old\n" in output
    assert "FAILED because of this change:\n  tests/unit/test_mixed.py::test_added\n" in output
    assert sorted(_ran(scratch)) == ["added", "added", "old", "old", "old", "passes"]

    status, output = scratch.gate("--", "tests/unit/test_mixed.py")
    assert status == 1 and "FAILED because of this change:\n  tests/unit/test_mixed.py::test_added\n" in output, "nothing was corrected"


def test_a_failed_test_that_cannot_be_found_again_is_not_excused(scratch: Scratch) -> None:
    _write(scratch.path / "tests/unit/test_gone.py",
           "import os, pathlib\n\nmark = pathlib.Path(os.environ['GATE_CONTROL'], 'mark')\n"
           "if not mark.exists():\n    def test_gone():\n        mark.touch()\n        assert False\n")
    status, output = scratch.gate("--", "tests/unit/test_gone.py")
    assert status == 1 and "FAILED because of this change:\n  tests/unit/test_gone.py::test_gone" in output, output


def test_what_an_earlier_test_leaves_in_the_process_is_found_although_the_test_passes_alone(scratch: Scratch) -> None:
    _write(scratch.path / "openprogram/value.py", "VALUE = 3\nkept = []\n")
    _write(scratch.path / "tests/unit/test_leaves.py",
           "from openprogram import value\n\n\ndef test_fills():\n    value.kept.append(1)\n\n\n"
           "def test_expects_nothing():\n    assert not value.kept\n")
    status, output = scratch.gate("--", "openprogram/value.py", "tests/unit/test_leaves.py")
    assert status == 1, output
    assert "ran it after the tests that had run before it" in output
    assert "FAILED because of this change:\n  tests/unit/test_leaves.py::test_expects_nothing" in output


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
    scratch.commit("pyproject.toml", '[tool.pytest.ini_options]\ntimeout = 1\ntimeout_method = "thread"\n')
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

    # What took less than a second is not in the line of the times.
    _write(scratch.path / "tests/unit/test_new.py", "import time\n\n\ndef test_takes_a_second():\n    time.sleep(1)\n")
    status, output = scratch.gate("--", "openprogram/value.py", "openprogram/other.py", "tests/unit/test_new.py")

    assert status == 1, output
    assert "FAILED because of this change:\n  openprogram/value.py: time.sleep 1, the baseline allows 0\n" in output
    assert (scratch.control / "checks").read_text().splitlines() == [
        "openprogram/other.py openprogram/value.py", "openprogram/value.py"]
    assert re.search(r"the tests took \d+ s with 1 test processes, what fails soonest was through after \d+ s, .*pytest \d+", output)


# ------------------------------------------------------ after a failed run


#: Two parts of a product with a test each, and a third that is broken on the branch.
PARTS = {f"openprogram/{name}.py": f"{name.upper()} = 1\n" for name in ("one", "two", "three")}
PART_TESTS = {
    f"tests/unit/test_{name}.py": (
        "import os, pathlib\n\nfrom openprogram import NAME\n\n\n"
        "def test_part():\n    with open(pathlib.Path(os.environ['GATE_CONTROL'], 'parts'), 'a') as ran:\n"
        "        ran.write('NAME ')\n    assert NAME.UPPER == 2\n").replace("NAME.UPPER", f"{name}.{name.upper()}").replace("NAME", name)
    for name in ("one", "two", "three")}


@pytest.fixture(scope="session")
def failed_once(tmp_path_factory: pytest.TempPathFactory, first_commit: Path, compiled_packages: Path) -> Path:
    """A branch that changes three parts and forgot one, after its first gate, which failed.

    What a gate leaves names its folders, so the tests that go on from here do it in the
    same place, one after the other; ``kept`` is how the gate left it."""
    folder = tmp_path_factory.mktemp("failed-once")
    (folder / "used").mkdir()
    with pytest.MonkeyPatch.context() as patch:
        _surroundings(patch, folder / "used", first_commit)
        scratch = _copy_of(first_commit, folder / "used", compiled_packages)
        scratch.commit_files({
            **PARTS, **{path: text.replace("== 2", ">= 1") for path, text in PART_TESTS.items()},
            "tests/conftest.py": "", "uv.lock": "one\n",
        }, "Three passing parts")
        scratch.branch("side", {
            **{path: text.replace("= 1", "= 2") for path, text in PARTS.items() if "three" not in path},
            "openprogram/three.py": "THREE = 0\n"})
        status, output = scratch.gate("--merge", "side")
        assert status == 1 and "tests/unit/test_three.py::test_part" in output.partition("FAILED because")[2], output
        assert sorted(_ran(scratch)) == ["one", "three", "three", "three", "two"], "the failure again, and on the parent"
    (folder / "used").rename(folder / "kept")
    return folder


@pytest.fixture
def broken(monkeypatch: pytest.MonkeyPatch, first_commit: Path, failed_once: Path) -> tuple[Scratch, Path]:
    """Restore both worktrees and the first gate's records at their original paths."""
    used = failed_once / "used"
    remove_folder(used)
    copy_folder(failed_once / "kept", used)
    _surroundings(monkeypatch, used, first_commit)
    return Scratch(used), used / "side"


def _ended(scratch: Scratch) -> list[str]:
    """The test files of the last run, in the order they ended."""
    (progress,) = (scratch.path.parent / "cache/openprogram-gate").glob("*/progress")
    return [line["file"] for line in map(json.loads, progress.read_text().splitlines()) if "file" in line]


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


def test_a_correction_runs_only_what_failed_and_what_it_reaches(broken: tuple[Scratch, Path]) -> None:
    scratch, linked = broken
    contracts = len(scratch.runs())
    _correct(scratch, linked, {"openprogram/three.py": "THREE = 2\n"})

    status, output = scratch.gate("--merge", "side")

    assert status == 0, output
    assert _ran(scratch) == ["three"]
    assert len(scratch.runs()) == contracts + 1, "contracts judge the whole tree, every time"
    assert "proven by earlier runs and not reached since: 2 python" in output
    assert _ended(scratch) == ["tests/unit/test_three.py", "tests/contracts/repository/test_tree.py"], "what failed runs first"


def test_a_correction_reaches_further_than_the_failure(broken: tuple[Scratch, Path]) -> None:
    scratch, linked = broken
    _correct(scratch, linked, {"openprogram/three.py": "THREE = 2\n", "openprogram/one.py": "ONE = 3\n"})
    assert scratch.gate("--merge", "side")[0] == 0
    assert sorted(_ran(scratch)) == ["one", "three"]


@pytest.mark.parametrize("name", ["uv.lock", "tests/conftest.py"])
def test_a_change_that_can_turn_any_result_runs_everything_again(broken: tuple[Scratch, Path], name: str) -> None:
    scratch, linked = broken
    _correct(scratch, linked, {"openprogram/three.py": "THREE = 2\n", name: "# another\n"})
    assert scratch.gate("--merge", "side")[0] == 0
    assert sorted(_ran(scratch)) == ["one", "three", "two"]


def test_another_environment_runs_everything_again(broken: tuple[Scratch, Path]) -> None:
    scratch, linked = broken
    for path in (scratch.path / ".git/openprogram-gate/runs").glob("*.json"):
        path.write_text(json.dumps({**json.loads(path.read_text()), "environment": "another Python"}))
    _correct(scratch, linked, {"openprogram/three.py": "THREE = 2\n"})
    assert scratch.gate("--merge", "side")[0] == 0
    assert sorted(_ran(scratch)) == ["one", "three", "two"]


def test_another_node_runs_everything_again(broken: tuple[Scratch, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    scratch, linked = broken
    node = scratch.path.parent / "node/node"
    _write(node, "#!/bin/sh\necho v0.0.1\n")
    node.chmod(0o755)
    monkeypatch.setenv("PATH", f"{node.parent}{os.pathsep}{os.environ['PATH']}")
    _correct(scratch, linked, {"openprogram/three.py": "THREE = 2\n"})
    assert scratch.gate("--merge", "side")[0] == 0
    assert sorted(_ran(scratch)) == ["one", "three", "two"]


def test_a_file_a_test_leaves_is_no_change(scratch: Scratch) -> None:
    linked = scratch.branch("side", {
        "openprogram/value.py": "VALUE = 3\n",
        "tests/unit/test_new.py": "def test_new():\n    open('tests/unit/test_left.py', 'w').write('assert False')\n"})
    status, output = scratch.gate("--merge", "side")
    assert status == 0, output
    assert output.count("changed files: 2\n") == 1 and "test_left" not in output
    assert scratch.git("worktree", "add", "--quiet", str(linked), "side").returncode == 0  # it went with the merge
    _write(linked / "openprogram/value.py", "VALUE = 5\n")
    assert scratch.git("commit", "--quiet", "-am", "Again", cwd=linked).returncode == 0
    status, output = scratch.gate("--merge", "side")
    assert status == 0 and "changed files: 1\n" in output and "test_left" not in output, output


#: Ends only when it is allowed to.
HOLDS = """
import os, pathlib, time

from openprogram.value import VALUE


def test_holds():
    control = pathlib.Path(os.environ["GATE_CONTROL"])
    (control / "holding").touch()
    with open(control / "parts", "a") as ran:
        ran.write("holds ")
    while not (control / "go").exists():
        time.sleep(0.01)
    assert VALUE
"""


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGKILL])
def test_an_interrupted_run_proves_what_had_passed_and_nothing_else(scratch: Scratch, number: signal.Signals) -> None:
    scratch.commit("tests/unit/test_wait.py", HOLDS)
    scratch.commit("tests/unit/test_one.py", PART_TESTS["tests/unit/test_one.py"].replace("== 2", ">= 1"))
    scratch.commit("openprogram/one.py", PARTS["openprogram/one.py"])
    scratch.branch("side", {"openprogram/value.py": "VALUE = 3\n", "openprogram/one.py": "ONE = 2\n"})
    process = scratch.start("--merge", "side")
    scratch.wait_for("holding")
    # After SIGKILL nothing is written any more: what the gate wrote on the way counts.
    place, written = ((scratch.path / ".git/openprogram-gate/runs", '"tests/unit/test_one.py": "') if number is signal.SIGKILL
                      else (scratch.path.parent / "cache/openprogram-gate", '"file": "tests/unit/test_one.py"'))
    deadline = time.monotonic() + 60
    while not any(written in path.read_text() for path in (*place.glob("*.json"), *place.glob("*/progress"))):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    process.send_signal(number)
    process.communicate(timeout=90)
    assert sorted(_ran(scratch)) == ["holds", "one"]
    (scratch.control / "go").touch()

    status, output = scratch.gate("--merge", "side")

    assert status == 0, output
    assert re.search(r"proven by earlier runs and not reached since: \d python", output), output
    assert _ran(scratch) == ["holds"], "the file that had not ended, and not the one that had passed"


def test_a_failure_in_what_runs_first_ends_the_run_and_the_next_one_goes_on_from_there(scratch: Scratch) -> None:
    scratch.commit("tests/unit/test_wait.py", HOLDS)
    base = scratch.head()
    # More tests lead to the value than are counted among the first.
    linked = scratch.branch("side", {"openprogram/value.py": "VALUE = 3\n",
                                     "tests/unit/test_new.py": "def test_new():\n    assert False\n",
                                     "tests/unit/test_good.py": "import os, pathlib\n\n\ndef test_good():\n"
                                     "    open(pathlib.Path(os.environ['GATE_CONTROL'], 'parts'), 'a').write('good ')\n"})
    status, output = scratch.gate("--merge", "side")

    assert status == 1 and scratch.head() == base
    assert output.index("failing now: tests/unit/test_new.py::test_new") < output.index("FAILED tests/unit/test_new.py"
                                                                                        ), "named when it happens"
    assert "the rest of the selected tests has not run" in output
    assert "tests/unit/test_wait.py" not in _kept(scratch)["passed"]["python"], "it was still running"
    assert _kept(scratch)["failed"] == ["tests/unit/test_new.py"]
    assert "tests/unit/test_new.py" not in _kept(scratch)["passed"]["python"]
    assert sorted(_ran(scratch)) == ["good", "holds"]
    (scratch.control / "go").touch()

    _correct(scratch, linked, {"tests/unit/test_new.py": "def test_new():\n    assert True\n"})
    status, output = scratch.gate("--merge", "side")
    assert status == 0, output
    assert _ran(scratch) == ["holds"], "what had passed and is not reached by the correction does not run"


def _kept(scratch: Scratch) -> dict:
    return json.loads(max((scratch.path / ".git/openprogram-gate/runs").glob("*.json")).read_text())


def test_a_failure_of_the_parent_is_found_out_once(scratch: Scratch) -> None:
    scratch.commit("tests/unit/test_value.py", FILES["tests/unit/test_value.py"].replace("< 10", "< 0"), "Broken on dev")
    for name in ("side", "other"):
        scratch.branch(name, {f"openprogram/{name}.py": f"import openprogram.value  # {name}\n",
                              "tests/unit/test_value.py": (scratch.path / "tests/unit/test_value.py").read_text() + f"# {name}\n"})
    status, output = scratch.gate("--merge", "side")
    assert status == 0 and output.count("ran it on the parent") == 1, output
    assert "tests/unit/test_value.py::test_small" in scratch.gate("--status")[1].partition("open defects of dev")[2]
    assert scratch.git("reset", "--quiet", "--hard", "HEAD~1").returncode == 0

    status, output = scratch.gate("--merge", "other")

    assert status == 0, output
    assert "ran it on the parent" not in output and "ran what failed once more" not in output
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


def test_the_tests_write_to_the_disk_in_memory_which_is_gone_afterwards(
        scratch: Scratch, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTEST_DEBUG_TEMPROOT")     # a gate started by a person has no place of its own for pytest
    disk = scratch.path.parent / "disk"
    module = scratch.path / "scripts/testing/memory_disk.py"
    scratch.commit("scripts/testing/memory_disk.py", module.read_text(encoding="utf-8") + (
        "\n\nclass Folder(SharedMemoryFolder):\n    def make(self, size):\n        self.folder.mkdir()\n\n\n"
        f"disk_of_this_machine = lambda: Folder(Path({str(disk)!r}))\n"
        "free_memory = lambda: LARGEST\nnearly_full = lambda folder: False\n"))
    _write(scratch.path / "tests/unit/test_new.py",
           "import os, pathlib, tempfile\n\n\ndef test_new(tmp_path):\n"
           "    places = f'{tempfile.gettempdir()}\\n{tmp_path}'\n"
           "    pathlib.Path(os.environ['GATE_CONTROL'], 'places').write_text(places)\n")

    status, output = scratch.gate("--", "tests/unit/test_new.py")

    assert status == 0, output
    folder, tmp_path = (scratch.control / "places").read_text().splitlines()
    assert Path(folder) == disk
    assert Path(tmp_path).is_relative_to(disk.resolve())
    assert not disk.exists()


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
    ((group, _started),) = json.loads((scratch.path.parent / "cache/openprogram-gate/running.json").read_text())["groups"]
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
