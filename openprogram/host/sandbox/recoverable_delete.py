"""Recoverable deletion for agent commands, kept per run.

A deletion made while agent work is bound (a turn, a background execution, a
scheduled task, a claimed job, or :func:`bind_trash_scope`) moves the file
into ``<state>/trash/<owner>/<run>`` with a ``manifest.jsonl`` record, unless
``execution.native_delete`` is on. Child processes get shims for rm, rmdir,
unlink, ``find -delete`` and ``git clean`` on PATH, a Python
``sitecustomize`` and a Node preload. Docker containers and SSH hosts use
``remote_delete``; ``trash_retention`` bounds the trash by age and size.

This is an interception convenience, not a security boundary. A child can
bypass it by using an absolute system binary, disabling Python startup hooks,
or making direct syscalls.
"""
from __future__ import annotations

import contextvars
import errno
import functools
import json
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator
from openprogram.host._platform.filesystem import container_path, deep_directory, filesystem_path, replace_file
from openprogram.host.sandbox import windows_entries


TRASH_ENV = "OPENPROGRAM_RECOVERABLE_TRASH"
#: The folder holding the shims, so a shim can find the real command past it.
SHIMS_ENV = "OPENPROGRAM_DELETE_SHIMS"
ORIGIN_FILE = "origin.json"
CONTAINERS_DIR = "containers"
#: The folder of the trash for third-party harness sessions (``app_removals.trash_root``); no runs.
SESSIONS_DIR = "sessions"
#: Suffix added to ``*.app`` directories stored in macOS trash so LaunchServices does not index them.
_TRASHED_BUNDLE_SUFFIX = ".op-trashed"
#: The commands whose deletions the shell shims take over.
SHIMMED_COMMANDS = ("rm", "rmdir", "unlink", "find", "git")
_rename = os.rename
_unlink = os.unlink
_rmdir = os.rmdir
_rmtree = shutil.rmtree
_SAFE_RMTREE_SUPPORTED = (
    hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and os.scandir in os.supports_fd
    and os.open in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.rmdir in os.supports_dir_fd
)
_manifest_lock = threading.Lock()
_shims_lock = threading.Lock()


class _SourceCleanupFailed(Exception):
    def __init__(self, path: str, error: BaseException) -> None:
        self.path = path
        self.error = error


def _exists(path: str) -> bool:
    # An empty path is nothing, and not the current folder it is absolute as.
    return bool(path) and os.path.lexists(filesystem_path(path))


def _tree_path(path: str) -> str:
    """``path`` spelled so that everything below it opens (:func:`deep_directory`)."""
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return path
    return os.fspath(deep_directory(path))


def _absolute(path: str) -> str:
    # Of a path with the extended-length prefix os.path.abspath too drops a
    # last name's dots and spaces, which the prefix is there to keep.
    return path if os.name == "nt" and path.startswith("\\\\?\\") else os.path.abspath(path)


def _comparable(path: str) -> str:
    """``path`` without Windows' extended-length prefix, to compare with others.

    Not for opening: without the prefix Windows drops a name's trailing dots
    and spaces, which names another file.
    """
    if os.name != "nt" or not path.startswith("\\\\?\\"):
        return path
    return "\\\\" + path[8:] if path[4:8].upper() == "UNC\\" else path[4:]


def _safe_segment(value: str | None, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", value or "").strip("._")
    return (cleaned or fallback)[:80]


@dataclass(frozen=True)
class TrashScope:
    """Who a deletion is attributed to.

    ``owner`` and ``run`` name the run's trash folder (``<base>/<owner>/<run>``,
    on this computer or on the machine the command runs on); ``origin`` is
    what ``openprogram trash list`` says about it, kept in ``origin.json``.
    """

    owner: str
    run: str
    origin: dict[str, Any] = field(default_factory=dict)

    @property
    def segments(self) -> tuple[str, str]:
        return (_safe_segment(self.owner, "owner"), _safe_segment(self.run, "run"))


_bound_scope: contextvars.ContextVar[TrashScope | None] = contextvars.ContextVar(
    "openprogram_trash_scope", default=None,
)


@contextmanager
def bind_trash_scope(owner: str, run: str, **origin: Any) -> Iterator[TrashScope]:
    """Attribute the deletions of commands started here to ``owner``/``run``.

    For agent work that runs without a conversation turn, such as a
    scheduled command or a watch check. Inside a turn the turn's scope
    applies without this.
    """
    scope = TrashScope(owner, run, {key: value for key, value in origin.items() if value})
    token = _bound_scope.set(scope)
    try:
        yield scope
    finally:
        _bound_scope.reset(token)


def native_delete() -> bool:
    """Whether the user turned recoverable deletion off (``execution.native_delete``)."""
    from openprogram.state.settings import setting_value

    return bool(setting_value("execution.native_delete"))


def current_trash_scope() -> TrashScope | None:
    """The scope deletions started from this context are attributed to.

    In order: a scope bound with :func:`bind_trash_scope`; the session's
    foreground turn; an execution bound to this context that is not the
    foreground turn (a background Job's body); the claimed Job. None when
    no agent work is bound here, or when ``execution.native_delete`` is on.
    """
    if native_delete():
        return None
    bound = _bound_scope.get()
    if bound is not None:
        return bound
    from openprogram.host import runtime_facts
    from openprogram.state.facts import execution as execution_facts

    session_id = execution_facts.current_session_id()
    if session_id:
        token = runtime_facts.foreground_turn(session_id)
        if token is not None:
            return TrashScope(session_id, token.execution_id,
                              {"kind": "turn", "session_id": session_id, "run_id": token.execution_id})
        execution_id = execution_facts.current_execution_id()
        if execution_id:
            return TrashScope(session_id, execution_id,
                              {"kind": "execution", "session_id": session_id, "run_id": execution_id})
    job_id = getattr(execution_facts.current_job_resource_context(), "job_id", None)
    if job_id:
        return TrashScope(session_id or "jobs", f"job-{job_id}",
                          {"kind": "job", "session_id": session_id, "job_id": job_id})
    return None


def trash_base() -> Path:
    """This computer's trash: the run folders, the file panel's, and the
    folders Docker containers keep theirs in (``containers/<name>``)."""
    from openprogram.state.paths import get_state_dir

    return get_state_dir() / "trash"


def container_trash_dir(container: str) -> Path:
    """The folder on this computer a Docker container's trash lives in.

    Mounted into the container at the same path (``container_path`` on
    Windows), like the conversation's folders, so it outlives the container being recreated.
    """
    return trash_base() / CONTAINERS_DIR / _safe_segment(container, "container")


def current_trash_root() -> Path | None:
    """The current run's trash directory on this computer, if agent work is bound."""
    scope = current_trash_scope()
    if scope is None:
        return None
    return trash_base().joinpath(*scope.segments)


def write_origin(root: Path, scope: TrashScope) -> None:
    """Record where a run's deletions came from, once, next to its manifest."""
    path = root / ORIGIN_FILE
    if not scope.origin or path.exists():
        return
    _atomic_write(path, json.dumps(scope.origin, ensure_ascii=True, sort_keys=True), 0o600)


def _trash_root(explicit: str | os.PathLike[str] | None = None) -> Path:
    value = explicit or os.environ.get(TRASH_ENV)
    if not value:
        raise RuntimeError(f"{TRASH_ENV} is not set")
    return Path(value).absolute()


def _safe_rmtree_supported() -> bool:
    return _SAFE_RMTREE_SUPPORTED


def _empty_directory_fd(fd: int) -> None:
    with os.scandir(fd) as entries:
        for entry in entries:
            try:
                child_fd = os.open(
                    entry.name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=fd,
                )
            except OSError as exc:
                if exc.errno not in {errno.ENOTDIR, errno.ELOOP}:
                    raise
                _unlink(entry.name, dir_fd=fd)
                continue
            try:
                _empty_directory_fd(child_fd)
            finally:
                os.close(child_fd)
            _rmdir(entry.name, dir_fd=fd)


def _windows_remove(operation: Callable[[str], None], path: str) -> None:
    """``operation`` on ``path``, also where it is marked read-only.

    Windows refuses to delete a read-only file (every Git object is one) or
    folder; POSIX asks the folder it is in.
    """
    try:
        operation(path)
    except PermissionError:
        if not os.lstat(path).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
            raise
        os.chmod(path, stat.S_IWRITE)
        operation(path)


def _windows_rmtree(path: str) -> None:
    # Not shutil.rmtree: it calls os.unlink and os.rmdir by name, and inside
    # an agent's Python those are the shims, which would move every entry of
    # a tree that is already in the trash into the trash again.
    if os.path.islink(path) or windows_entries.is_junction(path):
        _windows_remove(_unlink, path)
        return
    with os.scandir(path) as entries:
        children = [(entry.path, entry.is_dir(follow_symlinks=False)) for entry in entries]
    for child, is_dir in children:
        if is_dir:
            _windows_rmtree(child)
        else:
            _windows_remove(_unlink, child)
    _windows_remove(_rmdir, path)


def _physical_unlink(path: str) -> None:
    if os.name == "nt":
        _windows_remove(_unlink, filesystem_path(path))
    else:
        _unlink(path)


def _physical_rmtree(path: str) -> None:
    if os.name == "nt":
        # Windows has no dir_fd/O_NOFOLLOW equivalent in Python. Recoverable
        # deletion is an interception convenience rather than a sandbox
        # boundary, so keep directory recovery functional there and retain
        # the fd-relative, symlink-race-resistant implementation on POSIX.
        _windows_rmtree(_tree_path(path))
        return
    if not _safe_rmtree_supported():
        if os.path.islink(path):
            _unlink(path)
        else:
            _rmtree(path)
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _empty_directory_fd(fd)
    finally:
        os.close(fd)
    _rmdir(path)


def _copy_tree(source: str, destination: str) -> None:
    source, destination = _tree_path(source), _tree_path(destination)
    if os.name != "nt":
        shutil.copytree(source, destination, symlinks=True)
        return
    # copytree knows no junction: it would copy what one points to.
    junctions: list[str] = []

    def leave_out(folder: str, names: list[str]) -> list[str]:
        found = [name for name in names if windows_entries.is_junction(os.path.join(folder, name))]
        junctions.extend(os.path.join(folder, name) for name in found)
        return found

    shutil.copytree(source, destination, symlinks=True, ignore=leave_out)
    for path in junctions:
        windows_entries.copy_junction(path, destination + path[len(source):])


def _copy_then_delete(
    source: str,
    destination: str,
    kind: str,
    before_cleanup: Callable[[str], None] | None = None,
) -> None:
    partial = destination + ".partial-" + uuid.uuid4().hex
    try:
        if kind == "symlink":
            os.symlink(os.readlink(filesystem_path(source)), filesystem_path(partial))
        elif kind == "directory":
            _copy_tree(source, partial)
        elif kind == "junction":
            windows_entries.copy_junction(filesystem_path(source), filesystem_path(partial))
        else:
            shutil.copy2(filesystem_path(source), filesystem_path(partial), follow_symlinks=False)
        _rename(filesystem_path(partial), filesystem_path(destination))
    except Exception:
        if _exists(partial):
            _physical_rmtree(partial) if _kind(partial) == "directory" else _physical_unlink(partial)
        raise

    name = os.path.basename(source)
    if os.name == "nt":
        name = name[:180]  # with what is added, a name has at most 255 characters
    quarantine = os.path.join(
        os.path.dirname(source), f".{name}.openprogram-delete-{uuid.uuid4().hex}",
    )
    try:
        _rename(filesystem_path(source), filesystem_path(quarantine))
        if before_cleanup is not None:
            before_cleanup(quarantine)
    except Exception:
        if _exists(quarantine) and not _exists(source):
            _rename(filesystem_path(quarantine), filesystem_path(source))
        if kind == "directory":
            _physical_rmtree(destination)
        else:
            _physical_unlink(destination)
        raise
    try:
        if kind == "directory":
            _physical_rmtree(quarantine)
        else:
            _physical_unlink(quarantine)
    except Exception as exc:
        raise _SourceCleanupFailed(quarantine, exc) from exc


def _move(
    source: str,
    destination: str,
    kind: str,
    before_cleanup: Callable[[str], None] | None = None,
) -> None:
    try:
        _rename(filesystem_path(source), filesystem_path(destination))
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        _copy_then_delete(source, destination, kind, before_cleanup)


def _kind(source: str) -> str:
    source = filesystem_path(source)
    if os.path.islink(source):
        return "symlink"
    if windows_entries.is_junction(source):
        return "junction"
    if os.path.isdir(source):
        return "directory"
    return "file"


def _validate_kind(source: str, kind: str, expect: str) -> None:
    if expect == "file" and kind == "directory":
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), source)
    if expect == "empty_directory" and kind == "junction":
        return  # os.rmdir, and Node's, remove the junction
    if expect in {"directory", "empty_directory", "tree"} and kind != "directory":
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), source)
    if expect == "empty_directory":
        try:
            next(os.scandir(filesystem_path(source)))
        except StopIteration:
            return
        raise OSError(errno.ENOTEMPTY, os.strerror(errno.ENOTEMPTY), source)


def _lock_manifest_file(fd: int) -> Callable[[], None] | None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)

        def unlock() -> None:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

        return unlock
    try:
        import fcntl
    except ImportError:
        return None
    fcntl.flock(fd, fcntl.LOCK_EX)
    return lambda: fcntl.flock(fd, fcntl.LOCK_UN)


def _append_manifest(root: Path, entry: dict[str, Any]) -> None:
    line = (json.dumps(entry, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
    with _manifest_lock:
        fd = os.open(filesystem_path(root / "manifest.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
        unlock = None
        start = None
        try:
            unlock = _lock_manifest_file(fd)
            start = os.fstat(fd).st_size
            _write_all(fd, line)
            os.fsync(fd)
        except Exception:
            if start is not None:
                os.ftruncate(fd, start)
                os.fsync(fd)
            raise
        finally:
            try:
                if unlock is not None:
                    unlock()
            finally:
                os.close(fd)


def _unlink_quietly(path: Path) -> None:
    """Drop a sidecar marker whose record now lives in the manifest."""
    try:
        _unlink(filesystem_path(path))
    except OSError:
        pass


def _write_all(fd: int, data: bytes) -> None:
    offset = 0
    while offset < len(data):
        written = os.write(fd, data[offset:])
        if written <= 0:
            raise OSError(errno.EIO, "write made no progress")
        offset += written


def _refusal(target: str) -> str | None:
    """Why this path is never deleted, or None: ``rm`` and ``rmdir`` take no
    root and neither ``.`` nor ``..`` (POSIX). A root is also a Windows drive
    or network share.

    ``target`` is as given: made absolute, ``..`` is an ordinary folder.
    """
    bare = target.rstrip("/\\" if os.name == "nt" else "/")
    if target and not os.path.splitdrive(bare)[1]:
        return "refusing to remove /"
    if os.path.basename(bare) in {".", ".."}:
        return "refusing to remove '.' or '..'"
    return None


def _rename_with_writable_parent(source: Path, target: Path) -> None:
    try:
        _rename(str(source), str(target))
    except PermissionError:
        parent = source.parent
        mode = os.lstat(parent).st_mode
        os.chmod(parent, mode | stat.S_IWUSR)
        try:
            _rename(str(source), str(target))
        finally:
            try:
                os.chmod(parent, mode)
            except OSError:
                pass


def _neutralize_macos_bundles(root_dir: Path) -> list[list[str]]:
    """Rename nested ``*.app`` directories inside a trashed tree on macOS so
    LaunchServices does not register deleted bundles stored under ``~/.openprogram/trash``.

    Returns ``[[original_rel, trashed_rel], ...]`` in deepest-first order so
    :func:`_restore_macos_bundles` replays the exact inverse on restore.
    """
    if sys.platform != "darwin":
        return []
    bundles: list[Path] = []
    stack: list[Path] = [root_dir]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    child = Path(entry.path)
                    if entry.name.lower().endswith(".app"):
                        bundles.append(child)
                    stack.append(child)
        except OSError:
            continue
    if not bundles:
        return []
    bundles.sort(key=lambda item: len(item.parts), reverse=True)
    renamed: list[list[str]] = []
    for bundle in bundles:
        parent = bundle.parent
        candidate = parent / f"{bundle.name}{_TRASHED_BUNDLE_SUFFIX}"
        counter = 1
        while _exists(str(candidate)):
            candidate = parent / f"{bundle.name}{_TRASHED_BUNDLE_SUFFIX}-{counter}"
            counter += 1
        try:
            _rename_with_writable_parent(bundle, candidate)
        except OSError:
            continue
        renamed.append([
            bundle.relative_to(root_dir).as_posix(),
            candidate.relative_to(root_dir).as_posix(),
        ])
    return renamed


def _safe_relative_bundle_path(root_dir: Path, rel: object) -> Path | None:
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        return None
    parts = rel.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return root_dir.joinpath(*parts)


def _restore_macos_bundles(root_dir: Path, entries: list[Any]) -> None:
    """Replay the inverse of :func:`_neutralize_macos_bundles` after moving a directory back."""
    for pair in reversed(entries):
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        original = _safe_relative_bundle_path(root_dir, pair[0])
        trashed = _safe_relative_bundle_path(root_dir, pair[1])
        if original is None or trashed is None:
            continue
        if os.path.islink(trashed) or not _exists(str(trashed)) or _exists(str(original)):
            continue
        try:
            _rename_with_writable_parent(trashed, original)
        except OSError:
            continue


def move_to_trash(
    path: str | os.PathLike[str],
    *,
    expect: str = "any",
    missing_ok: bool = False,
    trash_root: str | os.PathLike[str] | None = None,
    restore_to: str | os.PathLike[str] | None = None,
) -> dict[str, Any] | None:
    """Move one path into the run trash and append its recovery record.

    ``restore_to`` is where it goes back when its own folder is about to go too.
    """
    given = os.fsdecode(path)
    reason = _refusal(given)
    if reason is not None:
        raise OSError(errno.EINVAL, reason, given)
    source = _absolute(given)
    # An empty path names nothing; made absolute it is the current folder.
    if not given or not _exists(source):
        if missing_ok:
            return None
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), source if given else given)

    root = _trash_root(trash_root)
    source_location = os.path.join(
        os.path.realpath(os.path.dirname(source)), os.path.basename(source),
    )
    root_location = os.path.realpath(root)
    for source_candidate, root_candidate in (
        (source, str(root)),
        (source_location, root_location),
    ):
        try:
            common = os.path.commonpath((_comparable(source_candidate), _comparable(root_candidate)))
        except ValueError:  # different Windows volumes
            continue
        if common in {_comparable(source_candidate), _comparable(root_candidate)}:
            raise OSError(errno.EINVAL, "cannot delete a path containing its own trash", source)

    kind = _kind(source)
    _validate_kind(source, kind, expect)
    items = root / "items"
    Path(filesystem_path(items)).mkdir(parents=True, exist_ok=True)
    entry_id = uuid.uuid4().hex
    basename = _safe_segment(os.path.basename(source), "item")
    if sys.platform == "darwin" and kind == "directory" and basename.lower().endswith(".app"):
        destination = items / f"{entry_id}-{basename}{_TRASHED_BUNDLE_SUFFIX}"
    else:
        destination = items / f"{entry_id}-{basename}"
    entry = {
        "id": entry_id,
        "original_path": source if restore_to is None else _absolute(os.fsdecode(restore_to)),
        "trash_path": str(destination),
        "kind": kind,
        "deleted_at": time.time(),
    }
    pending = root / "pending" / f"{entry_id}.json"

    def record_cross_filesystem_copy(cleanup_path: str) -> None:
        # The copy is complete and the source is parked at *cleanup_path*;
        # a crash from here until the manifest append would otherwise lose
        # both the recovery record and the parked source. This marker is a
        # sidecar file rather than a manifest line because the cross-device
        # path is the *normal* path under bubblewrap — each --bind is its
        # own mount, so renaming the workspace into the trash root always
        # raises EXDEV — and a manifest that carries two lines per deletion
        # there but one per deletion on macOS is a record format that
        # depends on the platform.
        Path(filesystem_path(pending.parent)).mkdir(parents=True, exist_ok=True)
        _atomic_write(
            pending,
            json.dumps({**entry, "source_cleanup_path": cleanup_path,
                        "source_cleanup_status": "pending"}),
            0o600,
        )

    try:
        _move(source, str(destination), kind, record_cross_filesystem_copy)
    except _SourceCleanupFailed as failure:
        neutralized = _neutralize_macos_bundles(destination) if kind == "directory" else []
        failed_entry = {
            **entry,
            **({"neutralized_bundles": neutralized} if neutralized else {}),
            "source_cleanup_path": failure.path,
            "source_cleanup_status": "error",
            "source_cleanup_error": f"{type(failure.error).__name__}: {failure.error}",
        }
        _append_manifest(root, failed_entry)
        _unlink_quietly(pending)
        raise failure.error
    neutralized = _neutralize_macos_bundles(destination) if kind == "directory" else []
    if neutralized:
        entry["neutralized_bundles"] = neutralized
    try:
        _append_manifest(root, entry)
        _unlink_quietly(pending)
    except Exception:
        try:
            if neutralized:
                _restore_macos_bundles(destination, neutralized)
            _move(str(destination), source, kind)
        finally:
            raise
    return entry


def _latest_manifest_entries(manifest: Path) -> list[dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    # Sidecars first, so a deletion that later reached the manifest is
    # reported from the manifest and an interrupted one is still listed.
    for sidecar in sorted(manifest.parent.glob("pending/*.json")):
        try:
            candidate = json.loads(sidecar.read_text(encoding="utf-8"), strict=False)
        except (OSError, json.JSONDecodeError, TypeError):
            continue
        if isinstance(candidate, dict) and isinstance(candidate.get("id"), str):
            latest[candidate["id"]] = candidate
    try:
        lines = manifest.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    for line in lines:
        try:
            candidate = json.loads(line, strict=False)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(candidate, dict) or not isinstance(candidate.get("id"), str):
            continue
        latest[candidate["id"]] = candidate
    return list(latest.values())


def run_roots(base: Path) -> list[tuple[str, Path]]:
    """Every run folder under ``base`` as ``(container, folder)``.

    ``container`` is "" for this computer's own runs and the container's
    name for the runs a Docker container wrote into its mounted folder. A
    run that crashed mid-deletion has a pending sidecar and no manifest
    yet, so run folders are collected rather than manifests.
    """
    found: set[tuple[str, Path]] = set()
    for pattern, depth in (("manifest.jsonl", 1), ("pending/*.json", 2)):
        for path in base.glob(f"*/*/{pattern}"):
            run = path.parents[depth - 1]
            if run.parent.name != CONTAINERS_DIR and run.parent.parent == base:
                found.add(("", run))
        for path in base.glob(f"{CONTAINERS_DIR}/*/*/*/{pattern}"):
            run = path.parents[depth - 1]
            found.add((run.parent.parent.name, run))
    return sorted(found, key=lambda item: (item[0], str(item[1])))


def _run_entries(trash_base: Path):
    for container, run in run_roots(trash_base):
        try:
            entries = _latest_manifest_entries(run / "manifest.jsonl")
        except OSError:
            continue
        for entry in entries:
            if container:
                entry = _entry_on_this_computer(entry, run)
            yield container, run, entry


def _entry_on_this_computer(entry: dict[str, Any], run: Path) -> dict[str, Any]:
    """A container's ``entry`` with the kept item's path as this computer has it."""
    inside = f"{container_path(str(run))}/"
    kept = str(entry.get("trash_path", ""))
    return {**entry, "trash_path": str(run / kept[len(inside):])} if kept.startswith(inside) else entry


def read_origin(run: Path) -> dict[str, Any]:
    try:
        origin = json.loads((run / ORIGIN_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return origin if isinstance(origin, dict) else {}


def entry_status(entry: dict[str, Any], exists: Callable[[str], bool]) -> str:
    if entry.get("restore_status") == "complete":
        return "restored"
    return "available" if exists(str(entry.get("trash_path", ""))) else "missing"


def newest_first(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def updated_at(entry: dict[str, Any]) -> float:
        try:
            return float(entry.get("restored_at") or entry.get("deleted_at") or 0)
        except (TypeError, ValueError):
            return 0

    return sorted(records, key=updated_at, reverse=True)


def list_deleted(
    *,
    trash_base: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """The latest record of each deletion kept on this computer.

    That is this computer's runs and the runs of its Docker containers,
    whose trash folders are mounted from here; ``where`` says which.
    """
    base = _local_trash_base() if trash_base is None else Path(trash_base)
    records = []
    for container, root, entry in _run_entries(base):
        records.append({
            **entry,
            "status": entry_status(entry, _exists),
            "session": root.parent.name,
            "turn": root.name,
            "origin": read_origin(root),
            "where": f"container:{container}" if container else "",
            "run_root": str(root),
        })
    return newest_first(records)


def _validate_restore_paths(root: Path, source: str, destination: str) -> None:
    """Validate that restore source lives inside ``root/items`` and destination is not protected."""
    items_root = _comparable(os.path.realpath(_tree_path(os.fspath(root / "items"))))
    real_source = _comparable(os.path.realpath(_tree_path(source)))
    if _kind(source) == "junction":
        # Where it is counts, not where it points: restoring moves the junction.
        parent, name = os.path.split(_tree_path(source))
        real_source = os.path.join(_comparable(os.path.realpath(parent)), name)
    if real_source == items_root or not real_source.startswith(items_root + os.sep):
        raise ValueError(f"trash restore source escapes items root: {source!r}")
    if _kind(source) == "symlink":
        raise ValueError(f"trash restore source must not be a symlink: {source!r}")

    from openprogram.host.sandbox import _glob_to_regex, _regex_path, protected_writes
    from openprogram.state.sandbox.settings import DEFAULT_DENY_READ

    # The item is not lost with the refusal: the user can move it from there.
    kept = f"; the item is kept at {source}" if _exists(source) else ""
    real_dest = _comparable(os.path.realpath(_tree_path(destination)))
    dest_dir = os.path.dirname(real_dest) or real_dest
    reason = protected_writes.denial(real_dest, cwd=dest_dir, roots=[])
    if reason:
        raise ValueError(f"refusing to restore into protected path: {reason}{kept}")
    norm_dest = _regex_path(real_dest)
    for pattern in (*protected_writes.name_globs(), *DEFAULT_DENY_READ):
        rx = _glob_to_regex(pattern)
        if rx and re.match(rx, norm_dest):
            raise ValueError(f"refusing to restore into protected or denied path: {destination!r}{kept}")


def restore_deleted(
    entry_id: str,
    *,
    trash_root: str | os.PathLike[str] | None = None,
) -> Path:
    """Restore one manifest entry without overwriting an existing path."""
    root = _trash_root(trash_root)
    manifest = root / "manifest.jsonl"
    entry = next(
        (candidate for candidate in _latest_manifest_entries(manifest)
         if candidate["id"] == entry_id),
        None,
    )
    if entry is None:
        raise KeyError(entry_id)
    source = str(entry["trash_path"])
    destination = str(entry["original_path"])
    _validate_restore_paths(root, source, destination)
    if _exists(destination):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), destination)
    if not _exists(source):
        raise FileNotFoundError(errno.ENOENT, "trash item is no longer available", source)
    Path(filesystem_path(Path(destination).parent)).mkdir(parents=True, exist_ok=True)
    _move(source, destination, _kind(source))
    neutralized = entry.get("neutralized_bundles")
    if isinstance(neutralized, list) and neutralized:
        _restore_macos_bundles(Path(destination), neutralized)
    _append_manifest(root, {
        **entry,
        "restore_status": "complete",
        "restored_at": time.time(),
    })
    return Path(destination)


def restore_deleted_anywhere(
    entry_id: str,
    *,
    trash_base: str | os.PathLike[str] | None = None,
) -> Path:
    """Find one deletion kept on this computer and restore it.

    A deletion made inside a Docker container goes back inside that
    container (``remote_delete.restore_in_container``): the path it came
    from may exist only there.
    """
    base = _local_trash_base() if trash_base is None else Path(trash_base)
    matches = [(container, root, entry) for container, root, entry in _run_entries(base)
               if entry["id"] == entry_id]
    if not matches:
        raise KeyError(entry_id)
    if len(matches) > 1:
        raise RuntimeError(f"duplicate trash entry id: {entry_id}")
    container, root, entry = matches[0]
    if container:
        from openprogram.host.sandbox.remote_delete import restore_in_container

        return Path(restore_in_container(container, root, entry))
    return restore_deleted(entry_id, trash_root=root)


_local_trash_base = trash_base


def _atomic_write(path: Path, content: str | bytes, mode: int) -> None:
    temporary = filesystem_path(path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}"))
    fd = None
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), mode)
        _write_all(fd, content.encode("utf-8") if isinstance(content, str) else content)
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.chmod(temporary, mode)
        replace_file(temporary, path)
    finally:
        if fd is not None:
            os.close(fd)
        if _exists(temporary):
            os.chmod(temporary, 0o600)  # Windows removes no read-only file.
            _unlink(temporary)


#: ``find`` and ``git`` delete only with ``-delete`` and ``clean``; every
#: other call goes straight to the real command without starting Python.
_SHELL_FILTERS = {
    "find": '*" -delete "*',
    "git": '*" clean "*',
}

# The first command of that name on PATH past the shims' own folder. MSYS
# spells the folders of PATH its own way and leaves the variable as Windows
# does, so there the two are compared as files.
_SHELL_REAL = (
    'real() {\n'
    '  _op_ifs=$IFS; IFS=:; set -f\n'
    '  for _op_d in $PATH; do\n'
    f'    [ "$_op_d" {"-ef" if os.name == "nt" else "="} "$OPENPROGRAM_DELETE_SHIMS" ] && continue\n'
    '    [ "$_op_d/$1" -ef "$0" ] && continue\n'
    '    if [ -f "$_op_d/$1" ] && [ -x "$_op_d/$1" ]; then IFS=$_op_ifs; set +f; printf "%s\\n" "$_op_d/$1"; return 0; fi\n'
    '  done\n'
    '  IFS=$_op_ifs; set +f; return 1\n'
    '}\n'
)


#: The environment variable that names arguments MSYS leaves as they are when
#: it starts a native Windows program; it rewrites the ones that look like
#: POSIX paths otherwise.
_MSYS_KEEP_ARGUMENTS = "MSYS2_ARG_CONV_EXCL"
#: What the user had in it, given back to what ``find`` itself starts.
_MSYS_KEPT_BEFORE = "OPENPROGRAM_ARG_CONV_EXCL"


def _shell_shim(name: str) -> str:
    # MSYS leaves out names holding ``[``, ``'``, ``;`` or ``~`` and patterns
    # such as ``/tmp/p/keep/*``, so a command would get both spellings; and
    # ``/tmp`` made longer takes a full batch from ``find`` past the length
    # Windows allows. ``find`` reads POSIX paths itself, and the others are
    # converted by :func:`_native_operands`. Git keeps the conversion.
    keep = f"{_MSYS_KEPT_BEFORE}=\"${{{_MSYS_KEEP_ARGUMENTS}-}}\" {_MSYS_KEEP_ARGUMENTS}='*' " if os.name == "nt" and name != "git" else ""
    helper = (f'exec env OPENPROGRAM_DELETE_HELPER=1 {keep}"$OPENPROGRAM_DELETE_PYTHON" '
              f'-m openprogram.host.sandbox.recoverable_delete shell {name} "$@"\n')
    pattern = _SHELL_FILTERS.get(name)
    if pattern is None:
        return "#!/bin/sh\n" + helper
    return (
        "#!/bin/sh\n"
        f'case " $* " in {pattern}) {helper.strip()};; esac\n'
        + _SHELL_REAL
        + f'_op_real=$(real {name}) || {{ echo "{name}: command not found" >&2; exit 127; }}\n'
        f'exec "$_op_real" "$@"\n'
    )


#: The first 76 bytes of a shortcut MSYS and Cygwin read as a symbolic link:
#: the shell link class, a description and a relative path, no target list.
_MSYS_LINK_HEADER = (
    (0x4C).to_bytes(4, "little") + bytes.fromhex("0114020000000000c000000000000046")
    + (0x04 | 0x08).to_bytes(4, "little") + bytes(36) + (1).to_bytes(4, "little") + bytes(12)
)


def _msys_link(target: str) -> bytes:
    """The content of ``<name>.lnk`` that MSYS programs read as a symbolic link ``<name>`` to ``target``."""
    text = target.encode("ascii")
    return _MSYS_LINK_HEADER + (len(text).to_bytes(2, "little") + text) * 2


def _write_shell_shims(root: Path) -> Path:
    """Write the shims and return the folder that goes on PATH.

    Windows: native programs that a command starts inherit that PATH.
    PowerShell takes a file named ``git`` without an extension for the
    command and opens it as a document, which shows the "Open with" window
    and runs nothing. The scripts are therefore in ``shims/commands``, and
    the folder on PATH holds links only the MSYS shells follow.
    """
    bin_dir = root / "shims" / "bin"
    scripts = root / "shims" / "commands" if os.name == "nt" else bin_dir
    # The first commands of a run can start together, and each writes these files.
    with _shims_lock:
        for folder in {bin_dir, scripts}:
            folder.mkdir(parents=True, exist_ok=True)
        for name in SHIMMED_COMMANDS:
            path = scripts / name
            content = _shell_shim(name)
            if not path.exists() or path.read_text(encoding="utf-8") != content:
                _atomic_write(path, content, 0o755)
            if os.name == "nt":
                _write_msys_link(bin_dir, name)
    return bin_dir


def _write_msys_link(bin_dir: Path, name: str) -> None:
    link = bin_dir / f"{name}.lnk"
    content = _msys_link(f"../commands/{name}")
    if not _holds(link, content):
        try:
            if link.exists():
                os.chmod(link, 0o666)
            # MSYS reads a shortcut as a link only when the file is read-only.
            _atomic_write(link, content, 0o444)
        except PermissionError:
            # Windows replaces no read-only file: another process has written the link.
            if not _holds(link, content):
                raise
    # A run that another version started has the script itself on PATH.
    plain = bin_dir / name
    if plain.is_file():
        _unlink_quietly(plain)


def _holds(path: Path, content: bytes) -> bool:
    try:
        return path.read_bytes() == content
    except OSError:
        return False


def prepare_child_env(base: dict[str, str] | None = None) -> dict[str, str] | None:
    """Inject shims only while agent work is bound to this context."""
    scope = current_trash_scope()
    if scope is None:
        return base
    root = trash_base().joinpath(*scope.segments)
    env = dict(os.environ if base is None else base)
    root.mkdir(parents=True, exist_ok=True)
    write_origin(root, scope)
    from openprogram.host.sandbox import trash_retention

    trash_retention.prune_if_due(trash_base(), keep=root)
    bin_dir = _write_shell_shims(root)
    shim_dir = Path(__file__).with_name("shims")
    env[TRASH_ENV] = str(root)
    env[SHIMS_ENV] = str(bin_dir)
    env["OPENPROGRAM_DELETE_PYTHON"] = sys.executable
    env["PATH"] = os.pathsep.join((str(bin_dir), env.get("PATH", "")))
    if os.name == "nt" and ".LNK" in env.get("PATHEXT", "").upper():
        # Where the user runs shortcuts by name, native programs would open the links too.
        env["PATHEXT"] = os.pathsep.join(
            ext for ext in env["PATHEXT"].split(os.pathsep) if ext.strip().upper() != ".LNK")
    # Not the folder OpenProgram is installed in: the packages beside it would
    # come before those of the child's own environment. The shim adds it.
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(shim_dir), env.get("PYTHONPATH", "")) if part
    )
    preload = shim_dir / "node_preload.cjs"
    if os.name == "nt":
        # NODE_OPTIONS parses backslashes as escapes. Forward slashes remain
        # valid Win32 paths and survive Node's option parser unchanged.
        preload_value = preload.as_posix()
    else:
        preload_value = str(preload)
    node_option = f'--require="{preload_value}"'
    env["NODE_OPTIONS"] = " ".join(part for part in (node_option, env.get("NODE_OPTIONS", "")) if part)
    return env


def sandbox_writable_root() -> str | None:
    root = current_trash_root()
    return str(root) if root is not None else None


def _dir_fd_path(path: str | bytes | os.PathLike[str], dir_fd: int | None) -> str | bytes | os.PathLike[str]:
    if dir_fd is not None:
        raise NotImplementedError("recoverable deletion does not support dir_fd")
    return path


def install_python_shims() -> None:
    """Patch common Python deletion APIs inside an agent child interpreter."""
    import pathlib

    if getattr(os.unlink, "_openprogram_recoverable", False):
        return

    def unlink(path, *, dir_fd=None):
        return move_to_trash(_dir_fd_path(path, dir_fd), expect="file") and None

    unlink._openprogram_recoverable = True  # type: ignore[attr-defined]

    def rmdir(path, *, dir_fd=None):
        return move_to_trash(_dir_fd_path(path, dir_fd), expect="empty_directory") and None

    def path_unlink(self, missing_ok=False):
        move_to_trash(self, expect="file", missing_ok=missing_ok)

    def path_rmdir(self):
        move_to_trash(self, expect="empty_directory")

    def rmtree(path, ignore_errors=False, onerror=None, *, onexc=None, dir_fd=None,
               _onexc_kwargs=False):
        # tempfile passes _onexc_kwargs, to be given arguments its handler can do without.
        try:
            move_to_trash(_dir_fd_path(path, dir_fd), expect="tree")
        except Exception as exc:
            if ignore_errors:
                return
            handler = onexc or onerror
            if handler is None:
                raise
            handler(rmtree, path, exc if onexc else sys.exc_info())

    rmtree.avoids_symlink_attacks = getattr(shutil.rmtree, "avoids_symlink_attacks", False)
    os.unlink = unlink
    os.remove = unlink
    os.rmdir = rmdir
    shutil.rmtree = rmtree
    pathlib.Path.unlink = path_unlink
    pathlib.Path.rmdir = path_rmdir


@functools.lru_cache(maxsize=1)
def _msys_mounts() -> dict[str, str]:
    """Where MSYS mounts each POSIX root, from its own ``mount``; {} when
    that can't be read."""
    program = _real_command("mount")
    if program is None:
        return {}
    done = subprocess.run([program], stdin=subprocess.DEVNULL, capture_output=True,
                          env={**os.environ, "LC_ALL": "C.UTF-8"})
    lines = done.stdout.decode("utf-8", "replace").split("\n") if done.returncode == 0 else []
    found = (re.match(r"([A-Za-z]:.*|//.*) on (/.*) type \S+ \(", line) for line in lines)
    return {match[2]: match[1].rstrip("/") for match in found if match}


def _native_path(path: str, mounts: dict[str, str]) -> str | None:
    """A POSIX path of MSYS as a Windows one, None when its root is unknown.

    Only text is compared: a link stays the link, and a name keeps every
    character it has.
    """
    trailing = "/" if path.endswith("/") else ""
    # ``..`` is taken out first: above ``/tmp`` is ``/``, not the folder
    # that holds the one ``/tmp`` is mounted on.
    clean = "/" + posixpath.normpath(path).lstrip("/")
    root = max((root for root in mounts if clean == root or clean.startswith(root.rstrip("/") + "/")),
               key=len, default=None)
    if root in (None, "/") and re.match(r"/[A-Za-z](/|$)", clean):
        # A drive that is not ready is in no mount, and Cygwin has its
        # drives below another folder, where ``/c`` is a folder like others.
        if not mounts or any(len(name) == 2 for name in mounts):
            return f"{clean[1].upper()}:{clean[2:] or '/'}{trailing if len(clean) > 2 else ''}"
    if root is None:
        return None
    rest = clean[len(root):].lstrip("/")
    return f"{mounts[root]}/{rest}{trailing if rest else ''}"


def _native_operands(command: str, targets: list[str]) -> tuple[list[str], bool]:
    """The operands of a shim as the Windows paths of what MSYS calls that,
    and whether one had to be left out.

    One that can't be converted is reported and left out: Windows would take
    ``/tmp/x`` for ``x`` in a folder ``tmp`` of the current drive. So is one
    of :func:`_refusal`, since the conversion takes ``..`` out before
    :func:`move_to_trash` could see it. Unchanged off Windows.
    """
    if os.name != "nt":
        return targets, False
    posix = [target.startswith("/") and (target.startswith("///") or not target.startswith("//"))
             for target in targets]
    mounts = _msys_mounts() if any(posix) else {}
    out = []
    refused = False
    for target, convert in zip(targets, posix):
        reason = _refusal(target)
        native = None if reason else _native_path(target, mounts) if convert else target
        if native is None:
            refused = True
            print(f"{command}: {target}: {reason or 'no Windows path found for it'}", file=sys.stderr)  # noqa: T201 - command output
        else:
            out.append(windows_entries.on_disk(native))
    return out, refused


def _operand_is_directory(target: str) -> bool:
    """Whether ``rm`` was given a folder, also one past Windows' 260 characters."""
    if not os.path.lexists(target):
        native = filesystem_path(target)
        # Only the name as written counts. Made absolute, an empty operand (an
        # unset variable in ``rm -rf "$DIR"``) is the current folder, and so
        # is a blank one unless the extended-length prefix keeps the blank.
        if (not native.startswith("\\\\?\\")
                or os.path.basename(native) != os.path.basename(os.path.normpath(target))):
            return False
        target = native
    return os.path.isdir(target) and not os.path.islink(target) and not windows_entries.is_junction(target)


def _file_key(path: str) -> str:
    return os.path.normcase(_comparable(_absolute(path)))


def _deleted_in_this_run() -> set[str]:
    try:
        entries = _latest_manifest_entries(_trash_root() / "manifest.jsonl")
    except OSError:
        return set()
    return {_file_key(str(entry["original_path"])) for entry in entries if entry.get("original_path")}


def _is_or_was_in(path: str, moved: set[str]) -> bool:
    current = _file_key(path)
    while current not in moved:
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent
    return True


def _delete_found(found: list[str]) -> bool:
    """What ``find -delete`` does with the paths it matched; whether all are gone.

    ``find`` leaves the folder it runs in, and starting points that overlap
    (``find a a/b``) name one file twice.
    """
    named = [path for path in found if path != "."]
    refused = [path for path in named if _refusal(path)]
    for path in refused:
        print(f"find: cannot delete {path!r}: {_refusal(path)}", file=sys.stderr)  # noqa: T201 - command output
    paths, unknown = _native_operands("find", [path for path in named if path not in refused])
    done = not refused and not unknown
    moved: set[str] = set()
    before: set[str] | None = None
    for path in paths:
        try:
            move_to_trash(path, expect="empty_directory" if _operand_is_directory(path) else "file")
            moved.add(_file_key(path))
        except OSError as exc:
            if isinstance(exc, FileNotFoundError):
                if before is None:
                    before = _deleted_in_this_run()
                if _is_or_was_in(path, moved) or _is_or_was_in(path, before):
                    continue
            done = False
            print(f"find: cannot delete {windows_entries.shown(path)!r}: {exc.strerror or exc}", file=sys.stderr)  # noqa: T201 - command output
    return done


#: The option of the ``rm`` shim that ``find -delete`` is rewritten to.
_FOUND_OPTION = "--openprogram-found"


def _shell_rm(args: list[str]) -> int:
    if args[:2] == [_FOUND_OPTION, "--"]:
        return int(not _delete_found(args[2:]))
    force = recursive = allow_dir = False
    targets: list[str] = []
    options = True
    for arg in args:
        if options and arg == "--":
            options = False
        elif options and arg.startswith("--"):
            if arg == "--force": force = True
            elif arg == "--recursive": recursive = True
            elif arg == "--dir": allow_dir = True
            elif arg in {"--verbose", "--preserve-root", "--no-preserve-root"}: pass
            else:
                print(f"rm: unsupported option {arg}", file=sys.stderr)  # noqa: T201 - command output
                return 1
        elif options and arg.startswith("-") and arg != "-":
            for flag in arg[1:]:
                if flag == "f": force = True
                elif flag in "rR": recursive = True
                elif flag == "d": allow_dir = True
                elif flag == "v": pass
                else:
                    print(f"rm: unsupported option -{flag}", file=sys.stderr)  # noqa: T201 - command output
                    return 1
        else:
            targets.append(arg)
    if not targets:
        if force:
            return 0
        print("rm: missing operand", file=sys.stderr)  # noqa: T201 - command output
        return 1
    targets, failed = _native_operands("rm", targets)
    for target in targets:
        try:
            is_dir = _operand_is_directory(target)
            expect = "tree" if is_dir and recursive else "empty_directory" if is_dir and allow_dir else "file"
            move_to_trash(target, expect=expect, missing_ok=force)
        except OSError as exc:
            failed = True
            print(f"rm: {windows_entries.shown(target)}: {exc.strerror or exc}", file=sys.stderr)  # noqa: T201 - command output
    return int(failed)


def _shell_rmdir(args: list[str]) -> int:
    parents = False
    options = True
    targets: list[str] = []
    for arg in args:
        if options and arg == "--":
            options = False
        elif options and arg in {"-p", "--parents"}:
            parents = True
        elif options and arg.startswith("-"):
            print(f"rmdir: unsupported option {arg}", file=sys.stderr)  # noqa: T201 - command output
            return 1
        else:
            targets.append(arg)
    if not targets:
        print("rmdir: missing operand", file=sys.stderr)  # noqa: T201 - command output
        return 1
    targets, failed = _native_operands("rmdir", targets)
    for target in targets:
        # ``-p`` removes the components named in the operand, as rmdir
        # does (``a/b/c``, then ``a/b``, then ``a``), never the folders
        # above the one the command runs in.
        current = target.rstrip("/") or target
        while True:
            try:
                if windows_entries.is_junction(filesystem_path(current)):
                    raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), current)
                move_to_trash(current, expect="empty_directory")
            except OSError as exc:
                failed = True
                print(f"rmdir: {windows_entries.shown(current)}: {exc.strerror or exc}", file=sys.stderr)  # noqa: T201 - command output
                break
            if not parents:
                break
            parent = os.path.dirname(current).rstrip("/")
            if not parent or parent == current:
                break
            current = parent
    return int(failed)


def _shell_unlink(args: list[str]) -> int:
    if len(args) != 1:
        print("unlink: expected exactly one operand", file=sys.stderr)  # noqa: T201 - command output
        return 1
    targets, failed = _native_operands("unlink", args)
    if failed:
        return 1
    try:
        move_to_trash(targets[0], expect="file")
        return 0
    except OSError as exc:
        print(f"unlink: {args[0]}: {exc.strerror or exc}", file=sys.stderr)  # noqa: T201 - command output
        return 1


def _real_command(name: str) -> str | None:
    """The first ``name`` on PATH that is not one of the shims."""
    shims = os.environ.get(SHIMS_ENV, "")
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if not folder or (shims and os.path.normcase(folder) == os.path.normcase(shims)):
            continue
        found = shutil.which(name, path=folder)
        if found and not (shims and os.path.dirname(os.path.abspath(found)) == os.path.abspath(shims)):
            return found
    return None


def _msys_invocation(real: str, args: list[str], env: dict[str, str],
                     streams: str = "") -> tuple[list[str], dict[str, str]]:
    """How to start the MSYS program ``real`` with exactly ``args``, and with
    the redirections ``streams``.

    Started by a native program, MSYS expands wildcards in its command line
    against the current folder, so ``-name *.py`` became the one file that
    matched there. The shell beside it starts it instead and reads the
    arguments from the environment, which MSYS passes on as they are.
    """
    from openprogram.host._platform.terminal import git_bash_invocation

    folder = os.path.dirname(real)
    shell = next((path for path in (os.path.join(folder, name) for name in ("bash.exe", "sh.exe"))
                  if os.path.isfile(path)), None)
    if shell is None:
        return [real, *args], env
    source = f"{shlex.join([real.replace(chr(92), '/'), *args])} {streams}".rstrip()
    # The command's own bash already read BASH_ENV. Read again here it could
    # change the folder a relative start is taken from.
    env = dict(env)
    startup = env.pop("BASH_ENV", None)
    if startup is not None:
        source = f"export BASH_ENV={shlex.quote(startup)}; {source}"
    return git_bash_invocation(shell, source, env)


def _real_environment() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if key not in {"OPENPROGRAM_DELETE_HELPER", _MSYS_KEPT_BEFORE}}
    if _MSYS_KEPT_BEFORE in os.environ:
        env.pop(_MSYS_KEEP_ARGUMENTS, None)
        if os.environ[_MSYS_KEPT_BEFORE]:
            env[_MSYS_KEEP_ARGUMENTS] = os.environ[_MSYS_KEPT_BEFORE]
    return env


def _run_real(name: str, args: list[str]) -> int:
    real = _real_command(name)
    if real is None:
        print(f"{name}: command not found", file=sys.stderr)  # noqa: T201 - command output
        return 127
    env = _real_environment()
    command = [real, *args]
    if os.name == "nt" and name == "find":
        command, env = _msys_invocation(real, args, env)
    return subprocess.run(command, env=env).returncode


#: ``find``'s tests and actions that take the next argument, GNU's and BSD's.
_FIND_WITH_ARGUMENT = frozenset("""
    -amin -anewer -atime -Bmin -Bnewer -Btime -cmin -cnewer -context -ctime -files0-from -flags -fls -fprint
    -fprint0 -fstype -gid -group -ilname -iname -inum -ipath -iregex -iwholename -links -lname -maxdepth
    -mindepth -mmin -mnewer -mtime -name -newer -path -perm -printf -regex -regextype -samefile -size -type
    -uid -used -user -wholename -xattrname -xtype
""".split())
_FIND_COMMANDS = {"-exec", "-execdir", "-ok", "-okdir"}


def _find_expression(args: list[str]) -> tuple[int, list[list[str]]]:
    """Where the expression of a ``find`` call starts, and its parts, each
    test or action with its own arguments: ``-name -delete`` is one part."""
    index = 0
    while index < len(args):
        if args[index] in {"-H", "-L", "-P"} or (args[index].startswith("-O") and len(args[index]) > 2):
            index += 1
        elif args[index] == "-D":
            index += 2
        else:
            break
    index += args[index:index + 1] == ["--"]
    while index < len(args) and not (args[index].startswith("-") or args[index] in {"(", "!", ")", ","}):
        index += 1
    start, parts = min(index, len(args)), []
    while index < len(args):
        name, end = args[index], index + 1
        if name in _FIND_COMMANDS:
            while end < len(args) and args[end] != ";" and args[end - 1:end + 1] != ["{}", "+"]:
                end += 1
            end += 1
        elif name == "-fprintf":
            end += 2
        elif name in _FIND_WITH_ARGUMENT or re.fullmatch(r"-newer[aBcm][aBcmt]", name):
            end += 1
        parts.append(args[index:end])
        index = end
    return start, parts


def find_delete_arguments(args: list[str], delete: list[str]) -> list[str] | None:
    """``find`` arguments with each ``-delete`` replaced by ``delete``.

    ``-delete`` implies ``-depth`` (children before their folder), so that
    is added after the starting points. None when nothing is deleted.
    """
    start, parts = _find_expression(args)
    if ["-delete"] not in parts:
        return None
    out = [*args[:start], "-depth"]
    for part in parts:
        out += delete if part == ["-delete"] else part
    return out


def _find_asks_about_folders_left(parts: list[list[str]]) -> bool:
    """Whether what ``find`` matches depends on what it deleted before.

    ``-empty`` is true of a folder once its last entry is gone. Of a file it
    is not: with ``-type f`` and nothing that joins alternatives, only files
    are deleted.
    """
    if ["-empty"] not in parts:
        return False
    alternatives = {"-o", "-or", ",", "!", "-not", "("}
    return ["-type", "f"] not in parts or any(part[0] in alternatives for part in parts)


#: Set for the ``find`` of :func:`_find_one_by_one`: the file its questions go to.
_FIND_ASKS = "OPENPROGRAM_FIND_ASKS"
#: Hands one path over and waits for the answer, which comes on descriptor 3.
_FIND_ASK = f'printf "%s\\0" "$1" >>"${_FIND_ASKS}" && IFS= read -r answer <&3 && [ "$answer" = y ]'


def _find_one_by_one(args: list[str]) -> int:
    """Run ``find`` with every ``-delete`` done before it goes on, as its own is.

    A batch, or a Python started per path, would be too late or too slow: a
    shell per path asks this process, which deletes and answers.
    """
    real = _real_command("find")
    if real is None:
        print("find: command not found", file=sys.stderr)  # noqa: T201 - command output
        return 127
    rewritten = find_delete_arguments(args, ["-exec", "sh", "-c", _FIND_ASK, "find", "{}", ";"])
    root = _trash_root()
    Path(filesystem_path(root)).mkdir(parents=True, exist_ok=True)
    descriptor, asks = tempfile.mkstemp(prefix="find-", dir=filesystem_path(root))
    os.close(descriptor)
    env = {**_real_environment(), _FIND_ASKS: asks.replace("\\", "/") if os.name == "nt" else asks}
    # The answers come in on stdin; what find starts reads an empty one.
    streams = "3<&0 0</dev/null"
    if os.name == "nt":
        command, env = _msys_invocation(real, rewritten, env, streams)
    else:
        command = ["sh", "-c", f'exec "$@" {streams}', "find", real, *rewritten]
    done = True
    try:
        with open(asks, "rb", buffering=0) as questions:
            process = subprocess.Popen(command, env=env, stdin=subprocess.PIPE)
            pending, idle = b"", 0
            while True:
                ended = process.poll() is not None
                data = questions.read()
                if not data:
                    if ended:
                        break
                    idle += 1
                    time.sleep(0.001 if idle < 200 else 0.01)
                    continue
                idle = 0
                *paths, pending = (pending + data).split(b"\0")
                for path in paths:
                    deleted = _delete_found([path.decode("utf-8", "surrogateescape") if os.name == "nt"
                                             else os.fsdecode(path)])
                    done = done and deleted
                    try:
                        process.stdin.write(b"y\n" if deleted else b"n\n")
                        process.stdin.flush()
                    except OSError:
                        pass  # find was stopped
        try:
            process.stdin.close()
        except OSError:
            pass
    finally:
        _unlink_quietly(Path(asks))
    return process.returncode or int(not done)


def _shell_find(args: list[str]) -> int:
    _start, parts = _find_expression(args)
    names = {part[0] for part in parts}
    # GNU find refuses this pair: -delete works depth first, where -prune
    # keeps nothing out. Rewritten, it would delete what the user left out.
    if sys.platform != "darwin" and {"-prune", "-delete"} <= names and not {"-depth", "-d"} & names:
        print("find: The -delete action automatically turns on -depth, but -prune does nothing when -depth is in "  # noqa: T201 - command output
              "effect.  If you want to carry on anyway, just explicitly use the -depth option.", file=sys.stderr)
        return 1
    if "-delete" in names and _find_asks_about_folders_left(parts):
        return _find_one_by_one(args)
    rm = os.path.join(os.environ.get(SHIMS_ENV, ""), "rm")
    rewritten = find_delete_arguments(args, ["-exec", rm, _FOUND_OPTION, "--", "{}", "+"])
    return _run_real("find", rewritten if rewritten is not None else args)


#: ``git`` options that come before the subcommand and take the next argument.
_GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
                      "--exec-path", "--super-prefix"}


def git_clean_plan(args: list[str]) -> tuple[list[str], list[str], list[str], bool] | None:
    """Split ``git … clean …`` into (``-C`` folders, other global options,
    clean options without ``-q``, quiet), or None when the call deletes
    nothing itself: another subcommand, a dry run or interactive clean."""
    folders: list[str] = []
    globals_: list[str] = []
    index = 0
    while index < len(args) and args[index].startswith("-"):
        arg = args[index]
        if arg == "-C" and index + 1 < len(args):
            folders.append(args[index + 1])
            index += 2
        elif arg in _GIT_VALUE_OPTIONS and index + 1 < len(args):
            globals_ += [arg, args[index + 1]]
            index += 2
        else:
            globals_.append(arg)
            index += 1
    if index >= len(args) or args[index] != "clean":
        return None
    options: list[str] = []
    quiet = False
    rest = args[index + 1:]
    position = 0
    while position < len(rest):
        arg = rest[position]
        position += 1
        if arg == "--":
            options += [arg, *rest[position:]]
            break
        if arg in {"-n", "--dry-run", "-i", "--interactive"}:
            return None
        if arg == "--quiet":
            quiet = True
            continue
        if arg in {"-e", "--exclude"}:
            options += [arg, *rest[position:position + 1]]
            position += 1
            continue
        if arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
            flags, kept, pattern = arg[1:], "", None
            for offset, flag in enumerate(flags):
                if flag == "e":
                    pattern = flags[offset + 1:]
                    break
                if flag in {"n", "i"}:
                    return None
                if flag == "q":
                    quiet = True
                else:
                    kept += flag
            if kept:
                options.append(f"-{kept}")
            if pattern:
                options.append(f"-e{pattern}")
            elif pattern == "":
                options += ["-e", *rest[position:position + 1]]
                position += 1
            continue
        options.append(arg)
    return folders, globals_, options, quiet


def _c_unquote(text: str) -> str:
    """A path as git prints one it had to quote (``"a\\"b\\303\\251"``)."""
    body = text[1:-1]
    raw = bytearray()
    simple = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}
    position = 0
    while position < len(body):
        char = body[position]
        if char != "\\":
            raw += char.encode("utf-8", "surrogateescape")
            position += 1
            continue
        nxt = body[position + 1:position + 2]
        if nxt in simple:
            raw.append(simple[nxt])
            position += 2
        else:
            raw.append(int(body[position + 1:position + 4], 8))
            position += 4
    return os.fsdecode(bytes(raw))


def _shell_git(args: list[str]) -> int:
    plan = git_clean_plan(args)
    if plan is None:
        return _run_real("git", args)
    folders, globals_, options, quiet = plan
    real = _real_command("git")
    if real is None:
        print("git: command not found", file=sys.stderr)  # noqa: T201 - command output
        return 127
    cwd = os.getcwd()
    for folder in folders:
        cwd = os.path.join(cwd, folder)
    env = {key: value for key, value in os.environ.items() if key != "OPENPROGRAM_DELETE_HELPER"}
    env["LC_ALL"] = "C"
    listed = subprocess.run(
        [real, *globals_, "-c", "core.quotePath=false", "clean", "--dry-run", *options],
        cwd=cwd, env=env, capture_output=True, text=True, errors="surrogateescape",
    )
    if listed.returncode != 0:
        sys.stderr.write(listed.stderr)
        sys.stdout.write(listed.stdout)
        return listed.returncode
    failed = False
    for line in listed.stdout.splitlines():
        if not line.startswith("Would remove "):
            if line.startswith("Would skip repository "):
                print(line.replace("Would skip", "Skipping", 1))  # noqa: T201 - command output
            continue
        shown = line[len("Would remove "):]
        path = _c_unquote(shown) if shown.startswith('"') and shown.endswith('"') else shown
        try:
            move_to_trash(windows_entries.named_literally(os.path.join(cwd, path.rstrip("/"))),
                          expect="any", missing_ok=True)
        except OSError as exc:
            failed = True
            print(f"warning: failed to remove {shown}: {exc.strerror or exc}", file=sys.stderr)  # noqa: T201 - command output
            continue
        if not quiet:
            print(f"Removing {shown}")  # noqa: T201 - command output
    return int(failed)


def _main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "shell":
        command, args = argv[1], argv[2:]
        if command == "rm": return _shell_rm(args)
        if command == "rmdir": return _shell_rmdir(args)
        if command == "unlink": return _shell_unlink(args)
        if command == "find": return _shell_find(args)
        if command == "git": return _shell_git(args)
    if len(argv) >= 3 and argv[0] == "delete":
        expect = argv[2]
        missing_ok = len(argv) > 3 and argv[3] == "missing-ok"
        try:
            move_to_trash(argv[1], expect=expect, missing_ok=missing_ok)
            return 0
        except OSError as exc:
            print(exc, file=sys.stderr)  # noqa: T201 - command output
            return 1
    print("usage: recoverable_delete shell <rm|rmdir|unlink|find|git> ...", file=sys.stderr)  # noqa: T201 - command output
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
