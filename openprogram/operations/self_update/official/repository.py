"""The installation's Git repository and the official line in it.

``repo/`` holds two lines: ``refs/heads/release``, the official code, and
``refs/heads/local``, what runs here, which is the official code plus the
owner's own commits. An installer seeds both with GitHub's ``main``.

An update does not ship Git history. Its code layer carries the commit's
whole source tree as objects, each with its Git blob id, and
:func:`import_official` rebuilds that tree here (only the blobs this
repository lacks are written), checks that it is exactly the published tree,
and commits it on top of ``release`` with fixed metadata. So the official line
here is the seed's commits followed by one local commit per update taken; its
ids differ from GitHub's, and ``refs/openprogram/official/<GitHub commit>``
says which local commit holds which published one. Replaying the owner's
commits only needs ``release`` and ``local`` to share history, which this
keeps, whichever updates a machine skipped.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from openprogram.host._platform import runtime_layout as paths
from openprogram.host._platform.architecture import interpreter_architecture
from openprogram.host._platform.filesystem import move_folder
from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.host._platform.runtime_layout import Layout

from ..versions.removal import remove_tree

LOCAL_REF = "refs/heads/local"
RELEASE_REF = "refs/heads/release"
OFFICIAL_REFS = "refs/openprogram/official/"
GIT_TIMEOUT = 600
COMMITTER = ("OpenProgram", "updates@openprogram.invalid")
_COMMIT = re.compile(r"[0-9a-f]{40}")


class ReleaseError(RuntimeError):
    """An update cannot be used; the message says why, and nothing changed.

    ``zh`` is the same in Chinese. What is wrong inside a published file has no
    sentence of its own there: its English text follows the Chinese one.
    """

    def __init__(self, message: str, zh: str = "") -> None:
        super().__init__(message)
        self.zh = zh or f"无法使用发布的更新：{message}"


def current_platform() -> str:
    """This machine, in the release matrix's ``<platform>-<arch>`` words."""
    system = {"darwin": "macos", "win32": "windows"}.get(sys.platform, sys.platform)
    # The running interpreter's architecture: an x64 install on Windows on Arm
    # updates to the x64 runtime, not to an Arm one it never installed.
    return f"{system}-{interpreter_architecture()}"


# Windows refuses Git the rename of an object it just wrote while a scanner has it open. These
# commands write the same thing again when they are repeated, so they are, after these seconds.
_REPEATABLE_WRITES = frozenset({"commit-tree", "hash-object", "mktree", "update-ref", "write-tree"})
_WRITE_RETRIES = (0.5, 1.0, 2.0)
# An object or a ref that cannot be opened, a ref that cannot be replaced, a lock file another Git has.
# A ref that is not at the expected commit is none of them: that answer stays the same.
_REFUSALS = ("Permission denied", "couldn't set", "Unable to create")


def repeat_refused_write(subcommand: str, run: Callable[[], subprocess.CompletedProcess]) -> subprocess.CompletedProcess:
    """The result of ``run``, a Git command; on Windows, run again while a file it writes is open elsewhere.

    ``run`` gives Git ``LC_ALL=C`` or no language at all, because its message says why it failed.
    """
    for wait in _WRITE_RETRIES:
        completed = run()
        if completed.returncode == 0 or sys.platform != "win32" or subcommand not in _REPEATABLE_WRITES:
            return completed
        message = completed.stderr
        if isinstance(message, bytes):
            message = message.decode("utf-8", "replace")
        if not any(refusal in message for refusal in _REFUSALS):
            return completed
        time.sleep(wait)
    return run()


def git(
    repository: Path, *arguments: str, timeout: float = GIT_TIMEOUT, raw: bool = False,
    input: bytes | str | None = None, env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    """Run Git with no hook, no user config and a fixed committer."""
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_COMMITTER_NAME": COMMITTER[0],
        "GIT_COMMITTER_EMAIL": COMMITTER[1],
        "GIT_EDITOR": "true",
    }
    for name in ("SYSTEMROOT", "SYSTEMDRIVE", "TMPDIR", "TEMP", "TMP", "HOME", "GIT_EXEC_PATH", "GIT_TEMPLATE_DIR"):
        if name in os.environ:
            environment[name] = os.environ[name]
    environment.update(env or {})
    command = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
               "-c", "core.longpaths=true", "-c", "commit.gpgsign=false", *arguments]
    stdin_bytes = input.encode("utf-8") if isinstance(input, str) else input
    try:
        completed = repeat_refused_write(arguments[0], lambda: run_with_deadline(
            command, cwd=str(repository), env=environment, input=stdin_bytes,
            stdin=None if stdin_bytes is not None else subprocess.DEVNULL,
            timeout=timeout,
        ))
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseError(f"git {arguments[0]} could not run: {exc}", f"无法运行 git {arguments[0]}：{exc}") from exc
    if raw:
        return completed
    return subprocess.CompletedProcess(
        completed.args,
        completed.returncode,
        completed.stdout.decode("utf-8", "replace").replace("\r\n", "\n"),
        completed.stderr.decode("utf-8", "replace"),
    )


def git_output(repository: Path, *arguments: str, **options) -> str:
    result = git(repository, *arguments, **options)
    if result.returncode != 0:
        raise ReleaseError(f"git {arguments[0]} failed: {result.stderr.strip()}", f"git {arguments[0]} 失败：{result.stderr.strip()}")
    return result.stdout.strip()


def contains(layout: Layout, commit: str, ref: str) -> bool:
    return git(layout.repo, "merge-base", "--is-ancestor", commit, ref).returncode == 0


def local_official(layout: Layout, published: str) -> str | None:
    """The local commit holding GitHub's commit ``published``, if this repository has it.

    A seed's commits are GitHub's own; an update's are recorded under
    ``refs/openprogram/official/``.
    """
    if _COMMIT.fullmatch(published) is None:
        return None
    mapped = git(layout.repo, "rev-parse", "--verify", "--quiet", f"{OFFICIAL_REFS}{published}^{{commit}}")
    if mapped.returncode == 0:
        return mapped.stdout.strip()
    own = git(layout.repo, "cat-file", "-e", f"{published}^{{commit}}")
    return published if own.returncode == 0 else None


def has_official(layout: Layout, published: str) -> bool:
    """Whether what runs here already contains the published commit."""
    found = local_official(layout, published)
    return found is not None and contains(layout, found, LOCAL_REF)


def missing_blobs(layout: Layout, blobs: Iterable[str]) -> set[str]:
    """The Git blob ids this repository lacks."""
    wanted = sorted(set(blobs))
    if not wanted:
        return set()
    answer = git_output(layout.repo, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                        input="\n".join(wanted) + "\n")
    missing = set()
    for line in answer.splitlines():
        name, _, kind = line.partition(" ")
        if kind.strip() != "blob":
            missing.add(name)
    return missing


def write_blobs(layout: Layout, files: dict[str, Path]) -> None:
    """Write blob ``id -> file`` into the repository, checking each id."""
    if not files:
        return
    ids = list(files)
    written = git_output(layout.repo, "hash-object", "-w", "--no-filters", "--stdin-paths",
                         input="".join(f"{files[name]}\n" for name in ids)).split()
    for expected, actual in zip(ids, written, strict=True):
        if expected != actual:
            raise ReleaseError(f"a source file does not hash to its Git blob {expected[:12]}")


def write_link_blob(layout: Layout, target: str, expected: str) -> None:
    actual = git_output(layout.repo, "hash-object", "-w", "--stdin", input=target)
    if actual != expected:
        raise ReleaseError(f"a source link does not hash to its Git blob {expected[:12]}")


def import_official(
    layout: Layout, *, published: str, tree: str, entries: Iterable[tuple[str, str, str]],
    message: str, when: str,
) -> str:
    """Commit the published tree on top of ``release`` and move ``release`` to it.

    ``entries`` are ``(path, git mode, blob id)``; every blob must be present.
    Returns the local commit. Raises :class:`ReleaseError` when the rebuilt
    tree is not ``tree``.
    """
    existing = local_official(layout, published)
    if existing is not None:
        if not contains(layout, existing, RELEASE_REF):
            git_output(layout.repo, "update-ref", RELEASE_REF, existing)
        return existing
    with tempfile.TemporaryDirectory(prefix="openprogram-index-", ignore_cleanup_errors=True) as scratch:
        index = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        lines = "".join(f"{mode} {blob}\t{path}\n" for path, mode, blob in entries)
        result = git(layout.repo, "update-index", "--add", "--index-info", input=lines, env=index)
        if result.returncode != 0:
            raise ReleaseError(f"the source tree could not be rebuilt: {result.stderr.strip()}")
        built = git_output(layout.repo, "write-tree", env=index)
    if built != tree:
        raise ReleaseError(f"the rebuilt source tree is {built[:12]}, and the update names {tree[:12]}")
    identity = {
        "GIT_AUTHOR_NAME": COMMITTER[0], "GIT_AUTHOR_EMAIL": COMMITTER[1],
        "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when,
    }
    parent = git(layout.repo, "rev-parse", "--verify", "--quiet", f"{RELEASE_REF}^{{commit}}")
    parents = ["-p", parent.stdout.strip()] if parent.returncode == 0 else []
    commit = git_output(layout.repo, "commit-tree", tree, *parents,
                        "-m", f"{message}\n\nOfficial-Commit: {published}", env=identity)
    git_output(layout.repo, "update-ref", f"{OFFICIAL_REFS}{published}", commit)
    git_output(layout.repo, "update-ref", RELEASE_REF, commit)
    return commit


def _readable(repository: Path) -> bool:
    """Whether the local line is here with everything its newest commit needs."""
    if not repository.is_dir():
        return False
    return (git(repository, "fsck", "--connectivity-only", "--no-dangling", LOCAL_REF).returncode == 0
            and git(repository, "archive", "--format=tar", LOCAL_REF, raw=True).returncode == 0)


def rebuild_if_damaged(layout: Layout, published_here: Iterable[str] = ()) -> str | None:
    """Make ``repo/`` usable again when it is not; what was done, or ``None``.

    Every update is built from this repository, so a damaged one would refuse
    them all. The damaged one is kept under another name. Its newest readable
    backup takes its place, with the owner's own commits; without one the line
    starts empty and the next official commit is its first content.
    ``published_here`` are GitHub's commits that versions on disk were made from.
    """
    if _readable(layout.repo):
        return None
    import time

    if layout.repo.exists() or layout.repo.is_symlink():
        move_folder(layout.repo, layout.repo.with_name(f"repo.damaged-{int(time.time())}"))
    for bundle in sorted((layout.root / "repo-backups").glob("*.bundle"), reverse=True):
        _start_repository(layout.repo)
        restored = git(layout.repo, "fetch", "--quiet", "--no-tags", str(bundle), f"{LOCAL_REF}:{LOCAL_REF}")
        if restored.returncode == 0 and _readable(layout.repo) and _restore_official_line(layout, published_here):
            return f"its history was restored from the backup {bundle.name}"
        remove_tree(layout.repo)
    _start_repository(layout.repo)
    moment = {"GIT_AUTHOR_NAME": COMMITTER[0], "GIT_AUTHOR_EMAIL": COMMITTER[1]}
    empty = git_output(layout.repo, "mktree", input="")
    root = git_output(layout.repo, "commit-tree", empty, "-m", "The history starts again here", env=moment)
    for ref in (LOCAL_REF, RELEASE_REF):
        git_output(layout.repo, "update-ref", ref, root)
    return "its history starts again, because no backup of it could be read"


def _start_repository(repository: Path) -> None:
    repository.mkdir(parents=True)
    git_output(repository, "init", "--quiet", "--bare", "--initial-branch=local", ".")


def _restore_official_line(layout: Layout, published_here: Iterable[str]) -> bool:
    """Find the official commits in a restored local line; a backup holds only that line."""
    log = git_output(layout.repo, "log", "--first-parent", "--format=%H %(trailers:key=Official-Commit,valueonly,separator=%x20)",
                     LOCAL_REF)
    known = set(published_here)
    newest = None
    for line in log.splitlines():
        commit, _, published = line.partition(" ")
        published = published.strip()
        if _COMMIT.fullmatch(published):
            git_output(layout.repo, "update-ref", f"{OFFICIAL_REFS}{published}", commit)
        elif commit not in known:
            continue
        newest = newest or commit
    if newest is None:
        return False
    git_output(layout.repo, "update-ref", RELEASE_REF, newest)
    return True


def needs_new_shell(layout: Layout, name: str, shell_compat: object, base: str) -> tuple[str, str] | None:
    """Why the installed shell cannot host an update, if so, in English and Chinese; a shell staged for the next restart does not count."""
    if paths.shell_hosts(layout, shell_compat, base, staged=False):
        return None
    if paths.shell_hosts(layout, shell_compat, staged=False):
        return (f"{name} moves Python to {paths.base_minor(base)}, and the installed launcher is built for another line",
                f"{name} 使用 Python {paths.base_minor(base)}，而已安装的启动器是为另一个版本构建的")
    return f"{name} needs a newer signed shell", f"{name} 需要更新的已签名 App 外壳"
