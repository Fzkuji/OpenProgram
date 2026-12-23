"""Worker-local scheduling of the files a call names, shared across event loops."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import unicodedata
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openprogram.host.cancellation import Cancelled
from openprogram.runtime.permissions import tool_profiles
from openprogram.runtime.permissions.file_safety import written_targets
from openprogram.state.worktree.path_resolve import default_root, resolve_path

_SEARCH = frozenset({"glob", "grep", "list"})
_FILE_TOOLS = _SEARCH | {"read", "read_file", "write", "write_file", "edit", "edit_file"}


def local_path(value: str) -> Path:
    """Resolve as the file tools do, including the active turn's worktree."""
    return Path(os.path.realpath(resolve_path(value)[0]))


def remote_path(value: str) -> bool:
    return value.strip().startswith("mesh://")


@dataclass(frozen=True)
class _File:
    path: tuple[str, ...]
    identity: tuple[int, int] | None
    write: bool

    def overlaps(self, other: _File) -> bool:
        if not self.write and not other.write:
            return False
        if self.identity is not None and self.identity == other.identity:
            return True
        length = min(len(self.path), len(other.path))
        return self.path[:length] == other.path[:length]


def _file(value: str, write: bool) -> _File:
    path = local_path(value)
    try:
        stat = path.stat()
        identity = (stat.st_dev, stat.st_ino) if stat.st_ino else None
    except OSError:
        identity = None
    key = os.path.normcase(str(path))
    if sys.platform == "darwin":
        key = unicodedata.normalize("NFD", key).casefold()
    return _File(Path(key).parts, identity, write)


def _files(tool: Any, args: dict[str, Any]) -> tuple[_File, ...]:
    name = tool.name
    writes = set(written_targets(name, args))
    reads: set[str] = set()
    for key, mode in (getattr(tool, "_path_params", None) or {}).items():
        if mode not in {"read", "write"}:
            continue
        value = args.get(key)
        paths = value if isinstance(value, (tuple, list)) else (value,)
        (reads if mode == "read" else writes).update(p for p in paths if isinstance(p, str) and p)
    extra = None
    if name in _SEARCH:
        extra = args.get("path") or default_root()
    elif name in {"read", "read_file"}:
        extra = args.get("file_path") or args.get("path")
    elif name in {"write", "write_file"}:
        extra = args.get("source_path")
    if isinstance(extra, str) and extra:
        reads.add(extra)
    return tuple(
        _file(value, value in writes)
        for value in reads | writes
        if isinstance(value, str) and value and not remote_path(value)
    )


@dataclass(eq=False)
class _Request:
    owner: object
    ready: asyncio.Future[None]
    reader: bool
    files: tuple[_File, ...] | None = None
    granted: bool = False
    holders: int = 1

    def conflicts(self, earlier: _Request) -> bool:
        # Resolve paths off-loop in parallel. Maintain submission order even if
        # a later call finishes resolving an alias before the earlier one.
        if self.files is None or earlier.files is None:
            return not (self.reader and earlier.reader)
        return any(a.overlaps(b) for a in self.files for b in earlier.files)

    def wake(self) -> None:
        if not self.ready.done():
            self.ready.set_result(None)


_lock = threading.Lock()
_queue: list[_Request] = []
_current: ContextVar[_Request | None] = ContextVar("tool_files", default=None)
_write_epoch = 0


def write_epoch() -> int:
    """A speculative result is invalid once a local writer has been admitted."""
    with _lock:
        return _write_epoch


def _grant() -> None:
    """Under _lock, grant complete sets atomically, in order for conflicting sets."""
    global _write_epoch
    for index, request in enumerate(_queue):
        if request.granted or request.files is None:
            continue
        if any(request.conflicts(other) for other in _queue[:index]):
            continue
        request.granted = True
        if any(file.write for file in request.files):
            _write_epoch += 1
        request.ready.get_loop().call_soon_threadsafe(request.wake)


def _release(request: _Request) -> None:
    with _lock:
        request.holders -= 1
        if not request.holders:
            _queue.remove(request)
            _grant()


@contextmanager
def hold_in_worker() -> Iterator[None]:
    """A cancelled caller can stop waiting before its blocking operation finishes."""
    request = _current.get()
    if request is None:
        yield
        return
    with _lock:
        if not request.holders:
            raise Cancelled("tool cancelled before the worker started")
        request.holders += 1
    try:
        yield
    finally:
        _release(request)


def check_stop(signal: asyncio.Event | None) -> None:
    if signal is not None and signal.is_set():
        raise Cancelled("tool stopped before dispatch")


@asynccontextmanager
async def reserve(
    owner: object, tool: Any, args: Any, signal: asyncio.Event | None,
) -> AsyncIterator[None]:
    """Reserve every declared local path, including multi-target patches."""
    from openprogram.host.machines.remote import remote_fs
    from openprogram.runtime.execution.run_control import wakeups

    check_stop(signal)
    active = _current.get()
    if active is not None and active.owner is owner:
        yield
        return
    profile = tool_profiles.profile(tool.name)
    declared = (getattr(tool, "_path_params", None) or {}).values()
    if (
        not isinstance(args, dict)
        or not (tool.name in _FILE_TOOLS or "read" in declared or "write" in declared
                or (profile and profile.written_paths))
        or remote_fs() is not None
    ):
        yield
        return

    loop = asyncio.get_running_loop()
    reader = (
        (tool.name in _SEARCH or tool.name in {"read", "read_file"})
        and "write" not in declared and not (profile and profile.written_paths)
    )
    request = _Request(owner, loop.create_future(), reader)
    task = asyncio.current_task()

    def cancel_wait() -> None:
        if not request.ready.done() and task is not None:
            task.cancel()

    handle = wakeups.register(signal, cancel_wait, loop=loop) if signal is not None else None
    with _lock:
        _queue.append(request)
    try:
        check_stop(signal)
        files = await asyncio.to_thread(_files, tool, args)
        with _lock:
            request.files = files
            # A nested acquisition cannot wait while holding a different set.
            # That would allow two callers to wait forever on each other.
            if active and active.holders and active.files and files:
                if any(request.conflicts(other) for other in _queue[:_queue.index(request)]):
                    raise RuntimeError("nested tool cannot wait for files while its caller holds files")
            _grant()
        await request.ready
        if handle is not None:
            wakeups.unregister(handle)
            handle = None
        check_stop(signal)
        if files:
            token = _current.set(request)
            try:
                yield
            finally:
                _current.reset(token)
        else:
            yield
    finally:
        if handle is not None:
            wakeups.unregister(handle)
            request.ready.cancel()
        _release(request)
