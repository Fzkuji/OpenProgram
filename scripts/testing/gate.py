"""Run the affected tests for exactly one change before it enters ``dev``.

Usage (from the repository root):

    python -m scripts.testing.gate -- a.py b.py   # HEAD plus these paths, then commit them
    python -m scripts.testing.gate --merge BRANCH # test the merge, then fast-forward dev to it
    python -m scripts.testing.gate --unrecorded REV  # commits since REV without a recorded run
    python -m scripts.testing.gate --all-recorded REV  # exit 0 when every commit since REV has one
    python -m scripts.testing.gate --status       # the slowest test files, what fails on dev itself, and
                                                  # the worktrees whose work is in dev

The change is built with Git plumbing from a temporary index, checked out into
a worktree of its own (``~/.cache/openprogram-gate/<repository>/tree``) and
tested there, so other sessions' files in the shared checkout are neither
tested nor touched, and no index lock is held while tests run. One gate runs at a time
on a machine. A pass is recorded in ``<git common dir>/openprogram-gate/`` under
a hash of the changed blobs: an unrelated commit keeps the record valid,
another change to the same file does not.

A run begins with the counted work; then all other commands go on side by
side (affected_tests.py). Contracts,
changed tests, what failed in the last run of this change, the tests that
executed the change most directly and the short checks go first; when they are
through and the change broke one of them, the run is stopped. What fails is
run again by itself while the rest goes on: see ``Judge``. What fails on the
parent as well is noted under the parent's tree and not tried again there.

What a run finds out is kept for a week beside the records, by the tree it
tested, and written while it goes on, so an interrupted run counts too. The
next run leaves out a file that passed there and that the difference to that
tree does not reach; a changed ``conftest.py``, lockfile, Python, Node or
installed package makes everything run.

After a merge the worktree of the branch is removed, unless something in it
exists nowhere else or a process uses it; then the command is printed.

The pre-commit hook calls ``--check-staged``, which only looks the record up.
It reports a missing one and lets the commit through, unless this repository
refuses such commits: ``git config openprogram-gate.refuse true``.
``OPENPROGRAM_SKIP_GATE='<reason>'`` records why a commit goes without a run.

Exit status: 0 passed or let through, 1 tests failed or the merge was refused,
2 the gate could not judge, 3 a commit refused by the hook. Python exits 1 on
an unhandled error, so the hook only blocks on 3.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

from scripts.testing import file_facts, memory_disk, processors

TRUNK = "dev"
PASSED, FAILED, NOT_JUDGED, REFUSED = 0, 1, 2, 3
SKIP_VARIABLE = "OPENPROGRAM_SKIP_GATE"
REFUSE_SETTING = "openprogram-gate.refuse"
# Changes only here need no record: docs keep their own check in the hook.
EXEMPT = ("docs/", "drafts/", "plans/", "website/")
# How often a merge is rebuilt because dev moved while it was tested.
REBUILDS = 3
# affected_tests.py keeps what tsc found, by content, in the folder this names.
TYPESCRIPT_STATE = "OPENPROGRAM_TYPESCRIPT_STATE"
PROCESSES = "OPENPROGRAM_TEST_PROCESSES"  # affected_tests.py's limits
XDIST_PROCESSES = "PYTEST_XDIST_AUTO_NUM_WORKERS"  # what `-n auto` means
LISTED = 20
SLOWEST = 10
# Inherited from a hook or a shell, these would redirect Git from the
# repository, index or worktree each command names.
_GIT_LOCATION = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX",
)
LIMITS = ("Not judged here: the own checks of apps/desktop and apps/mobile, "
          "and whether two changes that passed separately pass together.")


class GateError(Exception):
    """The gate cannot judge this change; the message says why."""


# ---------------------------------------------------------------------- git


def _git(root: Path, *arguments: str, stdin: str | None = None, env: dict[str, str] | None = None,
         check: bool = True) -> subprocess.CompletedProcess[str]:
    # Without optional locks `git status` leaves the shared index alone.
    done = subprocess.run(
        ["git", "--no-optional-locks", *arguments], cwd=root, input=stdin, capture_output=True,
        encoding="utf-8", errors="surrogateescape", env={**os.environ, **(env or {})},
    )
    if check and done.returncode != 0:
        raise GateError(f"git {arguments[0]} failed: {done.stderr.strip() or done.returncode}")
    return done


def _out(root: Path, *arguments: str) -> str:
    return _git(root, *arguments).stdout.strip()


def _names(output: str) -> list[str]:
    return [name for name in output.split("\0") if name]


def _common_dir(root: Path) -> Path:
    return Path(_out(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def _entries(raw: str) -> list[tuple[str, str]]:
    """``(path, "old-mode new-mode old-blob new-blob")`` for ``--raw -z --no-renames`` output."""
    fields = _names(raw)
    return sorted((path, meta.lstrip(":").rsplit(" ", 1)[0]) for meta, path in zip(fields[::2], fields[1::2]))


def entries_between(root: Path, parent: str, commit: str) -> list[tuple[str, str]]:
    return _entries(_out(root, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", parent, commit))


def staged_entries(root: Path) -> list[tuple[str, str]]:
    """The change about to be committed; with ``git commit -- <paths>`` Git shows the hook only those paths."""
    return _entries(_out(root, "diff-index", "--cached", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", "HEAD"))


def change_key(entries: list[tuple[str, str]]) -> str:
    """Names one change by what it does to each file, not by the commit it sits on."""
    text = "".join(f"{meta} {path}\0" for path, meta in sorted(entries))
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def is_exempt(entries: list[tuple[str, str]]) -> bool:
    return all(path.startswith(EXEMPT) for path, _meta in entries)


# ------------------------------------------------------------------ records


def _store(common: Path) -> Path:
    return common / "openprogram-gate"


def _read(common: Path, name: str) -> dict[str, dict]:
    """The last record of each key in one of the append-only files."""
    records: dict[str, dict] = {}
    try:
        text = (_store(common) / name).read_text(encoding="utf-8")
    except FileNotFoundError:
        return records
    for line in text.splitlines():
        try:
            record = json.loads(line)
            records[record["key"]] = record
        except (ValueError, KeyError, TypeError):
            continue  # a line cut short by a full disk or a killed process
    return records


def _append(common: Path, name: str, record: dict) -> None:
    _store(common).mkdir(exist_ok=True)
    with (_store(common) / name).open("ab+") as stream:
        # A line cut short earlier must not take this record with it.
        if stream.seek(0, os.SEEK_END):
            stream.seek(-1, os.SEEK_END)
            cut_short = stream.read() != b"\n"
        else:
            cut_short = False
        stream.write((("\n" if cut_short else "") + json.dumps(record) + "\n").encode())


# Git keeps the unnamed commit of a gate for two weeks.
RUNS_KEPT, RUNS_DAYS, RUNS_COMPARED = 20, 7, 6


def _earlier_runs(common: Path, environment: str, change: dict) -> list[dict]:
    """The last runs in this environment, newest first, for ``affected_tests --earlier``."""
    runs = []
    for path in sorted((_store(common) / "runs").glob("*.json"), reverse=True):
        try:
            run = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if run["environment"] != environment or time.time() - path.stat().st_mtime > RUNS_DAYS * 86_400:
            continue
        # The last run of the same branch, or of named paths that share a file: its failures come first.
        run["same_change"] = not any(later["same_change"] for later in runs) and (
            run["change"]["branch"] == change["branch"] if change["branch"] else
            not run["change"]["branch"] and bool(set(run["change"]["files"]) & set(change["files"])))
        runs.append(run)
        if len(runs) == RUNS_COMPARED:
            break
    return runs


def _keep_run(common: Path, run: dict) -> None:
    """Written again and again while a run goes on: a test file that has passed is proven, whatever
    becomes of the run. One that found out nothing yet does not take the place of another."""
    if not (run["failed"] or any(run["passed"].values())):
        return
    folder = _store(common) / "runs"
    folder.mkdir(parents=True, exist_ok=True)
    partial = folder / f"{run['id']}.partial"
    partial.write_text(json.dumps(run), encoding="utf-8")
    partial.replace(partial.with_suffix(".json"))
    for old in sorted(folder.glob("*.json"))[:-RUNS_KEPT]:
        old.unlink(missing_ok=True)


def _keep_durations(common: Path, durations: dict[str, list[float]], load: float) -> None:
    """The last measured seconds of each test file, with the load they were measured under."""
    path = _store(common) / "durations.json"
    kept = _durations(common)
    kept.update({file: {"seconds": seconds, "tests": tests, "load": round(load, 1), "time": _now()}
                 for file, (seconds, tests) in durations.items()})
    path.parent.mkdir(exist_ok=True)
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(kept, indent=0), encoding="utf-8")
    partial.replace(path)


def _durations(common: Path) -> dict[str, dict]:
    try:
        return json.loads((_store(common) / "durations.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


class OpenDefects:
    """What fails on the parent itself, so that each branch does not find it out again."""

    FILE = "parent-failures.jsonl"

    def __init__(self, common: Path, tree: str, environment: str) -> None:
        self.common = common
        self.tree = tree
        self.key = f"{tree} {environment}"
        self.names: dict[str, str] = _read(common, self.FILE).get(self.key, {}).get("names", {})

    @staticmethod
    def _place(failed: dict) -> str:
        from scripts.testing.affected_tests import _label

        return f"{failed['directory']} {_label(failed['command'])}: "

    def without(self, failed: dict) -> tuple[dict | None, list[str]]:
        """The failed command less what is known to fail, or None when that was all; and what is known."""
        place = self._place(failed)
        listed = [name for name in failed["failures"] if place + name in self.names]
        if not failed["complete"] or not listed:
            return failed, []
        fresh = [name for name in failed["failures"] if name not in listed]
        files = [file for file in failed["files"] if any(name == file or name.startswith(f"{file}:") for name in fresh)]
        return ({**failed, "failures": fresh, "files": files} if fresh else None), listed

    def add(self, failed: dict, names: list[str]) -> None:
        if names:
            self.names.update(dict.fromkeys((self._place(failed) + name for name in names), _now()))
            _append(self.common, self.FILE, {"key": self.key, "tree": self.tree, "time": _now(), "names": self.names})


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


# --------------------------------------------------------------- candidates


def commit_of_paths(root: Path, named: list[str]) -> tuple[str, str, list[str]]:
    """``(parent, commit, files)``: HEAD plus the named paths as they are on disk.

    Takes what ``git commit -- <paths>`` would take: under a named folder only
    files Git knows, so another session's new file there stays out. A new file
    named itself is included.
    """
    head = _out(root, "rev-parse", "HEAD")
    with tempfile.TemporaryDirectory(prefix="openprogram-gate-") as folder:
        index = {"GIT_INDEX_FILE": str(Path(folder) / "index")}
        _git(root, "read-tree", head, env=index)
        files: set[str] = set()
        for path in named:
            absolute = Path(os.path.abspath(path))
            absolute = absolute.parent.resolve() / absolute.name
            try:
                relative = absolute.relative_to(root).as_posix()
            except ValueError:
                raise GateError(f"{path} is outside {root}") from None
            listing = ("--literal-pathspecs", "ls-files", "-z", "--", relative)
            found = {*_names(_git(root, *listing).stdout), *_names(_git(root, *listing, env=index).stdout)}
            if not found and (absolute.is_file() or absolute.is_symlink()):
                found = {relative}
            if not found:
                raise GateError(f"{path} matches no file known to Git; name new files one by one")
            files |= found
        _git(root, "update-index", "--add", "--remove", "--replace", "-z", "--stdin",
             stdin="".join(f"{name}\0" for name in sorted(files)), env=index)
        tree = _git(root, "write-tree", env=index).stdout.strip()
    # Never enters a branch: the real commit is made by the author afterwards.
    identity = {f"GIT_{role}_{field}": value for role in ("AUTHOR", "COMMITTER")
                for field, value in (("NAME", "openprogram gate"), ("EMAIL", "gate@localhost"))}
    commit = _git(root, "commit-tree", tree, "-p", head, "-m", "Gate candidate", env=identity).stdout.strip()
    return head, commit, sorted(files)


def commit_of_merge(root: Path, parent: str, tip: str, branch: str, message: str) -> str:
    done = _git(root, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", parent, tip, check=False)
    fields = _names(done.stdout)
    if done.returncode == 1:
        raise GateError(f"{branch} conflicts with {TRUNK} in:\n  " + "\n  ".join(fields[1:])
                        + f"\nmerge {TRUNK} into {branch} first")
    if done.returncode != 0:
        raise GateError(f"git merge-tree failed: {done.stderr.strip()}")
    return _git(root, "commit-tree", fields[0], "-p", parent, "-p", tip, "-m", message).stdout.strip()


# ------------------------------------------------------- one run at a time


def cache_root() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "openprogram-gate"


def _try_lock(path: Path, flags: int = os.O_RDWR | os.O_CREAT) -> int | None:
    import fcntl  # not on Windows, where neither instance is developed

    descriptor = os.open(path, flags, 0o644)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(descriptor)
        return None
    return descriptor


def _waiting_before(queue: Path, ticket: str) -> int:
    """Live runs that asked earlier. A ticket nobody holds locked belongs to a run that ended."""
    ahead = 0
    for path in sorted(queue.glob("*.ticket")):
        if path.name >= ticket:
            break
        try:
            descriptor = _try_lock(path, os.O_RDWR)
        except FileNotFoundError:
            continue
        if descriptor is None:
            ahead += 1
        else:
            path.unlink(missing_ok=True)
            os.close(descriptor)
    return ahead


@contextmanager
def machine_lock() -> Iterator[bool]:
    """One gate at a time, in the order they asked. Gives whether this one had to wait.

    The kernel drops these locks when the process ends, however it ends, so
    there is no stale owner to detect and no process number to mistake.
    """
    queue = cache_root() / "queue"
    queue.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns():020d}-{os.getpid()}.ticket"
    # Locked before it can be seen: an unlocked ticket would be taken for a dead one.
    hidden = queue / f"{name}.new"
    ticket = _try_lock(hidden)
    hidden.rename(queue / name)
    held = shown = None
    try:
        while True:
            ahead = _waiting_before(queue, name)
            if not ahead and (held := _try_lock(cache_root() / "lock")) is not None:
                break
            if (ahead := max(ahead, 1)) != shown:
                print(f"gate: waiting, position {ahead} behind the running gate", flush=True)
                shown = ahead
            time.sleep(0.5)
        _end_leftover_run()
        yield shown is not None
    finally:
        (queue / name).unlink(missing_ok=True)
        for descriptor in (held, ticket):
            if descriptor is not None:
                os.close(descriptor)


# --------------------------------------------------------- running commands


def _started(process: int) -> str:
    """When a process started: with its number, that names one process for good."""
    return subprocess.run(["ps", "-o", "lstart=", "-p", str(process)], capture_output=True, text=True).stdout.strip()


def _end_group(group: int, patience: float = 3) -> None:
    for number in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(group, number)
            for _ in range(round(patience * 10)):
                time.sleep(0.1)
                os.killpg(group, 0)
        except (ProcessLookupError, PermissionError):
            return  # macOS reports a group of exited processes as not permitted


def _end_leftover_run() -> None:
    """End the tests of a gate that was killed: they still use the test tree."""
    note = cache_root() / "running.json"
    try:
        groups = json.loads(note.read_text(encoding="utf-8"))["groups"]
    except (OSError, ValueError, KeyError):
        return
    for group, started in groups:
        if started and _started(group) == started:
            print("gate: ending the tests of a gate that was killed", flush=True)
            _end_group(group, KEEPING)
    note.unlink(missing_ok=True)


#: Seconds a run that is stopped has to keep what its tests executed.
KEEPING = 60


class Commands:
    """The commands that run now, each at low priority in a process group of its own."""

    def __init__(self) -> None:
        self.note = cache_root() / "running.json"
        self.groups: dict[int, str] = {}
        self.lock = threading.RLock()
        self.closed = False

    def _noted(self) -> None:
        self.note.write_text(json.dumps({"groups": [*self.groups.items()]}), encoding="utf-8")

    def run(self, command: list[str], directory: Path, *, env: dict[str, str], title: str = "",
            started: Callable[[int], None] | None = None) -> tuple[int, list[str]]:
        """Return the exit status and the output. With a title the output is printed whole at the end, so that
        it does not mix with that of the run beside it; without one it is printed as it comes."""
        lines: list[str] = []
        with self.lock:
            if self.closed:
                raise GateError("the run is being ended")
            process = subprocess.Popen(
                ["nice", "-n", "10", *command], cwd=directory, env=env, start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
            )
            self.groups[process.pid] = _started(process.pid)
            self._noted()
        if started is not None:
            started(process.pid)
        try:
            if not title:
                print(f"\n$ {shlex.join(command)}", flush=True)
            assert process.stdout is not None
            for line in process.stdout:
                lines.append(line)
                if not title:
                    sys.stdout.write(line)
                    sys.stdout.flush()
            status = process.wait()
        finally:
            _end_group(process.pid)
            process.wait()
            with self.lock:
                del self.groups[process.pid]
                self._noted()
        if title:
            print(f"\ngate: {title}\n$ {shlex.join(command)}\n{''.join(lines)}", end="", flush=True)
        return status, lines

    def close(self) -> None:
        """End what still runs and let nothing start any more."""
        with self.lock:
            self.closed = True
            groups = [*self.groups]
        enders = [threading.Thread(target=_end_group, args=(group, KEEPING)) for group in groups]
        for ender in enders:
            ender.start()
        for ender in enders:
            ender.join()
        self.note.unlink(missing_ok=True)


# ---------------------------------------------------------------- test tree

_ASK_INTERPRETER = """
import json, sys
from importlib.metadata import distributions
packages = sorted(f"{one.metadata['Name']} {one.version}" for one in distributions())
print(json.dumps({"tag": sys.implementation.cache_tag, "version": sys.version, "packages": packages,
                  "roots": sorted({sys.prefix, sys.base_prefix})}))
"""


def prune_bytecode(folder: Path, sources: list[Path]) -> None:
    """Drop the compiled files of everything but ``sources``: tests import from
    temporary folders, whose files are never read again."""
    kept = [folder / str(source).lstrip("/") for source in sources]
    kept.append(folder / file_facts.CACHE_DIRECTORY)  # content-checked analysis, independent of checkout times
    pending = [folder] if folder.is_dir() else []
    while pending:
        for child in list(pending.pop().iterdir()):
            if child in kept:
                continue
            if any(child in keep.parents for keep in kept):
                pending.append(child)
            elif child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)


class CandidateTree:
    """The worktree candidates are tested in, kept between runs for its node_modules.

    What Python and TypeScript derive from the sources is kept beside it, where
    cleaning the tree does not reach: compiling everything anew took about 150
    seconds of processor time in every run.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.common = _common_dir(root)
        self.main = self.common.parent
        folder = cache_root() / hashlib.sha256(str(self.common).encode()).hexdigest()[:16]
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / "tree"
        # What fails is asked of the parent while the change is still being tested.
        self.parent = folder / "parent"
        asked = subprocess.run([_python(self.main), "-I", "-c", _ASK_INTERPRETER], capture_output=True, text=True)
        if asked.returncode:
            raise GateError(f"{_python(self.main)} does not start: {asked.stderr.strip()[-300:]}")
        self.interpreter = json.loads(asked.stdout)
        # Web and terminal tests run on it; without it they do not run and prove nothing.
        node = shutil.which("node")
        self.node = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip() if node else ""
        self.bytecode = folder / f"bytecode-{self.interpreter['tag']}"
        for old in folder.glob("bytecode-*"):
            if old != self.bytecode:
                shutil.rmtree(old, ignore_errors=True)
        # A source is compiled again when its time or size differs, and Git gives
        # every file it changes a new time.
        prune_bytecode(self.bytecode, [self.path.resolve(), self.parent.resolve(), *map(Path, self.interpreter["roots"])])

    def environment(self) -> dict[str, str]:
        """The variables of every check run in the tree."""
        environment = {name: value for name, value in os.environ.items()
                       if name not in (*_GIT_LOCATION, "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", SKIP_VARIABLE)}
        environment["PYTHONPYCACHEPREFIX"] = str(self.bytecode)
        environment[TYPESCRIPT_STATE] = str(self.bytecode.parent)
        # As many test processes as the caller says, else as many as there is room for from one moment to the next.
        environment.setdefault(PROCESSES, environment.get(XDIST_PROCESSES) or f"{processors.LEAST}-{processors.MOST}")
        environment[XDIST_PROCESSES] = str(processors.spread(environment[PROCESSES])[0])
        return {**environment, **memory_disk.environment()}

    def fingerprint(self, commit: str) -> str:
        """What a result depends on beside the sources: Python, Node and every installed package."""
        text = json.dumps([self.interpreter, self.node, self._packages(commit), sys.platform], sort_keys=True)
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    def content(self, commit: str) -> str:
        """The tree of a commit: the same files have the same one, whatever commit holds them."""
        return _out(self.root, "rev-parse", f"{commit}^{{tree}}")

    def _packages(self, commit: str) -> str:
        """Changes with the locked packages and with every npm install in the main checkout."""
        locked = _git(self.root, "rev-parse", "--verify", "--quiet", f"{commit}:package-lock.json", check=False).stdout
        try:
            installed = (self.main / "node_modules/.package-lock.json").read_bytes()
        except OSError:
            installed = b""
        return f"{locked.strip()} {hashlib.sha256(installed).hexdigest()}"

    def place(self, commit: str, path: Path | None = None) -> None:
        """Check ``commit`` out with nothing else beside it, in the tree under test or in ``path``."""
        path = path or self.path
        note = path.with_name(f"node-packages{'' if path == self.path else f'-{path.name}'}")
        # The user's hooks act on checkouts people work in, not on this one.
        quiet = ("-c", "core.hooksPath=/dev/null")
        packages = self._packages(commit)
        if self._is_ours(path):
            keep = note.is_file() and note.read_text(encoding="utf-8") == packages
            excluded = ("-e", "node_modules") if keep else ()
            placed = (_git(path, *quiet, "checkout", "--quiet", "--force", "--detach", commit, check=False),
                      _git(path, "clean", "-ffdxq", *excluded, check=False))
            if any(done.returncode for done in placed):
                shutil.rmtree(path)  # for instance an index lock left by a killed Git
        if not path.exists() or not self._is_ours(path):
            shutil.rmtree(path, ignore_errors=True)
            # Twice: a gate killed while Git created the worktree leaves its registration locked.
            _git(self.root, *quiet, "worktree", "add", "--quiet", "--force", "--force", "--detach", str(path), commit)
        note.write_text(packages, encoding="utf-8")

    def _is_ours(self, path: Path) -> bool:
        if not (path / ".git").is_file():
            return False
        done = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
        return done.returncode == 0 and Path(done.stdout.strip()) == self.common


def _python(main: Path) -> str:
    venv = main / ".venv/bin/python"
    return str(venv) if venv.exists() else sys.executable


# ------------------------------------------------------------------ judging


# These read files and nothing else: a second run says the same.
SAME_AGAIN = frozenset({"tsc", "CLI tsc", "lint ratchet", "async blocking check", "scenario coverage", "docs check"})
#: More single tests than this are named by their files: a command line holds a megabyte.
TESTS_NAMED = 200
#: What failed that is run again at the same time, beside the run that goes on.
JUDGED_AT_ONCE = 2
#: Seconds between two writings of what a run has found so far.
KEPT_EVERY = 5


def _file_of(name: str) -> str:
    """The test file of a failure: ``tests/a.py::test``, ``tests/a.test.ts: name`` or the file itself."""
    return name.partition("::")[0].partition(": ")[0]


def _tests_only(command: list[str], tests: list[str]) -> list[str]:
    """A pytest over single tests, in one process and one after the other, that says of each whether it passed."""
    at = command.index("-n")
    # One worker and not this process itself: a test over its time limit ends the process it
    # runs in, and only pytest-xdist then names it and runs the others in a new one.
    head = [part for part in (*command[:at], "-n", "1", *command[at + 2:]) if not part.startswith("tests/")]
    return [*head, "-rpfE", *tests]


def _again(failed: dict) -> list[str]:
    """The command limited to what failed, or whole when it stopped early."""
    from scripts.testing.affected_tests import ASYNC_BLOCKING, LINT_RATCHET

    command = failed["command"]
    if not failed["complete"]:
        return command
    for check in (LINT_RATCHET, ASYNC_BLOCKING):
        if check in command:
            return [*command[:command.index(check) + 1],
                    *sorted({name.partition(": ")[0] for name in failed["failures"]})]
    if "pytest" in command:
        return _tests_only(command, failed["failures"] if len(failed["failures"]) <= TESTS_NAMED else failed["files"])
    if failed["files"]:
        return [part for part in command if not part.startswith("tests/")] + failed["files"]
    return command


def _passed(lines: list[str]) -> set[str]:
    """The tests a pytest with ``-rp`` names as passed."""
    return {line.rstrip("\n").removeprefix("PASSED ") for line in lines if line.startswith("PASSED tests/")}


@dataclass
class Verdict:
    second_run: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    broken: list[str] = field(default_factory=list)
    #: Failed once in the rest of a run that ended before they were run again.
    unjudged: list[str] = field(default_factory=list)
    #: What stands below the name of a failure: numbers of counted work, the message of an unhandled error.
    details: dict[str, str] = field(default_factory=dict)


class Judge:
    """Tells what this change broke from what fails by chance or failed before, while the run goes on.

    What failed runs once more, limited to it and beside the rest of the run; counted work
    is counted again when nothing else runs, on the parent too. What fails
    again is asked of the parent, in a tree of its own. A test that passes was slower or
    less lucky among the others, or stumbled over what an earlier test left in the process:
    the tests that ran just before it then run again in front of it, unless its file
    executed nothing of the change.
    """

    def __init__(self, tree: CandidateTree, parent: str, commands: Commands, environment: dict[str, str],
                 defects: OpenDefects) -> None:
        self.tree, self.parent, self.commands, self.environment, self.defects = tree, parent, commands, environment, defects
        self.verdict = Verdict()
        self.untouched: set[str] = set()
        self.pytest: list[str] = []
        self.before: dict[str, list[str]] = {}
        self.waiting: list[str] = []  # Python tests that failed since the last ones were taken
        self.apart: list[dict] = []  # counted work, for when nothing else runs
        self.taken: set[str] = set()
        self.lanes = ThreadPoolExecutor(JUDGED_AT_ONCE)
        self.tasks: set[Future] = set()
        self.tests_task: Future | None = None
        self.lock = threading.Lock()
        self.parent_lock = threading.Lock()
        self.parent_there = False

    # -- what the run hands in

    def failing(self, name: str, before: list[str]) -> None:
        if name not in self.taken:
            self.taken.add(name)
            self.before[name] = before
            self.waiting.append(name)

    def ended(self, failed: dict, not_ended: list[str]) -> None:
        """A command that failed; ``not_ended`` are the test files of a pytest that did not end."""
        from scripts.testing.affected_tests import COUNTED_WORK, _label

        if _label(failed["command"]) in COUNTED_WORK:
            self.apart.append(failed)
            return
        if _label(failed["command"]) != "pytest":
            self._start(self._judge, failed)
            return
        for name in failed["failures"]:
            self.failing(name, [])
        if not failed["complete"]:
            head = [part for part in failed["command"] if not part.startswith("tests/")]
            left = not_ended or [part for part in failed["command"] if part.startswith("tests/")]
            self._start(self._judge, {**failed, "command": [*head, *left], "failures": [], "files": []})

    def step(self, *, run_ended: bool) -> None:
        """Take up what has failed meanwhile, and raise what went wrong in judging."""
        for task in [one for one in self.tasks if one.done()]:
            self.tasks.remove(task)
            task.result()
        if self.waiting and (self.tests_task is None or self.tests_task.done()):
            names, self.waiting = self.waiting, []
            self.tests_task = self._start(self._judge, {
                "directory": ".", "command": self.pytest, "status": 1, "complete": True, "failures": names,
                "files": sorted({_file_of(name) for name in names})})
        if run_ended and self.apart and not self.busy():
            if self.verdict.broken:  # it is refused either way
                self._leave_apart()
            else:
                self._start(self._judge, self.apart.pop(0))

    def _leave_apart(self) -> None:
        self.verdict.unjudged += [name for failed in self.apart for name in failed["failures"]]
        self.apart.clear()

    def busy(self) -> bool:
        return bool(self.tasks or self.waiting)

    def leave(self, but: set[str]) -> None:
        """The run is to stop: what waits is not judged any more, except in the files of ``but``."""
        self.verdict.unjudged += [name for name in self.waiting if _file_of(name) not in but]
        self.waiting = [name for name in self.waiting if _file_of(name) in but]
        self._leave_apart()

    def _start(self, work: Callable[[dict], None], failed: dict) -> Future:
        task = self.lanes.submit(work, failed)
        self.tasks.add(task)
        return task

    # -- in a thread for each

    def _check(self, path: Path, directory: str, command: list[str], title: str) -> tuple[int, list[str]]:
        """Run one check again, in the surroundings its first run had."""
        from scripts.testing.affected_tests import CLI_ROOT, cli_environment

        if directory != CLI_ROOT:
            return self.commands.run(command, path / directory, env=self.environment, title=title)
        with tempfile.TemporaryDirectory(prefix="openprogram-cli-retry-") as home:
            return self.commands.run(command, path / directory, env=cli_environment(home), title=title)

    def _judge(self, failed: dict) -> None:
        from scripts.testing.affected_tests import _label, details_of, judge

        verdict = self.verdict
        with self.lock:
            left, listed = self.defects.without(failed)
        verdict.already += listed
        if left is None:
            return
        failed, label = left, _label(left["command"])
        command = _again(failed)
        if failed["complete"] and label in SAME_AGAIN:
            self._ask_parent({**failed, "command": command}, failed["failures"])
            return
        status, lines = self._check(self.tree.path, failed["directory"], command, "ran what failed once more")
        repeated = judge(failed["directory"], command, status, lines)
        verdict.details.update(details_of(command, lines))
        still: list[str] = []
        alone: list[str] = []
        if repeated is None and (label != "pytest" or not failed["complete"]):
            alone = failed["failures"] or [label]
        elif repeated is not None and not repeated.complete and not (
                label == "pytest" and status == 5 and failed["complete"]):
            self._unnamed(label, status, lines)
        elif not failed["complete"]:
            still = repeated.failures if repeated else []
        else:
            again = repeated.failures if repeated else []
            # A test that failed in only one of the two runs has passed once.
            # A file that could not be loaded the first time has not had its tests judged.
            unloaded = tuple(f"{file}{mark}" for file in failed["files"]
                             if {file, f"{file}: {file}"} & set(failed["failures"]) for mark in (":", "::"))
            still = [name for name in again if name in failed["failures"] or name.startswith(unloaded)]
            if label == "pytest":
                # A test that is named and does not exist lets pytest-xdist run nothing and say nothing.
                named = len(failed["failures"]) <= TESTS_NAMED
                passed = _passed(lines)
                files = {_file_of(name) for name in (*passed, *again)}
                still += [name for name in failed["failures"] if named and name not in still
                          and name not in (passed if "::" in name else files)]
            alone = [name for name in failed["failures"] if name not in still]
        if label == "pytest" and failed["complete"] and alone:
            alone = self._after_others(failed, alone)
        verdict.second_run += alone
        if still:
            self._ask_parent({**failed, "command": command}, still)

    def _after_others(self, failed: dict, alone: list[str]) -> list[str]:
        """Of the tests that passed by themselves, those that also pass after what ran before them."""
        from scripts.testing.affected_tests import judge

        left = [name for name in alone if self.before[name] and _file_of(name) not in self.untouched]
        passed = [name for name in alone if name not in left]
        while left:
            # What ran before the one that came last often holds the others.
            last = max(left, key=lambda name: len(self.before[name]))
            group = [name for name in left if name == last or name in self.before[last]]
            left = [name for name in left if name not in group]
            command = _tests_only(self.pytest, [*self.before[last], last])
            status, lines = self._check(self.tree.path, ".", command, "ran it after the tests that had run before it")
            repeated = judge(".", command, status, lines)
            if repeated is not None and not repeated.complete:
                self._unnamed("pytest", status, lines)
                continue
            again = [name for name in group if repeated and name in repeated.failures]
            passed += [name for name in group if name not in again]
            if again:
                self._ask_parent({**failed, "command": command}, again)
        return passed

    def _unnamed(self, label: str, status: int, lines: list[str]) -> None:
        name = f"{label}: exit {status} without naming what failed"
        said = [line.strip() for line in lines if line.strip()][-3:]
        self.verdict.details[name] = "its output ended with: " + " | ".join(said) if said else "it printed nothing"
        self.verdict.broken.append(name)

    def _parent_tree(self) -> Path:
        from scripts.testing.affected_tests import REQUIRED_NODE_TREE, prepare_web

        path = self.tree.parent
        with self.parent_lock:
            if not self.parent_there:
                self.tree.place(self.parent, path)
                # Without the packages everything that needs node would fail on the parent
                # and excuse what this change broke.
                if (self.tree.path / REQUIRED_NODE_TREE).is_dir() and (missing := prepare_web(path)):
                    raise GateError(f"the parent cannot be compared: {missing}")
                self.parent_there = True
        return path

    def _ask_parent(self, failed: dict, still: list[str]) -> None:
        from scripts.testing.affected_tests import COUNTED_WORK, _label, adds_work, details_of, judge

        label = _label(failed["command"])
        path = self._parent_tree()
        directory = path / failed["directory"]
        # Arguments that are files in the candidate; the parent may lack some.
        named = {part for part in failed["command"][2:] if (self.tree.path / failed["directory"] / _file_of(part)).is_file()}
        command = [part for part in failed["command"] if part not in named or (directory / _file_of(part)).exists()]
        known: set[str] = set()
        # Without any file named, a check would judge the whole repository.
        while directory.is_dir() and (not named or named.intersection(command)):
            status, lines = self._check(path, failed["directory"], command, f"ran it on the parent {self.parent[:10]}")
            before, parents = judge(failed["directory"], command, status, lines), details_of(command, lines)
            failures = before.failures if before else []
            known.update(name for name in failures
                         if not adds_work(self.verdict.details.get(name, ""), parents.get(name, "")))
            tests = {part for part in command if part.startswith("tests/") and "::" in part}
            # One test the parent does not have lets pytest-xdist run none of them: ask for those it has.
            if label != "pytest" or not (unseen := tests - _passed(lines) - set(failures)) or unseen != tests:
                break
            there = self._those_of(path, sorted({_file_of(test) for test in tests}))
            if not tests - there or not tests & there:
                break
            command = [part for part in command if part not in tests - there]
        if label not in COUNTED_WORK:  # how far over budget is asked each time
            with self.lock:
                self.defects.add(failed, sorted(known))
        self.verdict.already += [name for name in still if name in known]
        self.verdict.broken += [name for name in still if name not in known]

    def _those_of(self, path: Path, files: list[str]) -> set[str]:
        """The tests these files hold on the parent."""
        head = self.pytest[:self.pytest.index("-n")]
        marker = self.pytest[self.pytest.index("-m", 2):][:2]
        _status, lines = self._check(path, ".", [*head, "--collect-only", "--continue-on-collection-errors", *marker, *files],
                                     "asked which of them the parent has")
        return {line.rstrip("\n") for line in lines if line.startswith("tests/") and "::" in line}


class Tail:
    """The complete lines a file has gained since it was last read."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.read = 0

    def lines(self) -> list[dict]:
        try:
            with self.path.open("rb") as stream:
                stream.seek(self.read)
                new = stream.read()
        except FileNotFoundError:
            return []
        new = new[:new.rfind(b"\n") + 1]
        self.read += len(new)
        return [json.loads(line) for line in new.splitlines()]


class Found:
    """What a run has found so far, as it is kept for the next one."""

    def __init__(self, common: Path, run: dict, failed_before: list[str]) -> None:
        self.common, self.run = common, run
        self.before = set(failed_before)  # a run that is stopped may not have come to them
        self.plan: dict | None = None
        self.planned = 0.0
        self.first: set[str] = set()  # test files, and commands, a run stops after when they broke something
        self.commands: list[str] = []
        self.failures: dict[str, set[str]] = {}  # test file -> what failed in it
        self.of_check: dict[str, set[str]] = {}  # the same for a check that counts as a whole
        self.durations: dict[str, list[float]] = {}
        self.broke = False
        self.kept = time.monotonic()

    def take(self, line: dict, judge: Judge) -> None:
        from scripts.testing.affected_tests import COUNTED_WORK, alone, how_run

        passed = self.run["passed"]
        if "plan" in line:
            self.plan, self.planned = line, time.monotonic()
            self.run["seconds"]["selection"] = line.get("selection_seconds", 0)
            # The pytest itself goes on with the rest.
            self.first = {*line["first"], *(f"{label} " for label, first in line["plan"] if first and label != "pytest")}
            self.commands = [label for label, _first in line["plan"]]
            judge.untouched, judge.pytest = set(line["untouched"]), alone(line["pytest"])
            self._add(line["passed"])
        elif "failing" in line:
            self.failures.setdefault(_file_of(line["failing"]), set()).add(line["failing"])
            judge.failing(line["failing"], line["before"])
        elif "file" in line:
            self.first.discard(line["file"])
            self.durations[line["file"]] = [line["seconds"], line["tests"]]
            if not line["failed"]:
                passed["python"][line["file"]] = how_run(line["file"], self.plan["pytest"])
        else:
            label, failed = line["command"], line["failed"]
            self.commands.remove(label)
            self.first.discard(f"{label} ")
            self.run["seconds"][label] = round(self.run["seconds"].get(label, 0) + line["seconds"], 1)
            self._add(line["passed"])
            if label == "pytest":
                self.first = {one for one in self.first if one.endswith(" ")}  # files whose tests are all left out never end
            if failed:
                self.broke = True
                judge.verdict.details.update(line["details"])
                place = "" if failed["directory"] == "." else f"{failed['directory']}/"
                for name in failed["failures"] if failed["files"] else ():
                    self.failures.setdefault(f"{place}{_file_of(name)}", set()).add(name)
                if label in COUNTED_WORK or label == "CLI Vitest":
                    self.of_check[label] = set(failed["failures"])
                judge.ended(failed, [part for part in self.plan["pytest"] if part.startswith("tests/")
                                     and part not in self.durations] if label == "pytest" else [])

    def _add(self, more: dict) -> None:
        passed = self.run["passed"]
        passed["python"].update(more["python"])
        passed["scopes"].update(more["scopes"])
        for kind in ("web", "commands"):
            passed[kind] = sorted({*passed[kind], *more[kind]})

    def keep(self, verdict: Verdict, *, finished: bool = False) -> None:
        """What failed and then passed has passed, as for the record of the whole change."""
        from scripts.testing.affected_tests import COUNTED_WORK, how_run

        excused = set(verdict.second_run)
        passed = self.run["passed"]
        failed = set()
        for place, names in self.failures.items():
            if names <= excused and place.startswith("tests/") and place in self.durations:
                passed["python"][place] = how_run(place, self.plan["pytest"])
            elif names <= excused and place.startswith("apps/web/tests/"):
                passed["web"] = sorted({*passed["web"], place})
            elif "/" in place:
                failed.add(place)
        for label, names in self.of_check.items():
            if names and names <= excused:
                if label in COUNTED_WORK:
                    passed["scopes"][label] = []
                else:
                    passed["commands"] = sorted({*passed["commands"], label})
        judged = {*passed["python"], *passed["web"]}
        self.run["failed"] = sorted(failed | (set() if finished else self.before - judged))
        _keep_run(self.common, self.run)
        self.kept = time.monotonic()


def judge_change(tree: CandidateTree, parent: str, commit: str, change: dict | None = None,
                 *, fast: bool = False, full: bool = False) -> dict | None:
    """Run the affected tests of ``commit``; what to record, or None when it breaks something.

    What most likely fails runs first. Once that is through and
    broke something, the run is stopped. What earlier runs proved for this tree is not run
    again, whether they came to their end or not.
    """
    change = change or {"branch": "", "files": []}
    state = tree.fingerprint(commit)
    defects = OpenDefects(tree.common, tree.content(parent), state)
    folder = tree.path.parent
    runs = _earlier_runs(tree.common, state, change)
    earlier, progress = folder / "earlier.json", folder / "progress"
    earlier.write_text(json.dumps(runs), encoding="utf-8")
    progress.unlink(missing_ok=True)
    began = time.monotonic()
    environment = tree.environment()
    tree.place(commit)
    run = {"id": f"{time.time_ns():020d}", "commit": commit, "time": _now(), "environment": state, "change": change,
           "seconds": {}, "passed": {"python": {}, "web": [], "commands": [], "scopes": {}}, "failed": []}
    found = Found(tree.common, run, [path for one in runs if one["same_change"] for path in one["failed"]])
    commands, tail, group = Commands(), Tail(progress), []
    # What failed is repeated on the ordinary disk: one test that filled the one in memory made others fail.
    judge = Judge(tree, parent, commands, memory_disk.without(environment), defects)
    verdict = judge.verdict
    stopped = first_through = None
    with ThreadPoolExecutor(1) as lane:
        try:
            mode_flags = ["--fast"] if fast else ["--full"] if full else []
            tests = lane.submit(commands.run, [
                _python(tree.main), "-m", "scripts.testing.affected_tests", "--base", parent, "--run",
                *mode_flags, "--earlier", str(earlier), "--progress", str(progress)], tree.path, env=environment, started=group.append)
            while True:
                ended = tests.done()  # asked before reading: nothing is written afterwards
                for line in tail.lines():
                    found.take(line, judge)
                if found.plan and not found.first and first_through is None:
                    first_through = round(time.monotonic() - began, 1)
                if not ended and first_through is not None and verdict.broken:
                    judge.leave(set(found.plan["first"]))
                judge.step(run_ended=ended)
                if ended and not judge.busy() and not judge.apart:
                    break
                # Without a group yet, the run has only just started: the next look ends it.
                if not ended and stopped is None and group and first_through is not None and verdict.broken and not judge.busy():
                    stopped = threading.Thread(target=_end_group, args=(group[0], KEEPING))
                    stopped.start()
                if time.monotonic() - found.kept > KEPT_EVERY:
                    found.keep(verdict)
                time.sleep(0.1)
            status, _lines = tests.result()
        finally:
            commands.close()
            judge.lanes.shutdown(cancel_futures=True)
            for line in tail.lines():  # an interrupted run may have written more
                if "file" in line or "failing" in line:
                    found.take(line, judge)
            _keep_durations(tree.common, found.durations, os.getloadavg()[0])
            found.keep(verdict)
    if found.plan is None:
        raise GateError(f"affected_tests stopped before running tests (exit {status})")
    unavailable = found.plan["unavailable"]
    if stopped is None:
        if found.commands or status != 0 and not found.broke and not unavailable:
            raise GateError(f"affected_tests ended (exit {status}) without a result of {', '.join(found.commands) or 'any check'}")
        found.keep(verdict, finished=True)
    else:
        run["seconds"].update(dict.fromkeys(found.commands, round(time.monotonic() - found.planned, 1)))
    spent = "".join(f", {label} {seconds:.0f}" for label, seconds in
                    sorted(run["seconds"].items(), key=lambda one: -one[1]) if seconds >= 1)
    print(f"\ngate: the tests took {time.monotonic() - began:.0f} s with {environment[PROCESSES]} test processes, "
          f"what fails soonest was through after {first_through or 0:.0f} s{spent}", flush=True)

    for title, names in (("passed alone, not counted", verdict.second_run),
                         ("already failing on the parent, not counted", verdict.already),
                         ("failed once and not run again, because the change is refused anyway", verdict.unjudged),
                         ("FAILED because of this change", verdict.broken)):
        if names:
            print(f"\ngate: {title}:\n  " + "\n  ".join(
                f"{name}\n      {verdict.details[name]}" if name in verdict.details else name
                for name in dict.fromkeys(names)))
    if verdict.broken:
        if stopped is not None:
            print("\ngate: stopped here; the rest of the selected tests has not run. What has passed is not run again")
        return None
    if unavailable:
        raise GateError(f"some selected tests could not run: {unavailable}")
    return {"run": run["id"], "second_run": verdict.second_run, "already_failing": verdict.already, "not_covered": len(found.plan["uncovered"])}


def _passed_before(root: Path, parent: str, commit: str) -> bool:
    """Whether this change has a passing run that says something about it on this parent.

    The record belongs to the change, whatever commits it goes on. It does not hold when one of
    them changed a test that judged the change: that test has not seen it.
    """
    common = _common_dir(root)
    entries = entries_between(root, parent, commit)
    if not entries:
        return True
    record = _read(common, "passed.jsonl").get(change_key(entries))
    if record is None:
        return False
    try:
        passed = json.loads((_store(common) / "runs" / f"{record['run']}.json").read_text(encoding="utf-8"))["passed"]
        since = _names(_out(root, "diff", "--name-only", "--no-renames", "-z", record["parent"], parent))
    except (OSError, ValueError, KeyError, GateError):
        since, passed = [], {"python": {}, "web": []}  # older than a week
    if changed := sorted({*passed["python"], *passed["web"]}.intersection(since)):
        print(f"gate: this change passed at {record['time']}; {TRUNK} has changed tests of it since: {', '.join(changed[:LISTED])}")
        return False
    print(f"gate: this change passed at {record['time']}")
    return True


def test_change(root: Path, parent: str, commit: str, branch: str = "",
                *, fast: bool = False, full: bool = False) -> bool:
    """Test a change and record its pass; only one gate may do so at a time."""
    common = _common_dir(root)
    entries = entries_between(root, parent, commit)
    began = time.monotonic()
    print(f"gate: testing {len(entries)} changed file(s) on {parent[:10]}", flush=True)
    with memory_disk.attached():  # what the tests write
        outcome = judge_change(CandidateTree(root), parent, commit,
                               {"branch": branch, "files": [path for path, _meta in entries]},
                               fast=fast, full=full)
    duration = round(time.monotonic() - began, 1)
    if outcome is not None:
        _append(common, "passed.jsonl",
                {"key": change_key(entries), "time": _now(), "parent": parent, "duration": duration, **outcome})
    print(f"\ngate: {'passed' if outcome is not None else 'not passed'} in {duration:.0f} s. {LIMITS}")
    return outcome is not None


# ----------------------------------------------------------------- commands


def _command(root: Path, paths: list[str]) -> str:
    python = ".venv/bin/python" if (root / ".venv/bin/python").exists() else "python"
    return f"{python} -m scripts.testing.gate -- {shlex.join(paths)}"


def gate_paths(root: Path, named: list[str], *, fast: bool = False, full: bool = False) -> int:
    parent, commit, files = commit_of_paths(root, named)
    if not entries_between(root, parent, commit):
        print("gate: these paths do not differ from HEAD")
        return PASSED
    if not _passed_before(root, parent, commit):
        with machine_lock() as waited:
            if waited:  # others have committed and edited meanwhile
                parent, commit, files = commit_of_paths(root, named)
            if not (waited and _passed_before(root, parent, commit)) and not test_change(root, parent, commit, fast=fast, full=full):
                return FAILED
    # `git commit -- <paths>` refuses a file Git does not know yet.
    known = {*_names(_out(root, "ls-files", "-z")), *_names(_out(root, "ls-tree", "-r", "-z", "--name-only", "HEAD"))}
    new = [name for name in files if name not in known]
    add = f"git add -- {shlex.join(new)} && " if new else ""
    print(f"commit it with: {add}git commit -- {shlex.join(files)}")
    return PASSED


def _changed_on_disk(checkout: Path) -> set[str]:
    """Paths with staged, unstaged or untracked changes."""
    status = _git(checkout, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all").stdout
    return {entry[3:] for entry in _names(status)}


def _checkout_of(root: Path, branch: str) -> Path | None:
    path = None
    for field in _names(_out(root, "worktree", "list", "--porcelain", "-z")):
        if field.startswith("worktree "):
            path = Path(field.removeprefix("worktree "))
        elif field == f"branch refs/heads/{branch}":
            return path
    return None


#: Folders and files Git ignores that a build, an installation or a test run makes again.
_MADE_AGAIN = re.compile(
    r"(node_modules|\.venv.*|__pycache__|\.pytest_cache|\.ruff_cache|\.next(-dev-live)?|out|out-maps|out-profiling|dist|build"
    r"|runtime|office|seed|_frontend|_site.*|document-assets|cli|(config-keys|provider-registry)(\.zh)?\.md"
    r"|\..*-test-.*|\.DS_Store|next-env\.d\.ts|_build_info\.py|.*\.(pyc|egg-info|tsbuildinfo))")
#: Days without a commit or a checkout after which ``--status`` names a worktree whose work is in dev.
IDLE_DAYS = 2


def _only_here(checkout: Path) -> list[str]:
    """What is in a worktree and neither in a commit nor made again by a command: Git removes ignored files unasked."""
    status = _git(checkout, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--ignored=matching").stdout
    return [entry[3:] for entry in _names(status)
            if not (entry.startswith("!!") and _MADE_AGAIN.fullmatch(Path(entry[3:]).name))]


#: A row of ps: the process, its parent, its command.
_PROCESS = re.compile(r"^ *(\d+) +(\d+) (.*)$", re.MULTILINE)


def _told(*command: str) -> str:
    """What a command prints, with names outside ASCII as they are: in the C locale lsof and ps escape them."""
    done = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
                          env={**os.environ, "LC_ALL": "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"})
    return unicodedata.normalize("NFC", done.stdout)


def _used_by_a_process(checkout: Path) -> str | None:
    """Why the worktree is, or may be, in use: a process works in it, has a file of it open, or was started with its path.

    Any answer but a complete one counts as in use. This process holds the
    folder open while it asks, so an answer without that is not complete.
    """
    unknown = "nothing tells whether a process uses it"
    folders = {unicodedata.normalize("NFC", str(path)) for path in (checkout, checkout.resolve())}
    here = os.open(checkout, os.O_RDONLY)
    try:
        opened = _told("lsof", "-w", "-n", "-P", "-F", "pn")
        started, with_environment = (_told("ps", which, "-o", "pid=,ppid=,command=") for which in ("axww", "axeww"))
    except (OSError, subprocess.SubprocessError):
        return unknown
    finally:
        os.close(here)

    pid, users = 0, set()
    for line in opened.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and any(line[1:] == folder or line[1:].startswith(folder + os.sep) for folder in folders):
            users.add(pid)
    if os.getpid() not in users:
        return unknown
    if users - {os.getpid()}:
        return "a process works in it"

    # Left out: the commands that led to this one, which may name the worktree ("cd <worktree> && ... --merge"),
    # and the two that were just asked, which have this one's environment.
    parents = {int(row[1]): int(row[2]) for row in _PROCESS.finditer(started)}
    own, line_of_descent = os.getpid(), set()
    if any(own not in {int(row[1]) for row in _PROCESS.finditer(told)} for told in (started, with_environment)):
        return unknown
    while own in parents and own not in line_of_descent:
        line_of_descent.add(own)
        own = parents[own]
    path = rf"(?:{'|'.join(map(re.escape, folders))})(?![\w.-])"
    # Of its environment only where it loads code from counts: a shell also passes on its former folder.
    loads = rf"\b(?:PYTHONPATH|NODE_PATH)=(?:[^=]*:)?{path}"
    for told, names_it in ((started, re.compile(path)), (with_environment, re.compile(loads))):
        if any(names_it.search(row[3]) for row in _PROCESS.finditer(told)
               if int(row[1]) not in line_of_descent and int(row[2]) != os.getpid()):
            return "a process was started from it"
    return None


def _remove_checkout(root: Path, main: Path, checkout: Path, tip: str) -> None:
    """Remove the worktree of the branch that entered dev with the commit ``tip``. The branch stays."""
    if checkout == main:
        return
    if _out(checkout, "rev-parse", "HEAD") != tip:
        why = "somebody committed there meanwhile"
    elif only_here := _only_here(checkout):
        why = "it holds what no commit has: " + ", ".join(sorted(only_here)[:LISTED])
    elif checkout == root:
        why = "a process works in it"
    elif in_use := _used_by_a_process(checkout):
        why = in_use
    else:
        done = _git(main, "worktree", "remove", str(checkout), check=False)
        if done.returncode == 0:
            print(f"gate: removed the worktree {checkout}")
            return
        why = done.stderr.strip()
    print(f"gate: the worktree of the branch stays, {why}\n"
          f"  when it is no longer needed: git worktree remove {shlex.quote(str(checkout))}")


def _finished_checkouts(root: Path) -> list[Path]:
    """Worktrees whose work is in dev, with nothing of their own, that nobody committed in for :data:`IDLE_DAYS`."""
    found, own = [], [_checkout_of(root, TRUNK), root]
    for block in _out(root, "worktree", "list", "--porcelain").split("\n\n"):
        lines = block.splitlines()
        path = Path(lines[0].removeprefix("worktree ")) if lines else root
        head = next((line.removeprefix("HEAD ") for line in lines if line.startswith("HEAD ")), None)
        if head is None or path in own or path.is_relative_to(cache_root()) or not path.is_dir() or any(
                line.split(" ")[0] in ("locked", "bare") for line in lines):
            continue
        log = _git(path, "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD", check=False).stdout.strip()
        with suppress(OSError):
            if time.time() - os.stat(log).st_mtime > IDLE_DAYS * 86400:
                found.append((path, head))

    def finished(one: tuple[Path, str]) -> bool:
        path, head = one
        return _git(root, "merge-base", "--is-ancestor", head, TRUNK, check=False).returncode == 0 and not _only_here(path)

    with ThreadPoolExecutor(8) as pool:
        return [path for (path, _head), is_finished in zip(found, pool.map(finished, found)) if is_finished]


def _refuse_overwriting(main: Path, parent: str, commit: str) -> bool:
    touched = {path for path, _meta in entries_between(main, parent, commit)}
    blocked = sorted(touched & _changed_on_disk(main))
    if blocked:
        print(f"gate: not merging, {main} has uncommitted changes to files this merge changes:\n  "
              + "\n  ".join(blocked), file=sys.stderr)
    return bool(blocked)


def _fast_forward(main: Path, commit: str) -> subprocess.CompletedProcess[str]:
    """``git merge --ff-only``, waiting while another session's commit holds the index.

    Whatever the user configured, Git must refuse changed and ignored files
    here: an autostash would put other sessions' work through the shared stash.
    """
    for _ in range(60):
        if _checkout_of(main, TRUNK) != main:
            raise GateError(f"{main} no longer has {TRUNK} checked out")
        done = _git(main, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", commit, check=False)
        if done.returncode == 0 or "index.lock" not in done.stderr:
            break
        time.sleep(0.5)
    return done


def gate_merge(root: Path, branch: str, message: str | None, *, fast: bool = False, full: bool = False) -> int:
    main = _checkout_of(root, TRUNK)
    if main is None:
        raise GateError(f"no checkout has {TRUNK} checked out")
    tip = _out(root, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
    checkout = _checkout_of(root, branch)
    if checkout is not None and (dirty := _changed_on_disk(checkout)):
        print(f"gate: {checkout} has uncommitted changes, which would stay out of the merge:\n  "
              + "\n  ".join(sorted(dirty)), file=sys.stderr)
        return FAILED
    moved = 0
    with ExitStack() as held:
        # Held from the first test until the merge has entered: a gate that ran in between would
        # move dev, and this one would wait behind the next to test the merge again.
        holding = False
        while moved <= REBUILDS:
            if _git(root, "merge-base", "--is-ancestor", tip, TRUNK, check=False).returncode == 0:
                print(f"gate: {branch} is already in {TRUNK}")
                return PASSED
            parent = _out(root, "rev-parse", TRUNK)
            commit = commit_of_merge(root, parent, tip, branch, message or f"Merge branch '{branch}' into {TRUNK}")
            # Asked before the tests to save them, and again after: others kept working.
            if _refuse_overwriting(main, parent, commit):
                return FAILED
            if not _passed_before(root, parent, commit):
                if not holding:
                    holding = True
                    if held.enter_context(machine_lock()):
                        continue  # the runs this one waited for have moved dev
                if not test_change(root, parent, commit, branch, fast=fast, full=full) or _refuse_overwriting(main, parent, commit):
                    return FAILED
            done = _fast_forward(main, commit)
            print(done.stdout + done.stderr, end="")
            if done.returncode == 0:
                print(f"gate: {branch} entered {TRUNK} as {commit[:10]}")
                break
            if _out(root, "rev-parse", TRUNK) == parent:
                return FAILED  # Git said why
            moved += 1
            print(f"gate: {TRUNK} moved during the run; building the merge again", flush=True)
        else:
            print(f"gate: {TRUNK} moved {1 + REBUILDS} times during the run; try again later", file=sys.stderr)
            return FAILED
    # The merge has entered: whatever is wrong with the worktree does not change that.
    try:
        if checkout is not None:
            _remove_checkout(root, main, checkout, tip)
    except (GateError, OSError) as error:
        print(f"gate: {checkout} was not removed: {error}")
    return PASSED


def check_staged(root: Path) -> int:
    """For the pre-commit hook: whether the commit being made has a recorded run."""
    entries = staged_entries(root)
    common = _common_dir(root)
    key = change_key(entries)
    if is_exempt(entries) or key in _read(common, "passed.jsonl"):
        return PASSED
    paths = [path for path, _meta in entries]
    if reason := os.environ.get(SKIP_VARIABLE, "").strip():
        _append(common, "skipped.jsonl", {"key": key, "time": _now(), "parent": _out(root, "rev-parse", "HEAD"),
                                          "reason": reason, "paths": len(paths)})
        print(f"gate: skipped, reason recorded: {reason}", file=sys.stderr)
        return PASSED
    refuses = _git(root, "config", "--type=bool", "--get", REFUSE_SETTING, check=False).stdout.strip() == "true"
    print(f"gate: {'commit refused, ' if refuses else ''}no passing test run is recorded for this change. Run:\n"
          f"  {_command(root, paths)}\n"
          "It tests these paths as they are on disk; any later edit to them needs a new run.", file=sys.stderr)
    if refuses:
        print(f"A commit that has to go without one: {SKIP_VARIABLE}='<reason>' git commit ...", file=sys.stderr)
        return REFUSED
    print("The commit goes through: this check only reports here.", file=sys.stderr)
    return PASSED


def _unrecorded(root: Path, base: str) -> list[str]:
    """The commits on this line since ``base`` whose change has no recorded run."""
    common = _common_dir(root)
    passed, skipped = _read(common, "passed.jsonl"), _read(common, "skipped.jsonl")
    # First parents only: a merge is judged as a whole, by what it changed here.
    log = _out(root, "log", "--first-parent", "--reverse", "--format=%H %P%x09%s", f"{base}..HEAD")
    missing: list[str] = []
    gate_exists = False
    for line in log.splitlines():
        hashes, _tab, subject = line.partition("\t")
        commit, *parents = hashes.split(" ")
        if not parents or not parents[0]:
            continue
        # A commit made before the gate was there could not have used it.
        gate_exists = gate_exists or _git(
            root, "cat-file", "-e", f"{parents[0]}:scripts/testing/gate.py", check=False).returncode == 0
        entries = entries_between(root, parents[0], commit) if gate_exists else []
        key = change_key(entries)
        if is_exempt(entries) or key in passed:
            continue
        reason = f"  (skipped: {skipped[key]['reason']})" if key in skipped else ""
        missing.append(f"  {commit[:10]} {subject}{reason}")
    return missing


def list_unrecorded(root: Path, base: str) -> int:
    """Print the commits on this line since ``base`` whose change has no recorded run."""
    if missing := _unrecorded(root, base):
        print(f"gate: {len(missing)} commit(s) entered without a recorded test run:")
        print("\n".join(missing[-LISTED:]))
        if len(missing) > LISTED:
            print(f"  and {len(missing) - LISTED} earlier ones")
    return PASSED


def show_status(root: Path) -> int:
    """The slowest test files, and what fails on dev itself."""
    common = _common_dir(root)
    durations = _durations(common)
    slowest = sorted(durations.items(), key=lambda one: -one[1]["seconds"])[:SLOWEST]
    if slowest:
        print(f"slowest of {len(durations)} measured test files (seconds, tests, load average of the machine):")
        print("\n".join(f"  {one['seconds']:7.1f} {one['tests']:5.0f} {one['load']:6.1f}  {file}" for file, one in slowest))
    tree = _out(root, "rev-parse", f"{TRUNK}^{{tree}}")
    known = [record for record in _read(common, OpenDefects.FILE).values()]
    current = [record for record in known if record["tree"] == tree]
    shown = current or known[-1:]
    names = sorted({name for record in shown for name in record["names"]})
    when = f"{TRUNK} as it is" if current else f"{TRUNK} as it was at {shown[0]['time']}" if shown else TRUNK
    print(f"open defects of {when}: {len(names)}" + "".join(f"\n  {name}" for name in names))
    if finished := _finished_checkouts(root):
        print(f"{len(finished)} worktree(s) whose work is in {TRUNK}, without a commit for {IDLE_DAYS} days:")
        print("\n".join(f"  git worktree remove {shlex.quote(str(path))}" for path in finished))
    return PASSED


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.testing.gate",
        description="Run the affected tests for exactly one change before it enters dev, and record the pass.",
        epilog=LIMITS,
    )
    parser.add_argument("paths", nargs="*", help="files to test on top of HEAD, as git commit -- <paths> takes them")
    parser.add_argument("--merge", metavar="BRANCH", help=f"test BRANCH merged into {TRUNK}, then fast-forward {TRUNK}")
    parser.add_argument("-m", "--message", help="message of the merge commit")
    parser.add_argument("--check-staged", action="store_true", help="for the pre-commit hook: look the record up")
    parser.add_argument("--unrecorded", metavar="REV", help="list commits since REV without a recorded run")
    parser.add_argument("--all-recorded", metavar="REV",
                        help="exit 0 when HEAD descends from REV and every commit since has a recorded run")
    parser.add_argument("--status", action="store_true", help=f"list the slowest test files and what fails on {TRUNK} itself")
    parser.add_argument("--fast", action="store_true", help="skip counted work checks even on startup/hot-path changes")
    parser.add_argument("--full", action="store_true", help="include slow, mobile, heavy subprocess tests and counted work checks")
    arguments = parser.parse_args(argv)
    if arguments.fast and arguments.full:
        parser.error("--fast cannot be combined with --full")
    modes = (arguments.paths, arguments.merge, arguments.check_staged, arguments.unrecorded,
             arguments.all_recorded, arguments.status)
    if sum(map(bool, modes)) != 1:
        parser.error("give paths, --merge, --check-staged, --unrecorded, --all-recorded or --status")
    if arguments.message and not arguments.merge:
        parser.error("--message belongs to --merge")
    if (arguments.fast or arguments.full) and not (arguments.paths or arguments.merge):
        parser.error("--fast and --full belong to paths or --merge")
    try:
        root = Path(_out(Path.cwd(), "rev-parse", "--path-format=absolute", "--show-toplevel"))
        if arguments.check_staged:
            return check_staged(root)
        if arguments.unrecorded:
            return list_unrecorded(root, arguments.unrecorded)
        if arguments.all_recorded:
            descends = _git(root, "merge-base", "--is-ancestor", arguments.all_recorded, "HEAD", check=False)
            return PASSED if descends.returncode == 0 and not _unrecorded(root, arguments.all_recorded) else FAILED
        if arguments.status:
            return show_status(root)
        for name in _GIT_LOCATION:
            os.environ.pop(name, None)
        # Ends the tests in the `finally` blocks, as an interrupt from the keyboard does.
        for number in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, lambda received, _frame: sys.exit(128 + received))
        if arguments.merge:
            return gate_merge(root, arguments.merge, arguments.message, fast=arguments.fast, full=arguments.full)
        return gate_paths(root, arguments.paths, fast=arguments.fast, full=arguments.full)
    except KeyboardInterrupt:
        return 128 + signal.SIGINT
    except (GateError, OSError) as error:
        print(f"gate: could not judge this change: {error}", file=sys.stderr)
        return NOT_JUDGED


if __name__ == "__main__":
    sys.exit(main())
