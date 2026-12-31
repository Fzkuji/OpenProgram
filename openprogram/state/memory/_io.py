"""Shared low-level I/O primitives for ``openprogram.state.memory``.

Centralizes owner-only advisory file locking, atomic whole-file writes, and
deadline-bounded ``git`` invocations so every memory subsystem enforces
consistent ``0o600`` permissions and never hangs indefinitely on a stalled
subprocess.
"""
from __future__ import annotations

import errno
import os
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from openprogram.host._platform import locking
from openprogram.host._platform.filesystem import (
    filesystem_path,
    replace_file,
    restrict_to_user,
    sync_directory,
)
from openprogram.host._platform.process_ownership import run_with_deadline

_HELD_LOCKS = threading.local()
DEFAULT_GIT_TIMEOUT_S = 15.0


def _ensure_mode(path: Path, mode: int) -> None:
    if os.name == "nt":
        return
    try:
        if not path.is_symlink() and (path.stat().st_mode & 0o777) != mode:
            path.chmod(mode)
    except OSError:
        pass


@contextmanager
def file_lock(
    path: Path | str,
    *,
    timeout_s: float = 10.0,
    mode: int = 0o600,
    reentrant: bool = False,
    unlink_on_exit: bool = False,
) -> Iterator[None]:
    """Exclusive cross-process advisory lock with owner-only permissions.

    Raises :class:`TimeoutError` when ``timeout_s`` elapses while another
    holder owns the lock (or immediately on re-entry when ``reentrant=False``).
    """
    lock_path = Path(path).resolve()
    key = os.path.normcase(os.fspath(lock_path))
    held: dict[str, int] | None = getattr(_HELD_LOCKS, "held", None)
    if held is None:
        held = _HELD_LOCKS.held = {}
    if key in held:
        if not reentrant:
            raise TimeoutError(f"lock already held by current thread: {lock_path.name}")
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # Owner-only by default: a lock file another local account can open is one
    # it can flock and stall every write to this workspace.
    handle = os.open(lock_path, os.O_RDWR | os.O_CREAT, mode)
    try:
        _ensure_mode(lock_path, mode)
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            try:
                locking.flock(handle, locking.LOCK_EX | locking.LOCK_NB)
                break
            except (BlockingIOError, OSError) as exc:
                if not isinstance(exc, BlockingIOError) and exc.errno not in (
                    errno.EACCES,
                    errno.EAGAIN,
                    errno.EDEADLK,
                ):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"timed out acquiring lock {lock_path.name}"
                    ) from exc
                time.sleep(0.05)

        held[key] = 1
        try:
            yield
        finally:
            del held[key]
            if unlink_on_exit:
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass
            try:
                locking.flock(handle, locking.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(handle)


def atomic_write(
    path: Path | str,
    content: str,
    *,
    mode: int = 0o600,
    fsync_dir: bool = False,
) -> Path:
    """Atomically replace ``path`` with UTF-8 ``content`` at ``mode`` (default ``0o600``)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    native_dir = filesystem_path(target.parent)
    native_target = filesystem_path(target)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f"{target.stem}-{os.getpid()}-",
        suffix=".tmp",
        dir=native_dir,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            os.chmod(temporary, mode)
        elif mode == 0o600:
            restrict_to_user(temporary)
        replace_file(temporary, native_target)
        if fsync_dir:
            sync_directory(target.parent)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return target


def run_git(
    root: Path | str,
    *args: str,
    timeout_s: float = DEFAULT_GIT_TIMEOUT_S,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run ``git *args`` inside ``root`` with a hard wall-clock deadline."""
    return run_with_deadline(
        ["git", *args],
        cwd=Path(root),
        timeout=timeout_s,
        check=check,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


__all__ = [
    "DEFAULT_GIT_TIMEOUT_S",
    "atomic_write",
    "file_lock",
    "run_git",
]
