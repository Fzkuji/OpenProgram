"""Per-folder Git state for the composer's git pills.

Every working folder a conversation uses (the main project folder and
each additional working directory) gets a small pill in the composer's
environment row. This module answers what that pill shows and performs
the things its menu can do:

* :func:`folder_status` — branch, upstream ahead/behind, the folder's
  uncommitted change counts (untracked text files count as added
  lines) and, unless a ``summary`` is asked for, the repository's
  worktrees, default branch, remote and (on request) local branches.
  Three git commands for a summary, none of them on the network.
* :func:`open_pull_request` — a branch's pull request on GitHub, or its
  merge request on GitLab, with a summary of its CI checks. Asks the
  service that hosts the repository, so it is a request of its own.
  Where ``gh`` would take its token from macOS' keychain
  (:func:`gh_asks_keychain`), it runs only as the person asks for it.
* :func:`switch_branch` — ``git switch`` (optionally ``-c``) in place.
  Uncommitted changes travel with the switch exactly as plain git
  allows; git's own refusal is returned as the error.
* :func:`create_worktree` — ``git worktree add`` for a branch in a
  sibling ``<repo>-worktrees/<branch>`` folder. Never touches the
  source checkout's files. A folder inside the repository opens as
  that folder of the new worktree.
* :func:`create_pull_request` — push the current branch and open a PR
  with ``gh pr create``, which requires the GitHub CLI, signed in; for a
  repository on GitLab a merge request (:mod:`.merge_requests`).

Everything git answers is read on demand; nothing of it is cached or
polled: a file can change without the index, HEAD or a ref changing, so
none of them proves an earlier count. A branch's pull request is a network
request and is kept for ``_PR_CACHE_TTL_S``, and where ``gh`` is for
``_GH_CACHE_TTL_S``.
All git calls run with ``GIT_OPTIONAL_LOCKS=0`` so a status read never
contends with the user's own git commands.

A folder on a machine that keeps its own files (an SSH host, a WSL
distribution) is read by the git there: inside :func:`on_machine` every git
command, and ``gh``, goes through the machine's shell, with that machine's
Git settings and its sign-in to GitHub. ``remote`` in such a status says so.
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from contextvars import ContextVar
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator, Mapping, NamedTuple, Optional

from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS, keep_long_paths
from openprogram.state.worktree.github_problems import problem_of, refusal_text
from openprogram.state.worktree.include_sync import sync_include_files

_GIT_TIMEOUT = 10
#: The commands that compare every tracked file, on a busy machine.
_SCAN_TIMEOUT = 30
_NETWORK_TIMEOUT = 90
_MAX_BRANCHES = 50
_PR_CACHE_TTL_S = 30.0
_GH_CACHE_TTL_S = 60.0
_worktree_lock = threading.Lock()
_cache_lock = threading.Lock()
_pr_cache: dict[tuple[str, str], tuple[float, "dict[str, Any] | FolderGitError | None"]] = {}
_gh_cache: tuple[float, Any, Optional[str]] = (0.0, None, None)
#: Where the installers of ``gh`` put it, for a Worker whose ``PATH`` is from
#: before the installation or, on macOS, has no Homebrew.
_GH_PLACES = tuple(
    str(Path(os.environ[name], "GitHub CLI", "gh.exe")) for name in ("ProgramFiles", "ProgramFiles(x86)")
    if os.environ.get(name)
) if sys.platform == "win32" else ("/opt/homebrew/bin/gh", "/usr/local/bin/gh")


def _which_gh() -> Optional[str]:
    if _machine_shell.get() is not None:
        return _program_there("gh")
    global _gh_cache
    fn = shutil.which
    now = time.monotonic()
    with _cache_lock:
        expires_at, cached_fn, cached = _gh_cache
        if cached_fn is fn and now < expires_at:
            return cached
    found = fn("gh") or next((place for place in _GH_PLACES if os.path.isfile(place)), None)
    with _cache_lock:
        # Looked for again at once where it is missing: the person may be installing it.
        _gh_cache = (now + (_GH_CACHE_TTL_S if found else 0.0), fn, found)
    return found


#: The shell command that prints where a machine has a program; a command over SSH has no login ``PATH``.
_FIND = ('PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:/home/linuxbrew/.linuxbrew/bin:/snap/bin:$HOME/.local/bin"; '
         "command -v ")
_gh_on_machines: dict[str, tuple[float, str]] = {}


def _program_there(name: str) -> Optional[str]:
    """``gh`` or ``glab`` on the machine of :func:`on_machine`."""
    shell, key = _machine_shell.get(), _place_key(name)
    assert shell is not None
    kept = _gh_on_machines.get(key)
    if kept is not None and time.monotonic() < kept[0]:
        return kept[1]
    try:
        code, out, _err = shell(_FIND + name, None, _GIT_TIMEOUT)
    except ConnectionError as exc:
        raise _GitTimeout() from exc
    found = out.decode("utf-8", "replace").strip()
    if code or not found.startswith("/"):
        return None
    _gh_on_machines[key] = (time.monotonic() + _GH_CACHE_TTL_S, found)
    return found


def gh_asks_keychain() -> bool:
    """Whether ``gh`` would look for its token in macOS' keychain.

    It does for every host its ``hosts.yml`` has no ``oauth_token`` of, unless
    the environment has one. Only the file and the environment are looked at.
    On another machine ``gh`` has nobody to ask, so it does not."""
    if sys.platform != "darwin" or _machine_shell.get() is not None:
        return False
    import yaml
    folder = os.environ.get("GH_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "gh")
    try:
        hosts = yaml.safe_load(Path(folder, "hosts.yml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        hosts = None
    in_file = {host: isinstance(kept, dict) and bool(kept.get("oauth_token"))
               for host, kept in hosts.items()} if isinstance(hosts, dict) else {}
    if os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"):
        in_file["github.com"] = True
    return not in_file or not all(in_file.values())


def asks_keychain(place: Any) -> bool:
    """Whether a request to the service ``place`` (:class:`.git_hosts.GitHost`) would open macOS' keychain."""
    if place.kind == "gitlab":
        from openprogram.state.worktree import gitlab_api

        return gitlab_api.asks_keychain(place.server)
    return gh_asks_keychain()


def _invalidate_pr_cache(root: str, branch: str) -> None:
    with _cache_lock:
        _pr_cache.pop((_place_key(root), branch), None)


class FolderGitError(ValueError):
    """A user-facing failure (bad input or a git / gh refusal).

    ``code`` names a refusal the UI handles specially (``"overwrite"``:
    the switch would clobber uncommitted changes, ``files`` lists them;
    ``"stash_conflict"``: carried changes did not apply cleanly and stay
    in the stash; the codes of :mod:`.github_problems` for what ``gh`` or
    GitHub refused, or :mod:`.gitlab_api` for GitLab). ``detail`` is git's own
    output for the fine print, ``command`` what the person can type in a
    terminal to allow it, and ``host`` the service that refused
    (:meth:`.git_hosts.GitHost.view`), where it is not GitHub.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        files: list[str] | None = None,
        detail: str | None = None,
        command: str | None = None,
        host: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.command = command
        self.host = host
        self.code = code
        self.files = files or []
        self.detail = detail

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": str(self)}
        if self.code:
            out["code"] = self.code
        if self.files:
            out["files"] = list(self.files)
        if self.detail:
            out["detail"] = self.detail
        if self.command:
            out["command"] = self.command
        if self.host:
            out["host"] = self.host
        return out


def gh_missing() -> FolderGitError:
    return FolderGitError("the GitHub CLI (gh) is not installed", code="gh_missing")


def gh_refusal(proc: "subprocess.CompletedProcess[str]", what: str = "gh") -> FolderGitError:
    """What a command that asked GitHub refused, with its reason as ``code``."""
    said = refusal_text(proc.stderr) or refusal_text(proc.stdout)
    return FolderGitError(said or f"{what} failed", code=problem_of(said, proc.returncode))


class _GitTimeout(FolderGitError):
    """A read git did not finish. It says nothing about the folder, least of
    all that it is not a repository."""

    def __init__(self) -> None:
        super().__init__("git did not answer in time", code="git_timeout")


class _NotTrusted(FolderGitError):
    """Git reads no repository that belongs to another user, unless ``safe.directory`` names it.

    So it is with most repositories on a network share: Windows gives them the
    server's owner. OpenProgram leaves the decision and Git's settings to the
    person, and passes on the command that Git names.
    """

    def __init__(self, said: str) -> None:
        super().__init__("Git does not open this repository, because it belongs to another user",
                         code="dubious_ownership", detail=said, command=_allow_command(said))


_ALLOW = re.compile(r"^\s*(git config --global --add safe\.directory) (\S.*?)\s*$", re.M)


def _allow_command(said: str) -> Optional[str]:
    """The command in git's message that has it open the repository.

    Git writes the folder in single quotes, which the Command Prompt takes as
    part of its name; double quotes hold it there, in PowerShell and in Git Bash.
    """
    found = _ALLOW.search(said)
    if not found:
        return None
    command, folder = found.groups()
    if sys.platform == "win32" and _machine_shell.get() is None and re.fullmatch(r"'[^'\"$`]*'", folder):
        folder = f'"{folder[1:-1]}"'
    return f"{command} {folder}"


def _env(more: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {**os.environ, **(more or {})}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    # What git refuses is recognised by its English words, whatever language the person has set.
    env["LC_ALL"] = "C"
    return env


#: ``shell(command, data, timeout) -> (exit code, stdout, stderr)`` in bytes:
#: a machine's shell, as ``host.machines.remote.RemoteFS.run`` is.
MachineShell = Callable[[str, "bytes | None", float], "tuple[int, bytes, bytes]"]
_machine_shell: ContextVar[Optional[MachineShell]] = ContextVar("folder_git_machine_shell", default=None)
#: The id of that machine, or "".
_machine_name: ContextVar[str] = ContextVar("folder_git_machine_name", default="")


@contextlib.contextmanager
def on_machine(shell: Optional[MachineShell], name: str = "") -> Iterator[None]:
    """Run git through ``shell`` in this block; None is this computer. ``name`` tells machines apart."""
    token, name_token = _machine_shell.set(shell), _machine_name.set(name)
    try:
        yield
    finally:
        _machine_name.reset(name_token)
        _machine_shell.reset(token)


def machine_name() -> str:
    """The id of the machine git runs on in this block; "" for this computer."""
    return _machine_name.get()


def _place_key(root: str) -> str:
    """``root`` told apart from the same path on another machine."""
    return f"{_machine_name.get()}\0{root}"


def _run_there(
    shell: MachineShell, argv: list[str], timeout: float, cwd: str | None = None, data: str | None = None,
) -> subprocess.CompletedProcess[str]:
    # 127 and 255 mean a failed connection to the caller's shell; here they are git's.
    enter = f"cd -- {shlex.quote(cwd)} || exit 1\n" if cwd else ""
    command = ("GIT_OPTIONAL_LOCKS=0 GIT_TERMINAL_PROMPT=0 GH_PROMPT_DISABLED=1 LC_ALL=C; "
               "export GIT_OPTIONAL_LOCKS GIT_TERMINAL_PROMPT GH_PROMPT_DISABLED LC_ALL\n"
               f"{enter}{shlex.join(argv)}\nc=$?; case $c in 127|255) exit 1;; esac; exit $c")
    try:
        code, out, err = shell(command, None if data is None else data.encode("utf-8"), timeout)
    except ConnectionError as exc:
        # Like a git that does not answer: it says nothing about the folder.
        raise subprocess.TimeoutExpired(argv, timeout) from exc
    return subprocess.CompletedProcess(argv, code, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))


def _run(argv: list[str], timeout: float, cwd: str | None = None,
         data: str | None = None, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """``argv`` where the folder is, with ``data`` as its standard input."""
    shell = _machine_shell.get()
    if shell is not None:
        return _run_there(shell, argv, timeout, cwd, data)
    return run_with_deadline(
        argv, cwd=cwd, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=_env(env), **({} if data is None else {"input": data}),
    )


def _git(cwd: str, *args: str, timeout: int = _GIT_TIMEOUT) -> tuple[int, str, str]:
    try:
        proc = _run(["git", *LONG_PATH_OPTIONS, "-C", cwd, *args], timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr.strip()


def _read(cwd: str, *args: str, timeout: int = _SCAN_TIMEOUT) -> tuple[int, str, str]:
    """:func:`_git` for a command that only reads. In a folder opened for the first time it starts none of
    the programs the folder's own Git configuration names (``git_programs``).

    Raises :class:`_GitTimeout` when git does not finish.
    """
    from openprogram.state.store.project import git_programs

    words, env = git_programs.reading(cwd, args) if _machine_shell.get() is None else (args, None)
    try:
        proc = _run(["git", *LONG_PATH_OPTIONS, "-C", cwd, *words], timeout, **({"env": env} if env else {}))
    except subprocess.TimeoutExpired as exc:
        raise _GitTimeout() from exc
    except OSError as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr.strip()


def _git_ok(cwd: str, *args: str, timeout: int = _GIT_TIMEOUT) -> str:
    code, out, err = _git(cwd, *args, timeout=timeout)
    if code:
        raise FolderGitError(err or f"git {args[0]} failed")
    return out


def _folder(path: object) -> str:
    if not isinstance(path, str) or not path.strip():
        raise FolderGitError("a folder path is required")
    if _machine_shell.get() is not None:
        if not path.startswith("/"):
            raise FolderGitError("the folder path must be absolute")
        return path  # git there says whether it exists
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise FolderGitError("the folder path must be absolute")
    if not p.is_dir():
        raise FolderGitError("the folder does not exist", code="folder_missing")
    return str(p)


class _Place(NamedTuple):
    """Where a folder is in its repository."""

    root: str       # the top of its checkout
    common: str     # the Git directory all checkouts of the repository share
    git_dir: str    # this checkout's own one; ``common`` in the main checkout
    prefix: str     # the folder below ``root``: "pkg/app/", or "" at the top


def checkout_root(folder: str) -> Optional[str]:
    """The top of the checkout ``folder`` is in, or None outside of one (or
    when git does not say)."""
    try:
        place = _place(folder)
    except FolderGitError:
        return None
    return place.root if place else None


def _place(folder: str) -> Optional[_Place]:
    """None outside of a repository. Raises :class:`_NotTrusted` for one that git refuses to open."""
    code, out, err = _read(
        folder, "rev-parse", "--path-format=absolute",
        "--show-toplevel", "--git-common-dir", "--git-dir", "--show-prefix",
    )
    if code and "dubious ownership" in err:
        raise _NotTrusted(err)
    lines = out.split("\n", 3)  # the prefix comes last: it alone may hold a line break
    if code or len(lines) < 4 or not lines[0]:
        return None
    return _Place(lines[0], lines[1], lines[2], lines[3].removesuffix("\n"))


# How many fields stand before the file's name in each kind of entry.
_FIELDS_BEFORE_NAME = {"1": 8, "2": 9, "u": 10, "?": 1}


def _parse_status_v2(out: str, prefix: str) -> dict[str, Any]:
    """Branch header + change counts from ``status --porcelain=v2 -z``.

    Git names files from the top of the checkout. The counts are of those
    under ``prefix``; ``outside`` is how many others have changes. A file
    moved into or out of the folder is a change on both sides.
    ``tracked_names`` and ``untracked_names`` are the files counted.
    """
    info: dict[str, Any] = {
        "branch": None, "head": None, "upstream": None,
        "ahead": 0, "behind": 0, "files": 0, "untracked": 0, "conflicts": 0, "outside": 0,
        "tracked_names": [], "untracked_names": [],
    }
    entries = iter(out.split("\0"))
    for entry in entries:
        if entry.startswith("# branch.oid "):
            oid = entry[len("# branch.oid "):]
            info["head"] = None if oid == "(initial)" else oid[:8]
        elif entry.startswith("# branch.head "):
            head = entry[len("# branch.head "):]
            info["branch"] = None if head == "(detached)" else head
        elif entry.startswith("# branch.upstream "):
            info["upstream"] = entry[len("# branch.upstream "):]
        elif entry.startswith("# branch.ab "):
            m = re.match(r"# branch\.ab \+(\d+) -(\d+)", entry)
            if m:
                info["ahead"], info["behind"] = int(m.group(1)), int(m.group(2))
        elif entry[:1] in _FIELDS_BEFORE_NAME:
            kind = entry[0]
            *fields, name = entry.split(" ", _FIELDS_BEFORE_NAME[kind])
            names = [name]
            if kind == "2":
                old_name = next(entries, "")
                if fields[-1].startswith("R"):  # a copy leaves the old file as it was
                    names.append(old_name)
            inside = [name.startswith(prefix) for name in names]
            info["outside"] += not all(inside)
            if any(inside):
                info["files"] += 1
                info["conflicts"] += kind == "u"
                info["untracked"] += kind == "?"
                info["untracked_names" if kind == "?" else "tracked_names"] += [
                    name for name, here in zip(names, inside) if here
                ]
    return info


#: More names than this go to git as their folder: a command line is limited
#: (32,767 characters on Windows).
_MAX_DIFF_NAMES = 200
_MAX_DIFF_CHARS = 16_000


def _line_counts(root: str, prefix: str, names: list[str], has_head: bool) -> tuple[int, int]:
    """Insertions / deletions against HEAD of ``names``, the tracked files
    ``git status`` found changed under ``prefix``. Naming them keeps git from
    comparing every other file of the checkout a second time."""
    if not names:
        return 0, 0
    if len(names) > _MAX_DIFF_NAMES or sum(map(len, names)) > _MAX_DIFF_CHARS:
        names = [prefix or "."]
    code, out, _ = _read(
        root, "--literal-pathspecs", "diff", "--numstat", "-z", "HEAD" if has_head else "--cached", "--", *names,
    )
    if code:
        return 0, 0
    added = removed = 0
    for record in out.split("\0"):
        parts = record.split("\t")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            added += int(parts[0])
            removed += int(parts[1])
    return added, removed


_MAX_UNTRACKED_FILES = 500
_MAX_UNTRACKED_BYTES = 1 << 20


def _untracked_lines(root: str, names: list[str]) -> int:
    """Lines in the untracked text files ``git status`` named — new files count as added lines.

    Bounded: at most 500 files, each at most 1 MiB; binary files skipped.
    """
    shell = _machine_shell.get()
    if shell is not None:
        return _untracked_lines_there(shell, root, names[:_MAX_UNTRACKED_FILES])
    total = 0
    for rel in names[:_MAX_UNTRACKED_FILES]:
        path = Path(root) / rel
        try:
            if not path.is_file() or path.stat().st_size > _MAX_UNTRACKED_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if not data or b"\0" in data[:8000]:
            continue
        total += data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
    return total


def _untracked_lines_there(shell: MachineShell, root: str, names: list[str]) -> int:
    if not names:
        return 0
    count = ('find "$@" -maxdepth 0 -type f -size -2049 -exec grep -Ihc "" {} +')
    try:
        _code, out, _err = shell(f"cd {shlex.quote(root)} && xargs -0 sh -c {shlex.quote(count)} sh 2>/dev/null",
                                 b"".join(b"./" + name.encode("utf-8") + b"\0" for name in names), _SCAN_TIMEOUT)
    except ConnectionError:
        return 0
    return sum(int(line) for line in out.split() if line.isdigit())


def _worktrees(root: str) -> list[dict[str, Any]]:
    code, out, _ = _read(root, "worktree", "list", "--porcelain")
    if code:
        return []
    rows: list[dict[str, Any]] = []
    for block in out.strip().split("\n\n"):
        row: dict[str, Any] = {"path": None, "branch": None, "detached": False}
        for line in block.splitlines():
            if line.startswith("worktree "):
                row["path"] = line[len("worktree "):]
            elif line.startswith("branch "):
                row["branch"] = line[len("branch "):].removeprefix("refs/heads/")
            elif line == "detached":
                row["detached"] = True
            elif line == "bare":
                row["bare"] = True
        if row["path"] and not row.get("bare"):
            rows.append(row)
    for index, row in enumerate(rows):
        row["is_main"] = index == 0  # git always lists the main worktree first
        row["is_current"] = _same_path(row["path"], root)
    return rows


def _folders_in(checkouts: list[str], prefix: str) -> list[str]:
    """The folder at ``prefix`` in each of the checkouts of the repository, or
    a checkout's top where its branch has no such folder."""
    shell = _machine_shell.get()
    if shell is None:
        folders = [Path(checkout, prefix) for checkout in checkouts]
        return [str(folder) if prefix and folder.is_dir() else checkout
                for folder, checkout in zip(folders, checkouts)]
    if not prefix or not checkouts:
        return checkouts
    folders = [str(PurePosixPath(checkout, prefix)) for checkout in checkouts]
    try:
        _code, out, _err = shell("\n".join(f"[ -d {shlex.quote(folder)} ] && echo 1 || echo 0" for folder in folders),
                                 None, _GIT_TIMEOUT)
    except ConnectionError:
        return checkouts
    there = out.split()
    return [folder if index < len(there) and there[index] == b"1" else checkouts[index]
            for index, folder in enumerate(folders)]


def _folder_in(checkout: str, prefix: str) -> str:
    return _folders_in([checkout], prefix)[0]


def _same_path(a: str, b: str) -> bool:
    if _machine_shell.get() is not None:
        return PurePosixPath(a) == PurePosixPath(b)  # git names both by their real path
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return a == b


def _default_branch(root: str) -> Optional[str]:
    code, out, _ = _read(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if code == 0 and out.strip():
        return out.strip().split("/", 1)[-1]
    for name in ("main", "master"):
        if _read(root, "show-ref", "--verify", "--quiet", f"refs/heads/{name}")[0] == 0:
            return name
    return None


def _branches(root: str) -> list[str]:
    code, out, _ = _read(
        root, "for-each-ref", "--sort=-committerdate",
        f"--count={_MAX_BRANCHES}", "--format=%(refname:short)", "refs/heads",
    )
    return [b for b in out.splitlines() if b] if code == 0 else []


def _open_pr(root: str, branch: str) -> Optional[dict[str, Any]]:
    """The branch's pull request, or None when it has none.

    Raises when GitHub or GitLab was not asked or did not answer: that says
    nothing about the pull request.
    """
    from openprogram.state.worktree import git_hosts, merge_requests

    place = git_hosts.of_folder(root)
    if not git_hosts.is_supported(place):
        raise git_hosts.unsupported(place, branch)
    if place.kind != git_hosts.GITLAB:
        gh = _which_gh()
        if not gh:
            raise git_hosts.explained(place, gh_missing())
    key = (_place_key(root), branch)
    now = time.monotonic()
    with _cache_lock:
        entry = _pr_cache.get(key)
    if entry is None or now >= entry[0]:
        found: dict[str, Any] | FolderGitError | None
        try:
            found = (merge_requests.of_branch(place, root, branch) if place.kind == git_hosts.GITLAB
                     else _ask_for_pr(gh, root, branch))
        except FolderGitError as exc:
            found = git_hosts.explained(place, exc)
        entry = (now + _PR_CACHE_TTL_S, found)
        with _cache_lock:
            _pr_cache[key] = entry
    if isinstance(entry[1], FolderGitError):
        raise entry[1]
    return entry[1]


def _ask_for_pr(gh: str, root: str, branch: str) -> Optional[dict[str, Any]]:
    import json
    try:
        proc = _run(
            [gh, "pr", "view", branch, "--json", "number,url,state,title,isDraft,statusCheckRollup"], 8, cwd=root)
    except subprocess.TimeoutExpired as exc:
        raise FolderGitError("GitHub did not answer in time", code="gh_offline") from exc
    except OSError as exc:
        raise FolderGitError(str(exc)) from exc
    if proc.returncode:
        refused = gh_refusal(proc)
        if refused.code == "pull_not_found":
            return None
        raise refused
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    if not isinstance(data, dict) or not data.get("url"):
        return None
    return {**{k: data.get(k) for k in ("number", "url", "state", "title", "isDraft")},
            "checks": _checks_summary(data.get("statusCheckRollup"))}


_PASSED = {"SUCCESS", "NEUTRAL", "SKIPPED"}
_FAILED = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}
_MAX_FAILED_NAMES = 10


def check_rows(rollup: object) -> list[dict[str, Any]]:
    """A PR's CI checks (GitHub check runs and commit statuses), one row each.

    A check that has not finished is ``pending``; a finished one ``passed`` or
    ``failed`` by its ``conclusion``.
    """
    rows: list[dict[str, Any]] = []
    for item in rollup if isinstance(rollup, list) else ():
        if not isinstance(item, dict):
            continue
        if item.get("__typename") == "StatusContext" or "context" in item:
            name, outcome, url = item.get("context"), str(item.get("state") or "").upper(), item.get("targetUrl")
            finished = outcome not in {"PENDING", "EXPECTED", ""}
        else:
            name, outcome, url = item.get("name"), str(item.get("conclusion") or "").upper(), item.get("detailsUrl")
            finished = str(item.get("status") or "").upper() == "COMPLETED"
        rows.append({
            "name": str(name or "check"), "url": url if isinstance(url, str) else None, "conclusion": outcome,
            "outcome": "failed" if finished and outcome in _FAILED
            else "passed" if finished and outcome in _PASSED else "pending",
        })
    return rows


def _checks_summary(rollup: object) -> Optional[dict[str, Any]]:
    """Counts of a PR's :func:`check_rows`, or ``None`` when it has no checks.

    ``failed`` names up to ten failing checks with their detail links.
    """
    return summary_of_rows(check_rows(rollup))


def summary_of_rows(rows: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The summary of rows in the form of :func:`check_rows`."""
    if not rows:
        return None
    failed = [{"name": row["name"], "url": row["url"]} for row in rows if row["outcome"] == "failed"]
    return {
        "total": len(rows), "passed": sum(row["outcome"] == "passed" for row in rows),
        "pending": sum(row["outcome"] == "pending" for row in rows), "failed_count": len(failed),
        "failed": failed[:_MAX_FAILED_NAMES],
    }


def open_pull_request(path: object, branch: object) -> Optional[dict[str, Any]]:
    """``branch``'s pull request on GitHub with its checks, or None.

    A network request of one to eight seconds, so :func:`folder_status`
    answers without it. For GitLab it is a merge request, whose summary has
    the same form. Only for a branch of this repository: ``gh`` also
    takes a URL or a number there, which would read a pull request of any
    repository the owner can see.
    """
    root = _require_repo(path)
    name = branch.strip() if isinstance(branch, str) else ""
    if not name or name.startswith("-"):
        raise FolderGitError("a branch name is required")
    if _read(root, "show-ref", "--verify", "--quiet", f"refs/heads/{name}")[0]:
        raise FolderGitError(f"{name!r} is not a branch of this repository")
    return _open_pr(root, name)


def folder_status(
    path: object, *, include_branches: bool = False, include_pr: bool = False, summary: bool = False,
) -> dict[str, Any]:
    """Git state of one working folder. Never raises for a non-repo.

    The folder can be inside a larger checkout. Branch, worktrees and pull
    request are the checkout's; ``changes`` counts the folder's own files, as
    the Review pane lists them, and names the rest only as ``outside``. Each
    worktree's ``folder`` is what a project here opens as in it.

    ``summary`` is what the pill shows and leaves out what only its menu
    does: ``worktrees``, ``default_branch``, ``has_remote``, ``host`` (the
    service of ``origin``, :meth:`.git_hosts.GitHost.view`), ``gh_available``
    (whether that service can be asked: ``gh`` is there, or it is GitLab, whose
    public projects need no sign-in) and ``gh_asks_keychain``.

    A status with ``is_repo`` and ``error`` is a read git did not finish; with
    ``code`` ``dubious_ownership`` git refuses the repository because it is
    another user's, ``detail`` is what git says and ``command`` what allows it.
    """
    try:
        folder = _folder(path)
    except FolderGitError as exc:
        return {"path": path, "is_repo": False, "error": str(exc)}
    try:
        return _status(folder, include_branches=include_branches, include_pr=include_pr, summary=summary)
    except _GitTimeout as exc:
        return {"path": folder, "is_repo": True, "error": str(exc)}
    except _NotTrusted as exc:
        return {"path": folder, "is_repo": True, **exc.as_dict()}


def _status(folder: str, *, include_branches: bool, include_pr: bool, summary: bool) -> dict[str, Any]:
    place = _place(folder)
    if not place:
        return {"path": folder, "is_repo": False}
    root, prefix = place.root, place.prefix
    code, out, err = _read(root, "status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all")
    if code:
        return {"path": folder, "is_repo": True, "root": root, "error": err or "git status failed"}
    info = _parse_status_v2(out, prefix)
    insertions, deletions = _line_counts(root, prefix, info["tracked_names"], has_head=info["head"] is not None)
    insertions += _untracked_lines(root, info["untracked_names"])
    remote = _machine_shell.get() is not None
    path_type = PurePosixPath if remote else Path
    repo_dir = str(path_type(place.common).parent) if place.common.endswith("/.git") else root
    status: dict[str, Any] = {
        "path": folder,
        "is_repo": True,
        "root": root,
        "repo": repo_dir,
        "repo_name": path_type(repo_dir).name,
        "branch": info["branch"],
        "head": info["head"],
        "upstream": info["upstream"],
        "ahead": info["ahead"],
        "behind": info["behind"],
        "changes": {
            "files": info["files"],
            "untracked": info["untracked"],
            "conflicts": info["conflicts"],
            "insertions": insertions,
            "deletions": deletions,
            "outside": info["outside"],
        },
        "is_worktree": place.git_dir != place.common,
    }
    if remote:
        status["remote"] = True
    if not summary:
        rows = _worktrees(root)
        folders = _folders_in([row["path"] for row in rows], prefix)
        status["worktrees"] = [{**row, "folder": folder} for row, folder in zip(rows, folders)]
        status["default_branch"] = _default_branch(root)
        from openprogram.state.worktree import git_hosts

        remotes = git_hosts.remotes(root)
        host = git_hosts.of_remotes(remotes)
        status["has_remote"] = "origin" in remotes
        status["host"] = host.view(info["branch"])
        status["gh_available"] = host.kind == git_hosts.GITLAB or (
            git_hosts.is_supported(host) and _which_gh() is not None)
        status["gh_asks_keychain"] = status["gh_available"] and asks_keychain(host)
    if include_branches:
        status["branches"] = _branches(root)
    if include_pr and info["branch"] and status.get("has_remote"):
        try:
            status["pr"] = _open_pr(root, info["branch"])
        except FolderGitError:
            status["pr"] = None
    return status


def _check_branch_name(root: str, branch: object) -> str:
    if not isinstance(branch, str) or not branch.strip() or branch.strip().startswith("-"):
        raise FolderGitError("a branch name is required")
    name = branch.strip()
    if _git(root, "check-ref-format", "--branch", name)[0]:
        raise FolderGitError(f"{name!r} is not a valid branch name")
    return name


def checked_out(root: str) -> Optional[str]:
    """The branch the checkout is on, or None."""
    code, out, _err = _read(root, "branch", "--show-current")
    return out.strip() or None if code == 0 else None


def _require_place(path: object) -> _Place:
    place = _place(_folder(path))
    if not place:
        raise FolderGitError("the folder is not inside a Git repository", code="not_a_repository")
    return place


def _require_repo(path: object) -> str:
    return _require_place(path).root


_OVERWRITE_HEADERS = (
    "would be overwritten by checkout:",
    "would be overwritten by merge:",
)


def _overwritten_files(stderr: str) -> list[str] | None:
    """Files git refuses to clobber, or None when the error is something else."""
    if not any(h in stderr for h in _OVERWRITE_HEADERS):
        return None
    files: list[str] = []
    for line in stderr.splitlines():
        if line.startswith("\t"):
            files.append(line.strip())
    return files


def _switch(root: str, name: str, create: bool) -> None:
    code, _out, err = _git(root, "switch", *(["-c"] if create else []), name, timeout=60)
    if not code:
        return
    files = _overwritten_files(err)
    if files is not None:
        raise FolderGitError(
            f"switching to {name!r} would overwrite uncommitted changes",
            code="overwrite", files=files, detail=err,
        )
    raise FolderGitError(err or "git switch failed", detail=err or None)


def switch_branch(
    path: object, branch: object, *, create: bool = False, carry: bool = False,
) -> dict[str, Any]:
    """Check out ``branch`` in place (``create`` makes it from HEAD).

    Plain git lets uncommitted changes ride along when they don't touch
    files that differ between the branches; when they do, git refuses and
    this raises ``FolderGitError(code="overwrite", files=[...])``.
    ``carry`` instead stashes everything (untracked included), switches,
    and pops the stash. A pop that conflicts leaves the stash in place
    and raises ``code="stash_conflict"``, so nothing is lost either way.
    """
    root = _require_repo(path)
    name = _check_branch_name(root, branch)
    if not carry:
        _switch(root, name, create)
        return folder_status(path, include_branches=True)

    before = _git(root, "stash", "list")[1]
    _git_ok(root, "stash", "push", "--include-untracked", "-m", f"openprogram: carry to {name}", timeout=60)
    stashed = _git(root, "stash", "list")[1] != before
    try:
        _switch(root, name, create)
    except FolderGitError:
        if stashed:
            _git(root, "stash", "pop", timeout=60)
        raise
    if stashed:
        code, _out, err = _git(root, "stash", "pop", timeout=60)
        if code:
            raise FolderGitError(
                f"switched to {name!r}, but the carried changes did not apply cleanly; "
                "they are kept in the latest stash (stash@{0})",
                code="stash_conflict", detail=err or None,
            )
    return folder_status(path, include_branches=True)


def default_worktree_path(root: str, branch: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", branch).strip("-.") or "worktree"
    source = (PurePosixPath if _machine_shell.get() is not None else Path)(root)
    return str(source.parent / f"{source.name}-worktrees" / slug)


def _make_room(target: str) -> None:
    """Create the folder ``target`` goes in; :class:`FolderGitError` when ``target`` is there."""
    shell = _machine_shell.get()
    if shell is None:
        path = Path(target)
        if path.exists():
            raise FolderGitError(f"{target} already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        return
    quoted, parent = shlex.quote(target), shlex.quote(str(PurePosixPath(target).parent))
    try:
        code, _out, err = shell(f"[ ! -e {quoted} ] || exit 3; mkdir -p -- {parent}", None, _GIT_TIMEOUT)
    except ConnectionError as exc:
        raise FolderGitError(str(exc)) from exc
    if code == 3:
        raise FolderGitError(f"{target} already exists")
    if code:
        raise FolderGitError(err.decode("utf-8", "replace").strip() or f"{target} cannot be created")


def create_worktree(path: object, branch: object) -> dict[str, Any]:
    """Add a worktree for ``branch`` (new from HEAD if it doesn't exist).

    The worktree lands next to the repository, never inside it, so the
    source checkout's files and uncommitted changes stay where they are.
    Returns the status of the folder that opens in it: the one at the same
    place as ``path`` (:func:`_folder_in`).
    """
    place = _require_place(path)
    root, prefix = place.root, place.prefix
    name = _check_branch_name(root, branch)
    for row in _worktrees(root):
        if row.get("branch") == name:
            raise FolderGitError(f"branch {name!r} is already checked out at {row['path']}")
    target = default_worktree_path(root, name)
    with _worktree_lock:
        _make_room(target)
        exists = _git(root, "show-ref", "--verify", "--quiet", f"refs/heads/{name}")[0] == 0
        if exists:
            _git_ok(root, "worktree", "add", "--", target, name, timeout=120)
        else:
            _git_ok(root, "worktree", "add", "-b", name, "--", target, "HEAD", timeout=120)
        if _machine_shell.get() is None:
            keep_long_paths(target, lambda *args: _git(target, *args)[:2])
            copied = sync_include_files(root, target)
            if copied.failed:
                logging.getLogger(__name__).warning(".worktreeinclude: not copied to %s: %s", target, copied.failed)
    return folder_status(_folder_in(target, prefix))


def _push_owner(root: str) -> Optional[str]:
    """The GitHub account or organization ``origin`` belongs to."""
    code, out, _err = _read(root, "remote", "get-url", "origin")
    found = re.search(r"[/:]([^/:]+)/[^/]+?/?$", out.strip()) if code == 0 else None
    return found.group(1) if found else None


def create_pull_request(
    path: object, *, base: object = None, title: object = None, body: object = None, draft: bool = False,
    repository_owner: str | None = None,
) -> dict[str, Any]:
    """Push the current branch and open a pull request for it.

    Only committed work is included. Without ``title`` the title and text
    come from the commits (``gh pr create --fill``). ``repository_owner`` is
    the owner of the repository the pull request goes to: when ``origin`` is a
    fork of it, the branch is named with the fork's owner. Returns ``{"url",
    "number", "existing"}``.
    """
    from openprogram.state.worktree import git_hosts, merge_requests

    root = _require_repo(path)
    place = git_hosts.of_folder(root)
    if not git_hosts.is_supported(place):
        raise git_hosts.unsupported(place)
    gh = None if place.kind == git_hosts.GITLAB else _which_gh()
    if not gh and place.kind != git_hosts.GITLAB:
        raise git_hosts.explained(place, gh_missing())
    if title is not None and (not isinstance(title, str) or not title.strip()):
        raise FolderGitError("the pull request needs a title")
    status = folder_status(root, include_pr=True)
    if status.get("error"):
        raise FolderGitError(status["error"])
    branch = status.get("branch")
    if not branch:
        raise FolderGitError("check out a branch first; HEAD is detached", code="no_branch")
    if status.get("pr") and str(status["pr"].get("state", "")).upper() == "OPEN":
        return {"url": status["pr"]["url"], "number": status["pr"].get("number"), "existing": True}
    if not status.get("has_remote"):
        raise FolderGitError("this repository has no 'origin' remote", code="no_remote")
    target = base.strip() if isinstance(base, str) and base.strip() else status.get("default_branch")
    if not target:
        raise FolderGitError("couldn't determine the base branch")
    target = _check_branch_name(root, target)
    if branch == target:
        raise FolderGitError(f"you're on {target}; switch to a feature branch first", code="no_commits")
    code, out, _ = _git(root, "rev-list", "--count", f"origin/{target}..HEAD")
    if code == 0 and out.strip() == "0":
        raise FolderGitError(f"no commits ahead of {target}; commit your changes first", code="no_commits")
    if place.kind == git_hosts.GITLAB:
        merge_requests.push(place, root)
        made = merge_requests.open_from_branch(place, root, branch, base=target, title=title, body=body, draft=draft)
        _invalidate_pr_cache(root, branch)
        return made
    code, _out, err = _git(root, "push", "-u", "origin", "HEAD", timeout=_NETWORK_TIMEOUT)
    if code:
        raise FolderGitError(err or "git push failed", code=problem_of(err))
    fork = _push_owner(root) if repository_owner else None
    head = f"{fork}:{branch}" if fork and fork.lower() != str(repository_owner).lower() else branch
    # The text goes through stdin: it can be longer than a Windows command line.
    text = str(body or "") if title is not None else None
    try:
        proc = _run(
            [gh, "pr", "create", *(["--fill"] if title is None else ["--title", " ".join(title.split()), "--body-file", "-"]),
             "--head", head, "--base", target, *(["--draft"] if draft else [])],
            _NETWORK_TIMEOUT, cwd=root, data=text,
        )
    except subprocess.TimeoutExpired as exc:
        raise FolderGitError("GitHub did not answer in time", code="gh_offline") from exc
    except OSError as exc:
        raise FolderGitError(str(exc)) from exc
    if proc.returncode:
        raise gh_refusal(proc, "gh pr create")
    urls = re.findall(r"https?://\S+", proc.stdout)
    if not urls:
        raise FolderGitError("gh did not report the pull request URL")
    url = urls[-1]
    _invalidate_pr_cache(root, branch)
    m = re.search(r"/pull/(\d+)", url)
    return {"url": url, "number": int(m.group(1)) if m else None, "existing": False}
