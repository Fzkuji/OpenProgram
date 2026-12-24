"""Stop the suite from changing the checkout it runs from or the person's own files.

The suite runs inside a real repository (often the shared ``dev`` checkout) on
a machine where ``~/.openprogram`` and ``~/.openprogram-dev`` hold the stable
and development instances' data, and the home folder and ``%LOCALAPPDATA%``
hold the settings and sign-ins of other programs. A test that runs ``git worktree add`` from the
process's working directory, or ``git init --bare`` on a path that resolves to
the checkout's ``.git``, or that writes a log through a path captured before
HOME was redirected, changes those for real: branches pile up under
``op/wt/``, ``core.bare`` flips and the checkout stops working, a test's
events land in the stable instance's log, or another program starts with
settings a test wrote.

``install`` adds a process-wide audit hook (``sys.addaudithook``) that refuses
four things while a test runs and records which test tried:

* a git command that would change the protected repository — its working tree
  or its common ``.git`` directory — through the process's working directory,
  ``-C``, ``--git-dir`` or ``GIT_DIR``; read-only commands pass;
* opening for writing, creating, renaming, removing or changing the mode of any
  path inside the protected ``.git`` directory or the person's folders (the
  home, ``%APPDATA%`` and ``%LOCALAPPDATA%``), and opening a SQLite database
  there. ``tests/conftest.py`` names the folders below them that stay writable:
  the temporary folder, the checkout and the caches of the package managers;
* starting a process whose environment names one of the person's folders as its
  home or settings folder, or an OpenProgram process whose environment names no
  home, since that child would resolve the real one;
* reaching the person's keychain: running macOS' ``security``, or starting a
  browser that would ask for the keychain. Under a temporary home there is none,
  so macOS asks the person at the screen to make one. A browser a test starts
  itself needs ``--use-mock-keychain``, which Playwright always passes.
A refused operation raises ``RealStateWrite`` (a ``PermissionError``), and
the test that made it fails at teardown even if the code under test swallowed
the error. A Python process a test starts refuses the same writes itself
(``tests/support/python_start``) and notes them for the test that started it.
A process that is not Python, or a Python that starts with ``-I``, ``-E`` or
without ``PYTHONPATH``, is covered by the check of its environment alone.
``snapshot`` / ``compare`` are the session-end backstop for the repository.
"""
from __future__ import annotations

import functools
import hashlib
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Iterable, Optional

from tests.support.python_start import real_folders
from tests.support.python_start.real_folders import Folders, RealStateWrite, variants as _variants

# Git reads these before anything else; inherited from a hook or a shell that
# set them, they would point every ``git`` a test runs at the real repository.
GIT_LOCATION_VARIABLES = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
    "GIT_PREFIX",
)

# Subcommands that never change a repository (``status`` may refresh the
# index's stat cache, which changes no content).
_READ_ONLY = frozenset({
    "rev-parse", "status", "log", "diff", "show", "ls-files", "ls-tree", "cat-file",
    "for-each-ref", "describe", "merge-base", "rev-list", "show-ref", "grep", "blame",
    "check-ignore", "check-attr", "name-rev", "shortlog", "var", "help", "version",
    "diff-tree", "diff-index", "diff-files", "count-objects", "verify-commit", "archive",
    "ls-remote", "cherry", "range-diff", "check-ref-format", "show-branch", "fsck",
    "cat-file", "hash-object", "patch-id", "mailinfo", "whatchanged", "annotate",
})
_CONFIG_READS = frozenset({
    "--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l",
    "--get-color", "--get-colorbool", "get", "list",
})
_CONFIG_WRITES = frozenset({
    "--unset", "--unset-all", "--add", "--replace-all", "--rename-section",
    "--remove-section", "--edit", "-e",
})
_LIST_FLAGS = frozenset({"--list", "-l", "--show-current", "-a", "-r", "--all", "--remotes",
                         "-v", "-vv", "--verbose", "--contains", "--merged", "--no-merged",
                         "--points-at", "--format", "--sort"})

# What a program reads to find the person's files and settings.
FOLDER_VARIABLES = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")


class Guard:
    """``real_home`` is a run on the person's own home (``OPENPROGRAM_TEST_REAL_HOME``)."""

    def __init__(self, repo_tops: list[Path], git_common_dir: Optional[Path], folders: Folders,
                 real_home: bool = False):
        self.repo_top = tuple(v for top in repo_tops for v in _variants(top))
        self.git_dir = _variants(git_common_dir)
        self.folders = folders
        self.real_home = real_home
        self.handed_down: Optional[Path] = None
        self.violations: list[str] = []
        self._lock = threading.Lock()
        self._busy = threading.local()
        self.current_test = "<collection>"

    # -- bookkeeping -------------------------------------------------------

    def refuse(self, what: str) -> None:
        message = f"{self.current_test}: {what}"
        with self._lock:
            self.violations.append(message)
        raise RealStateWrite(f"test isolation: {what} (see tests/support/host_guard.py)")

    def take(self) -> list[str]:
        with self._lock:
            taken, self.violations = self.violations, []
        if self.handed_down is not None:
            notes = Path(f"{self.handed_down}.writes")
            if notes.exists():
                taken += notes.read_text(encoding="utf-8").splitlines()
                notes.unlink()
        return taken

    def allow(self, path) -> None:
        """Let the run write below ``path``, which the person named for it."""
        self.folders.allow(path)
        if self.handed_down is not None:
            self.folders.save(self.handed_down)

    def hand_down(self, file: Path) -> None:
        """Have the Python processes this one starts refuse the same writes."""
        self.folders.save(file)
        self.handed_down = file
        os.environ[real_folders.VARIABLE] = str(file)
        start = os.path.dirname(real_folders.__file__)
        others = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p and p != start]
        os.environ["PYTHONPATH"] = os.pathsep.join([start, *others])

    # -- the hook ----------------------------------------------------------

    def __call__(self, event: str, args) -> None:
        paths = _WRITTEN(event)
        if (paths is None and event != "subprocess.Popen") or getattr(self._busy, "on", False):
            return
        self._busy.on = True
        try:
            if paths is None:
                self.on_popen(args)
                return
            for path in paths(args):
                if hit := self.folders.hit(path):
                    self.refuse(f"{event} would change {hit}")
        finally:
            self._busy.on = False

    def on_popen(self, args) -> None:
        executable, argv, cwd, env = (tuple(args) + (None, None, None, None))[:4]
        self._check_environment(env)
        if isinstance(argv, str) and os.name == "nt":
            argv = _windows_arguments(argv)  # Windows starts a process with one command line
        if isinstance(argv, (str, bytes, os.PathLike)):
            return  # a shell string; not parsed
        try:
            argv = [os.fsdecode(a) if isinstance(a, (bytes, os.PathLike)) else str(a) for a in (argv or ())]
        except TypeError:
            return
        if not argv:
            return
        name = os.path.basename(argv[0]).lower()
        if name.endswith(".exe"):
            name = name[:-4]
        if name == "git":
            self._check_git(argv[1:], cwd, env)
        elif name == "security" and sys.platform == "darwin":
            self.refuse(f"ran `security {' '.join(argv[1:2])}`; the keychain is the person's")
        elif sys.platform == "darwin" and _asks_for_the_keychain(argv):
            self.refuse(f"started {os.path.basename(argv[0])} without --use-mock-keychain; "
                        "macOS would ask the person for a keychain")
        elif (not self.real_home and env is not None and _runs_openprogram(name, argv)
              and not {"HOME", "USERPROFILE"} & env.keys()):
            self.refuse(f"started {' '.join(argv[:3])} without a home; it would look up the real one")

    def child_environment(self, env):
        """``env`` with the guard still on a ``PYTHONPATH`` that a test set for the process it starts."""
        start = os.path.dirname(real_folders.__file__)
        if (self.handed_down is None or not isinstance(env, dict) or not env.get(real_folders.VARIABLE)
                or not isinstance(path := env.get("PYTHONPATH"), str) or start in path.split(os.pathsep)):
            return env
        return {**env, "PYTHONPATH": os.pathsep.join([*filter(None, [path]), start])}

    def _check_environment(self, env) -> None:
        if self.real_home:
            return
        environ = os.environ if env is None else env
        if os.name == "nt" and (at := environ.get("HOMEPATH")) and not environ.get("USERPROFILE"):
            if hit := self.folders.hit((environ.get("HOMEDRIVE") or "") + at):  # what Windows looks at next
                self.refuse(f"started a process with HOMEPATH set to {hit}")
        for name in FOLDER_VARIABLES:
            if (value := environ.get(name)) and (hit := self.folders.hit(value)):
                self.refuse(f"started a process with {name} set to {hit}")

    def _check_git(self, rest: list[str], cwd, env) -> None:
        if not (self.repo_top or self.git_dir):
            return
        environ = os.environ if env is None else env
        base = os.path.abspath(os.fsdecode(cwd)) if cwd is not None else os.getcwd()
        git_dir = environ.get("GIT_DIR") if hasattr(environ, "get") else None
        i = 0
        while i < len(rest):
            arg = rest[i]
            if arg == "-C" and i + 1 < len(rest):
                base = os.path.join(base, rest[i + 1])
                i += 2
            elif arg in ("-c", "--namespace", "--exec-path", "--config-env") and i + 1 < len(rest):
                i += 2
            elif arg.startswith("--git-dir="):
                git_dir = arg.split("=", 1)[1]
                i += 1
            elif arg == "--git-dir" and i + 1 < len(rest):
                git_dir = rest[i + 1]
                i += 2
            elif arg.startswith("-"):
                i += 1
            else:
                break
        sub, sub_args = (rest[i], rest[i + 1:]) if i < len(rest) else ("", [])
        if _read_only(sub, sub_args):
            return
        positional = [a for a in sub_args if not a.startswith("-")]
        if git_dir:
            targets = [os.path.join(base, os.fsdecode(git_dir))]
        elif sub == "init" and positional:
            # ``git init <dir>`` acts on <dir> (``--bare`` on an existing
            # ``.git`` turns that checkout bare).
            targets = [os.path.join(base, positional[-1])]
        elif sub == "clone":
            # Reads its source; writes only the new directory. ``--depth 1`` is no argument of either.
            named = [a for before, a in zip(["", *sub_args], sub_args)
                     if not a.startswith("-") and before not in _CLONE_OPTIONS_WITH_A_VALUE]
            targets = [os.path.join(base, named[1])] if len(named) > 1 else []
        else:
            targets = [base]
        for target in targets:
            target = os.path.abspath(target)
            if self._in_protected_repo(target):
                self.refuse(f"ran `git {' '.join(rest)}` against the repository at {target}")

    def _in_protected_repo(self, path: str) -> bool:
        for prefix in self.git_dir:
            if path == prefix or path.startswith(prefix + os.sep):
                return True
        # Inside the working tree: git discovers the checkout unless a closer
        # repository sits between the path and the top.
        for top in self.repo_top:
            if path == top or path.startswith(top + os.sep):
                probe = path
                while probe != top and len(probe) > len(top):
                    if os.path.exists(os.path.join(probe, ".git")):
                        return False
                    probe = os.path.dirname(probe)
                return True
        return False


_CLONE_OPTIONS_WITH_A_VALUE = frozenset({
    "--depth", "-b", "--branch", "-o", "--origin", "-c", "--config", "--reference", "--filter", "-j", "--jobs",
    "--template", "--separate-git-dir", "--shallow-since", "--shallow-exclude", "-u", "--upload-pack",
})


def _runs_openprogram(name: str, argv: list[str]) -> bool:
    """A child that would load OpenProgram and resolve its state directory."""
    if name == "openprogram":
        return True
    if not name.startswith("python"):
        return False
    for i, arg in enumerate(argv[1:-1], start=1):
        if arg == "-m" and argv[i + 1].split(".")[0] in ("openprogram", "tests"):
            return True
    return any(arg.startswith("-c") and "openprogram" in arg for arg in argv[1:3]) or (
        len(argv) > 2 and argv[1] == "-c" and "openprogram" in argv[2])


def _asks_for_the_keychain(argv: list[str]) -> bool:
    """A Chromium browser started with a profile of its own and the real keychain."""
    return ("/Contents/MacOS/" in argv[0] and any(arg.startswith("--user-data-dir") for arg in argv)
            and "--use-mock-keychain" not in argv)


def _read_only(sub: str, args: list[str]) -> bool:
    if sub in _READ_ONLY or sub == "":
        return True
    flags = {a.split("=", 1)[0] for a in args if a.startswith("-")}
    positional = [a for a in args if not a.startswith("-")]
    if sub == "config":
        if flags & _CONFIG_WRITES or positional[:1] in (["set"], ["unset"], ["rename-section"],
                                                        ["remove-section"], ["edit"]):
            return False
        return bool(flags & _CONFIG_READS) or positional[:1] in (["get"], ["list"]) or len(positional) <= 1
    if sub in ("branch", "tag"):
        return not positional or bool(flags & _LIST_FLAGS)
    if sub == "worktree":
        return positional[:1] == ["list"]
    if sub in ("stash", "notes", "remote", "reflog"):
        return not positional or positional[0] in ("list", "show", "-v", "get-url")
    if sub == "symbolic-ref":
        return len(positional) <= 1 and "-d" not in flags and "--delete" not in flags
    return False


_WRITTEN = real_folders.WRITTEN.get


def _windows_arguments(line: str) -> list[str]:
    """The arguments a Windows program reads from its command line."""
    import ctypes

    split = ctypes.windll.shell32.CommandLineToArgvW
    split.restype = ctypes.POINTER(ctypes.c_wchar_p)
    count = ctypes.c_int()
    found = split(ctypes.c_wchar_p(line), ctypes.byref(count))
    if not found:
        return []
    try:
        return found[:count.value]
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(found, ctypes.c_void_p))


def persons_folders(named: Iterable, allowed: Iterable) -> Folders:
    """The folders ``named`` and the account's home, whatever ``HOME`` says.

    A process started by a run (an xdist worker, a nested pytest) has that
    run's variables, so it also takes over the folders that run protects.
    """
    from openprogram.state.paths import _account_home

    inherited = real_folders.load(os.environ.get(real_folders.VARIABLE, ""))
    return Folders([*named, _account_home(), *(inherited.refused() if inherited else ())], allowed)


def repository_of(root: Path) -> tuple[list[Path], Optional[Path]]:
    """The checkout's tops (this worktree and the main checkout) and its
    common ``.git`` directory, or ``([], None)`` outside a repository."""
    env = {k: v for k, v in os.environ.items() if k not in GIT_LOCATION_VARIABLES}
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--path-format=absolute",
             "--show-toplevel", "--git-common-dir"],
            capture_output=True, text=True, timeout=10, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return [], None
    lines = out.stdout.split("\n")
    if out.returncode != 0 or len(lines) < 2 or not lines[0] or not lines[1]:
        return [], None
    top, common = Path(lines[0]), Path(lines[1])
    tops = [top]
    if common.name == ".git" and common.parent != top:
        tops.append(common.parent)
    return tops, common


def snapshot(git_common_dir: Optional[Path], test_home: Path) -> dict:
    """What a leak from a child process would change: the repository's
    config, and worktrees registered into it from this run's test home."""
    if git_common_dir is None:
        return {}
    config = git_common_dir / "config"
    try:
        digest = hashlib.sha256(config.read_bytes()).hexdigest()
    except OSError:
        digest = None
    home = os.path.realpath(str(test_home))
    ours = []
    worktrees = git_common_dir / "worktrees"
    try:
        for entry in sorted(worktrees.iterdir()):
            try:
                gitdir = (entry / "gitdir").read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if os.path.realpath(gitdir).startswith(home) or gitdir.startswith(str(test_home)):
                ours.append(gitdir)
    except OSError:
        pass
    return {"config": digest, "worktrees_from_this_run": ours}


def compare(before: dict, after: dict) -> list[str]:
    problems = []
    if before.get("config") != after.get("config"):
        problems.append("the repository's .git/config changed during the run")
    added = sorted(set(after.get("worktrees_from_this_run", ())) - set(before.get("worktrees_from_this_run", ())))
    if added:
        problems.append("worktrees were registered in the real repository: " + ", ".join(added))
    return problems


def install(guard: Guard) -> None:
    if (started_with := sys.modules.get("real_folders")) is not None:
        started_with.taken_over = True
    sys.addaudithook(guard)
    start = subprocess.Popen.__init__

    @functools.wraps(start)
    def started(self, *args, **kwargs):
        if "env" in kwargs:
            kwargs["env"] = guard.child_environment(kwargs["env"])
        start(self, *args, **kwargs)

    subprocess.Popen.__init__ = started
