"""Run the affected tests for exactly one change before it enters ``dev``.

Usage (from the repository root):

    python -m scripts.testing.gate -- a.py b.py   # HEAD plus these paths, then commit them
    python -m scripts.testing.gate --merge BRANCH # test the merge, then fast-forward dev to it
    python -m scripts.testing.gate --unrecorded REV  # commits since REV without a recorded run
    python -m scripts.testing.gate --all-recorded REV  # exit 0 when every commit since REV has one
    python -m scripts.testing.gate --status       # the slowest test files, and what fails on dev itself

The change is built with Git plumbing from a temporary index, checked out into
a worktree of its own (``~/.cache/openprogram-gate/<repository>/tree``) and
tested there, so other sessions' files in the shared checkout are neither
tested nor touched, and no index lock is held while tests run. One gate runs at a time
on a machine. A pass is recorded in ``<git common dir>/openprogram-gate/`` under
a hash of the changed blobs: an unrelated commit keeps the record valid,
another change to the same file does not.

A run has two parts: contracts, changed tests, what failed in the last run of
this change, the tests that executed the change most directly and the short
checks; then the rest, only if the first part broke
nothing. What a finished run found is kept for a week beside the records, by
the tree it tested. After a correction, a file that passed there and that the
correction does not reach is not run again; a changed ``conftest.py``,
lockfile, Python, Node or installed package makes everything run. What fails
is run again by itself, never the whole selection: see ``_loose``. What fails on
the parent as well is noted under the parent's tree and not tried again there.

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
from collections.abc import Iterator
from contextlib import contextmanager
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
import time

TRUNK = "dev"
PASSED, FAILED, NOT_JUDGED, REFUSED = 0, 1, 2, 3
SKIP_VARIABLE = "OPENPROGRAM_SKIP_GATE"
REFUSE_SETTING = "openprogram-gate.refuse"
# Changes only here need no record: docs keep their own check in the hook.
EXEMPT = ("docs/", "drafts/", "plans/", "website/")
# How often a merge is rebuilt because dev moved while it was tested.
REBUILDS = 3
WORKERS = (3, 6)  # on a busy and on an idle machine
# affected_tests.py keeps what tsc found, by content, in the folder this names.
TYPESCRIPT_STATE = "OPENPROGRAM_TYPESCRIPT_STATE"
PROCESSES = "OPENPROGRAM_TEST_PROCESSES"  # affected_tests.py's limit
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
    """Written only when a run has judged what it started: one that ended early proves nothing."""
    folder = _store(common) / "runs"
    folder.mkdir(parents=True, exist_ok=True)
    # The clock of Windows can stand still for 15 ms, and the names are the order of the runs.
    last = max((int(kept.stem) for kept in folder.glob("*.json")), default=0)
    partial = folder / f"{max(time.time_ns(), last + 1):020d}.partial"
    partial.write_text(json.dumps(run), encoding="utf-8")
    partial.rename(partial.with_suffix(".json"))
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
def machine_lock() -> Iterator[None]:
    """One gate at a time, in the order they asked.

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
        yield
    finally:
        (queue / name).unlink(missing_ok=True)
        for descriptor in (held, ticket):
            if descriptor is not None:
                os.close(descriptor)


# --------------------------------------------------------- running commands


def _started(process: int) -> str:
    """When a process started: with its number, that names one process for good."""
    return subprocess.run(["ps", "-o", "lstart=", "-p", str(process)], capture_output=True, text=True).stdout.strip()


def _end_group(group: int) -> None:
    for number in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(group, number)
            for _ in range(30):
                time.sleep(0.1)
                os.killpg(group, 0)
        except (ProcessLookupError, PermissionError):
            return  # macOS reports a group of exited processes as not permitted


def _end_leftover_run() -> None:
    """End the tests of a gate that was killed: they still use the test tree."""
    note = cache_root() / "running.json"
    try:
        running = json.loads(note.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if running["started"] and _started(running["group"]) == running["started"]:
        print("gate: ending the tests of a gate that was killed", flush=True)
        _end_group(running["group"])
    note.unlink(missing_ok=True)


def _run(command: list[str], directory: Path, *, env: dict[str, str]) -> tuple[int, list[str]]:
    """Run at low priority in a process group of its own; echo and return the output."""
    print(f"\n$ {shlex.join(command)}", flush=True)
    process = subprocess.Popen(
        ["nice", "-n", "10", *command], cwd=directory, env=env, start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
    )
    note = cache_root() / "running.json"
    lines: list[str] = []
    try:
        note.write_text(json.dumps({"group": process.pid, "started": _started(process.pid)}), encoding="utf-8")
        assert process.stdout is not None
        for line in process.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            lines.append(line)
        return process.wait(), lines
    finally:
        _end_group(process.pid)
        process.wait()
        note.unlink(missing_ok=True)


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


def idle_workers(idle: float) -> int:
    """How many test processes the machine has room for beside its owner's work.

    They run at low priority, but each also takes up to a gigabyte of memory.
    """
    least, most = WORKERS
    return max(least, min(most, round(idle) - 2))


def _ticks() -> tuple[int, int]:
    """Processor time so far: (idle, all)."""
    with open("/proc/stat", encoding="ascii") as stat:
        spent = [int(field) for field in stat.readline().split()[1:9]]
    return spent[3] + spent[4], sum(spent)


def idle_processors(seconds: int = 2) -> float:
    """How many processors had nothing to do, measured for a moment.

    The load average counts whatever waits for its turn, threads that give way
    to the tests as well: with half of 14 processors idle it stood at 27.
    """
    processors = os.cpu_count() or 1
    try:
        if sys.platform == "darwin":
            # The first sample is the average since the machine started.
            shown = subprocess.run(["top", "-l", "2", "-n", "0", "-s", str(seconds)], capture_output=True, text=True,
                                   timeout=60).stdout
            return processors * float(re.findall(r"([\d.]+)% idle", shown)[-1]) / 100
        idle, spent = _ticks()
        time.sleep(seconds)
        idle_later, spent_later = _ticks()
        return processors * (idle_later - idle) / (spent_later - spent)
    except (OSError, subprocess.SubprocessError, ValueError, IndexError, ZeroDivisionError):
        return processors - os.getloadavg()[0]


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
        self.packages_note = folder / "node-packages"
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
        prune_bytecode(self.bytecode, [self.path.resolve(), *map(Path, self.interpreter["roots"])])

    def environment(self) -> dict[str, str]:
        """The variables of every check run in the tree."""
        environment = {name: value for name, value in os.environ.items()
                       if name not in (*_GIT_LOCATION, "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", SKIP_VARIABLE)}
        environment["PYTHONPYCACHEPREFIX"] = str(self.bytecode)
        environment[TYPESCRIPT_STATE] = str(self.bytecode.parent)
        # pytest-xdist reads the first for `-n auto`, affected_tests.py the second for its limit.
        workers = environment.get("PYTEST_XDIST_AUTO_NUM_WORKERS") or str(idle_workers(idle_processors()))
        environment["PYTEST_XDIST_AUTO_NUM_WORKERS"] = workers
        environment.setdefault(PROCESSES, workers)
        return environment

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

    def place(self, commit: str) -> None:
        """Check ``commit`` out with nothing else beside it."""
        # The user's hooks act on checkouts people work in, not on this one.
        quiet = ("-c", "core.hooksPath=/dev/null")
        packages = self._packages(commit)
        if self._is_ours():
            keep = self.packages_note.is_file() and self.packages_note.read_text(encoding="utf-8") == packages
            excluded = ("-e", "node_modules") if keep else ()
            placed = (_git(self.path, *quiet, "checkout", "--quiet", "--force", "--detach", commit, check=False),
                      _git(self.path, "clean", "-ffdxq", *excluded, check=False))
            if any(done.returncode for done in placed):
                shutil.rmtree(self.path)  # for instance an index lock left by a killed Git
        if not self.path.exists() or not self._is_ours():
            shutil.rmtree(self.path, ignore_errors=True)
            # Twice: a gate killed while Git created the worktree leaves its registration locked.
            _git(self.root, *quiet, "worktree", "add", "--quiet", "--force", "--force", "--detach",
                 str(self.path), commit)
        self.packages_note.write_text(packages, encoding="utf-8")

    def _is_ours(self) -> bool:
        if not (self.path / ".git").is_file():
            return False
        done = _git(self.path, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
        return done.returncode == 0 and Path(done.stdout.strip()) == self.common


def _python(main: Path) -> str:
    venv = main / ".venv/bin/python"
    return str(venv) if venv.exists() else sys.executable


# ------------------------------------------------------------------ judging


# These read files and nothing else: a second run says the same.
SAME_AGAIN = frozenset({"tsc", "lint ratchet", "async blocking check", "scenario coverage", "docs check"})


def _again(failed: dict) -> list[str]:
    """The command limited to what failed, or whole when it stopped early; tests one after the other."""
    from scripts.testing.affected_tests import ASYNC_BLOCKING, LINT_RATCHET

    command = failed["command"]
    is_pytest = "pytest" in command
    for check in (LINT_RATCHET, ASYNC_BLOCKING):
        if check in command and failed["complete"]:
            return [*command[:command.index(check) + 1],
                    *sorted({name.partition(": ")[0] for name in failed["failures"]})]
    if failed["complete"] and failed["files"]:
        command = [part for part in command if not part.startswith("tests/")] + failed["files"]
    if is_pytest and (failed["complete"] or failed["status"] == 5):
        at = command.index("-n")
        # One worker and not this process itself: a test over its time limit ends the process it
        # runs in, and only pytest-xdist then names it and runs the others in a new one.
        # Without the option, one file that cannot be imported would keep the others from running.
        command = [*command[:at], "-n", "1", "--continue-on-collection-errors", *command[at + 2:]]
    return command


def _check(tree: CandidateTree, directory: str, command: list[str], environment: dict[str, str]) -> tuple[int, list[str]]:
    """Run one check again, in the surroundings its first run had."""
    from scripts.testing.affected_tests import CLI_ROOT, cli_environment

    if directory != CLI_ROOT:
        return _run(command, tree.path / directory, env=environment)
    with tempfile.TemporaryDirectory(prefix="openprogram-cli-retry-") as home:
        return _run(command, tree.path / directory, env=cli_environment(home))


def _loose(failed: dict, passed_alone: list[str], untouched: list[str]) -> dict | None:
    """The run that decides about tests which failed among others and passed by themselves.

    One whose file executed nothing of the change has not failed because of it.
    The files of the others run once more as they did at first, with the same
    number of processes; what fails then too is asked of the parent in the same way.
    """
    files = sorted({name.partition("::")[0] for name in passed_alone} - set(untouched))
    if "pytest" not in failed["command"] or not failed["complete"] or not files:
        return None
    return {**failed, "command": [part for part in failed["command"] if not part.startswith("tests/")] + files}


@dataclass
class Verdict:
    second_run: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    broken: list[str] = field(default_factory=list)
    #: What a check of counted work said below the name of a failure.
    numbers: dict[str, str] = field(default_factory=dict)


def _judge_failures(tree: CandidateTree, parent: str, report: dict, environment: dict[str, str],
                    defects: OpenDefects, verdict: Verdict) -> None:
    """Tell what this change broke from what fails by chance or failed before; may leave the parent checked out."""
    from scripts.testing.affected_tests import (
        COUNTED_WORK,
        REQUIRED_NODE_TREE,
        _label,
        adds_work,
        judge,
        numbers_of,
        prepare_web,
    )

    second_run, already, broken = verdict.second_run, verdict.already, verdict.broken
    remaining: list[tuple[dict, list[str]]] = []
    for failed in report["failed"]:
        failed, listed = defects.without(failed)
        already += listed
        if failed is None:
            continue
        command = _again(failed)
        if failed["complete"] and _label(failed["command"]) in SAME_AGAIN:
            remaining.append(({**failed, "command": command}, failed["failures"]))
            continue
        print("\ngate: running what failed once more", flush=True)
        status, lines = _check(tree, failed["directory"], command, environment)
        repeated = judge(failed["directory"], command, status, lines)
        verdict.numbers.update(numbers_of(command, lines))
        still: list[str] = []
        alone: list[str] = []
        if repeated is None:
            alone = failed["failures"] or [_label(failed["command"])]
        elif not repeated.complete:
            broken.append(f"{_label(failed['command'])}: exit {repeated.status} without naming what failed")
        elif not failed["complete"]:
            still = repeated.failures
        else:
            # A test that failed in only one of the two runs has passed once.
            # A file that could not be loaded the first time has not had its tests judged.
            unloaded = tuple(f"{file}:" for file in failed["files"]
                             if {file, f"{file}: {file}"} & set(failed["failures"]))
            still = [name for name in repeated.failures
                     if name in failed["failures"] or name.startswith(unloaded)]
            alone = [name for name in failed["failures"] if name not in repeated.failures]
        if loose := _loose(failed, alone, report.get("untouched", [])):
            print("\ngate: running what passed alone once more beside the others", flush=True)
            status, lines = _check(tree, loose["directory"], loose["command"], environment)
            among_others = judge(loose["directory"], loose["command"], status, lines)
            if among_others and not among_others.complete:
                broken.append(f"{_label(loose['command'])}: exit {among_others.status} without naming what failed")
            again = [name for name in alone if among_others and name in among_others.failures]
            alone = [name for name in alone if name not in again]
            if again:
                remaining.append((loose, again))
        second_run += alone
        if still:
            remaining.append(({**failed, "command": command}, still))
    if not remaining:
        return

    # Arguments that are files in the candidate; the parent may lack some.
    files = {part for failed, _still in remaining for part in failed["command"][2:]
             if (tree.path / failed["directory"] / part).exists()}
    had_packages = (tree.path / REQUIRED_NODE_TREE).is_dir()
    tree.place(parent)
    # Another lockfile takes node_modules away. Without it everything that
    # needs node would fail on the parent and excuse what this change broke.
    if had_packages and (missing_packages := prepare_web(tree.path)):
        raise GateError(f"the parent cannot be compared: {missing_packages}")
    for failed, still in remaining:
        print(f"\ngate: running it on the parent {parent[:10]}", flush=True)
        directory = tree.path / failed["directory"]
        named = files.intersection(failed["command"])
        missing = {part for part in named if not (directory / part).exists()}
        command = [part for part in failed["command"] if part not in missing]
        # Without any file named, a check would judge the whole repository.
        lost_all = bool(named) and missing == named
        before, parents = None, {}
        if not lost_all and directory.is_dir():
            status, lines = _check(tree, failed["directory"], command, environment)
            before, parents = judge(failed["directory"], command, status, lines), numbers_of(command, lines)
        known = {name for name in before.failures
                 if not adds_work(verdict.numbers.get(name, ""), parents.get(name, ""))} if before else set()
        if _label(failed["command"]) not in COUNTED_WORK:  # how far over budget is asked each time
            defects.add(failed, sorted(known))
        already += [name for name in still if name in known]
        broken += [name for name in still if name not in known]


def judge_change(tree: CandidateTree, parent: str, commit: str, change: dict | None = None) -> dict | None:
    """Run the affected tests of ``commit``; what to record, or None when it breaks something.

    In two parts, and only the first when that one breaks: contracts, changed
    tests, what failed last time and the short checks; then the rest. What
    earlier runs proved for this tree is not run again.
    """
    change = change or {"branch": "", "files": []}
    state = tree.fingerprint(commit)
    defects = OpenDefects(tree.common, tree.content(parent), state)
    earlier = tree.path.parent / "earlier.json"
    earlier.write_text(json.dumps(_earlier_runs(tree.common, state, change)), encoding="utf-8")
    report_file = tree.path.parent / "report.json"
    verdict = Verdict()
    run = {"commit": commit, "time": _now(), "environment": state, "change": change, "seconds": {},
           "passed": {"python": {}, "web": [], "commands": []}, "failed": []}
    not_covered = 0
    for part in ("first", "rest"):
        began = time.monotonic()
        environment = tree.environment()  # with as many processes as there is room for now
        # Before each part: a file a test of the first left behind would count as a change in the second.
        tree.place(commit)
        report_file.unlink(missing_ok=True)
        status, _lines = _run(
            [_python(tree.main), "-m", "scripts.testing.affected_tests", "--base", parent, "--run", "--stage", part,
             "--plan", str(tree.path.parent / "plan.json"), "--earlier", str(earlier), "--report", str(report_file)], tree.path, env=environment)
        if not report_file.is_file():
            raise GateError(f"affected_tests stopped before running tests (exit {status})")
        report = json.loads(report_file.read_text(encoding="utf-8"))
        if status != 0 and not report["failed"] and not report["unavailable"]:
            raise GateError(f"affected_tests failed (exit {status}) without naming a check")
        not_covered += len(report["uncovered"])
        run["passed"]["python"].update(report["passed"]["python"])
        for kind in ("web", "commands"):
            run["passed"][kind] = sorted({*run["passed"][kind], *report["passed"][kind]})
        run["failed"] += [file if failed["directory"] == "." else f"{failed['directory']}/{file}"
                          for failed in report["failed"] for file in failed["files"]]
        _keep_durations(tree.common, report["durations"], os.getloadavg()[0])
        _judge_failures(tree, parent, report, environment, defects, verdict)
        run["seconds"][part] = round(time.monotonic() - began, 1)
        spent = "".join(f", {label} {seconds:.0f}" for label, seconds in
                        sorted(report["seconds"].items(), key=lambda one: -one[1]) if seconds >= 1)
        print(f"\ngate: {part} part took {run['seconds'][part]:.0f} s with "
              f"{environment[PROCESSES]} test processes{spent}", flush=True)
        if verdict.broken or report["unavailable"]:
            break
    _keep_run(tree.common, run)

    for title, names in (("passed alone, not counted", verdict.second_run),
                         ("already failing on the parent, not counted", verdict.already),
                         ("FAILED because of this change", verdict.broken)):
        if names:
            print(f"\ngate: {title}:\n  " + "\n  ".join(
                f"{name}\n      {verdict.numbers[name]}" if name in verdict.numbers else name for name in names))
    if verdict.broken:
        if part == "first":
            print("\ngate: stopped here; the rest of the selected tests has not run")
        return None
    if report["unavailable"]:
        raise GateError(f"some selected tests could not run: {report['unavailable']}")
    return {"second_run": verdict.second_run, "already_failing": verdict.already, "not_covered": not_covered}


def ensure_tested(root: Path, parent: str, commit: str, branch: str = "") -> bool:
    """Whether this change has a passing run, testing it when there is no record yet."""
    common = _common_dir(root)
    entries = entries_between(root, parent, commit)
    key = change_key(entries)

    def recorded() -> bool:
        record = _read(common, "passed.jsonl").get(key)
        if record:
            print(f"gate: this change passed at {record['time']}")
        return record is not None

    if not entries or recorded():
        return True
    with machine_lock():
        if recorded():  # by the run this one waited for
            return True
        began = time.monotonic()
        print(f"gate: testing {len(entries)} changed file(s) on {parent[:10]}", flush=True)
        outcome = judge_change(CandidateTree(root), parent, commit,
                               {"branch": branch, "files": [path for path, _meta in entries]})
        duration = round(time.monotonic() - began, 1)
        if outcome is not None:
            _append(common, "passed.jsonl",
                    {"key": key, "time": _now(), "parent": parent, "duration": duration, **outcome})
    print(f"\ngate: {'passed' if outcome is not None else 'not passed'} in {duration:.0f} s. {LIMITS}")
    return outcome is not None


# ----------------------------------------------------------------- commands


def _command(root: Path, paths: list[str]) -> str:
    python = ".venv/bin/python" if (root / ".venv/bin/python").exists() else "python"
    return f"{python} -m scripts.testing.gate -- {shlex.join(paths)}"


def gate_paths(root: Path, named: list[str]) -> int:
    parent, commit, files = commit_of_paths(root, named)
    if not entries_between(root, parent, commit):
        print("gate: these paths do not differ from HEAD")
        return PASSED
    if not ensure_tested(root, parent, commit):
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


def gate_merge(root: Path, branch: str, message: str | None) -> int:
    main = _checkout_of(root, TRUNK)
    if main is None:
        raise GateError(f"no checkout has {TRUNK} checked out")
    tip = _out(root, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
    checkout = _checkout_of(root, branch)
    if checkout is not None and (dirty := _changed_on_disk(checkout)):
        print(f"gate: {checkout} has uncommitted changes, which would stay out of the merge:\n  "
              + "\n  ".join(sorted(dirty)), file=sys.stderr)
        return FAILED
    for _ in range(1 + REBUILDS):
        if _git(root, "merge-base", "--is-ancestor", tip, TRUNK, check=False).returncode == 0:
            print(f"gate: {branch} is already in {TRUNK}")
            return PASSED
        parent = _out(root, "rev-parse", TRUNK)
        commit = commit_of_merge(root, parent, tip, branch, message or f"Merge branch '{branch}' into {TRUNK}")
        # Asked before the tests to save them, and again after: others kept working.
        if _refuse_overwriting(main, parent, commit) or not ensure_tested(root, parent, commit, branch):
            return FAILED
        if _refuse_overwriting(main, parent, commit):
            return FAILED
        done = _fast_forward(main, commit)
        print(done.stdout + done.stderr, end="")
        if done.returncode == 0:
            print(f"gate: {branch} entered {TRUNK} as {commit[:10]}")
            return PASSED
        if _out(root, "rev-parse", TRUNK) == parent:
            return FAILED  # Git said why
        print(f"gate: {TRUNK} moved during the run; building the merge again", flush=True)
    print(f"gate: {TRUNK} moved {1 + REBUILDS} times during the run; try again later", file=sys.stderr)
    return FAILED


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
    arguments = parser.parse_args(argv)
    modes = (arguments.paths, arguments.merge, arguments.check_staged, arguments.unrecorded,
             arguments.all_recorded, arguments.status)
    if sum(map(bool, modes)) != 1:
        parser.error("give paths, --merge, --check-staged, --unrecorded, --all-recorded or --status")
    if arguments.message and not arguments.merge:
        parser.error("--message belongs to --merge")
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
            return gate_merge(root, arguments.merge, arguments.message)
        return gate_paths(root, arguments.paths)
    except KeyboardInterrupt:
        return 128 + signal.SIGINT
    except (GateError, OSError) as error:
        print(f"gate: could not judge this change: {error}", file=sys.stderr)
        return NOT_JUDGED


if __name__ == "__main__":
    sys.exit(main())
