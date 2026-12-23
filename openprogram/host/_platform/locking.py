"""Advisory file locking with the POSIX ``fcntl.flock`` surface on every platform.

The module exposes ``flock`` and ``LOCK_EX`` / ``LOCK_UN`` / ``LOCK_NB``. On
POSIX they are :mod:`fcntl` itself. Windows has no ``fcntl``, so single-byte
advisory locking is emulated with :func:`msvcrt.locking`, and the
``PermissionError`` it raises on contention becomes :class:`BlockingIOError`,
so call sites keep the POSIX exception pattern::

    from openprogram.host._platform import locking as fcntl

    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

Windows semantics:

* The lock is on one byte far past the end of any data (``_LOCK_OFFSET``).
  msvcrt refuses reads and writes that overlap a byte another handle has
  locked; a lock on a data byte would make the file unreadable to every other
  process, which POSIX ``flock`` never does. A lock file therefore stays
  readable while it is held (``worker.lock`` names its holder that way). The
  fd's position is put back after each call.
* A blocking acquire (``LOCK_EX`` without ``LOCK_NB``) retries every 100 ms
  because ``msvcrt.LK_LOCK`` gives up after about 10 seconds.
* The lock is per process and per fd. Re-acquiring the same byte on the same
  fd is an error on Windows, matching POSIX exclusive semantics; no call site
  relies on re-entrant locking.

``whole_file_flock`` takes the same modes for a lock file that another
program locks (Codex, agy, DeepSeek Harness). On POSIX it is ``flock`` too. On
Windows it locks every byte of the file with ``LockFileEx``, as Rust's
``File::lock`` does, so it conflicts with a lock on any part of the file.
"""
from __future__ import annotations


try:  # POSIX (macOS, Linux)
    import fcntl as _fcntl

    LOCK_EX = _fcntl.LOCK_EX
    LOCK_UN = _fcntl.LOCK_UN
    LOCK_NB = _fcntl.LOCK_NB

    def flock(fd: int, mode: int) -> None:
        _fcntl.flock(fd, mode)

    whole_file_flock = flock

except ImportError:  # Windows
    import errno as _errno
    import msvcrt as _msvcrt
    import os as _os
    import time as _time

    # Bit values picked to be distinct; only ever consumed by `flock()`
    # below, so the exact numbers don't matter as long as they don't collide.
    LOCK_EX = 0x2
    LOCK_NB = 0x4
    LOCK_UN = 0x8

    # One byte at a fixed offset no locked file of ours reaches (they are
    # small lock and state files). Windows allows locking past the end of a
    # file, and msvcrt.locking starts at the current position, so each call
    # seeks there and back. Below 2**31, where every CRT's offset fits.
    _LOCK_OFFSET = 0x7FFFFFFE
    _LOCK_NBYTES = 1
    _RETRY_INTERVAL = 0.1

    def _locking(fd: int, operation: int) -> None:
        position = _os.lseek(fd, 0, _os.SEEK_CUR)
        _os.lseek(fd, _LOCK_OFFSET, _os.SEEK_SET)
        try:
            _msvcrt.locking(fd, operation, _LOCK_NBYTES)
        finally:
            _os.lseek(fd, position, _os.SEEK_SET)

    def flock(fd: int, mode: int) -> None:
        if mode & LOCK_UN:
            try:
                _locking(fd, _msvcrt.LK_UNLCK)
            except OSError:
                # Match POSIX: releasing a lock we don't hold is a
                # silent no-op for our callers.
                pass
            return

        if mode & LOCK_NB:
            try:
                _locking(fd, _msvcrt.LK_NBLCK)
            except OSError as e:
                # msvcrt raises PermissionError (EACCES) on contention.
                # Re-raise as BlockingIOError to match the exception
                # POSIX fcntl gives when LOCK_NB finds the lock held.
                if e.errno in (_errno.EACCES, _errno.EAGAIN):
                    raise BlockingIOError(e.errno, str(e)) from None
                raise
            return

        # Blocking acquire. LK_LOCK retries for ~10s internally; loop
        # forever in case the holder is slow to release.
        while True:
            try:
                _locking(fd, _msvcrt.LK_LOCK)
                return
            except OSError as e:
                if e.errno not in (_errno.EACCES, _errno.EAGAIN, _errno.EDEADLK):
                    raise
                _time.sleep(_RETRY_INTERVAL)

    def whole_file_flock(fd: int, mode: int) -> None:
        import ctypes
        from ctypes import wintypes

        class _Overlapped(ctypes.Structure):  # its offset: the start of the file
            _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                        ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                        ("hEvent", wintypes.HANDLE)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        size = [wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped)]
        kernel.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, *size]
        kernel.LockFileEx.restype = wintypes.BOOL
        kernel.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, *size]
        kernel.UnlockFileEx.restype = wintypes.BOOL
        handle = _msvcrt.get_osfhandle(fd)
        every = 0xFFFFFFFF
        if mode & LOCK_UN:
            # Releasing a lock that is not held is a no-op, as in ``flock``.
            kernel.UnlockFileEx(handle, 0, every, every, ctypes.byref(_Overlapped()))
            return
        flags = 0x2 | (0x1 if mode & LOCK_NB else 0)  # EXCLUSIVE_LOCK, FAIL_IMMEDIATELY
        if not kernel.LockFileEx(handle, flags, 0, every, every, ctypes.byref(_Overlapped())):
            error = ctypes.get_last_error()
            if error in (33, 997):  # ERROR_LOCK_VIOLATION, ERROR_IO_PENDING
                raise BlockingIOError(_errno.EACCES, "the file is locked")
            raise ctypes.WinError(error)


__all__ = ["KeyedLocks", "LOCK_EX", "LOCK_NB", "LOCK_UN", "advisory_lock", "flock", "whole_file_flock"]


def _advisory_local():
    import threading

    state = getattr(_advisory_local, "state", None)
    if state is None:
        state = threading.local()
        _advisory_local.state = state
    return state


def advisory_lock(lock_path, *, reentrant: bool = True):
    """Cross-process exclusive advisory file lock with optional per-thread reentrancy."""
    import contextlib
    import os
    from pathlib import Path

    @contextlib.contextmanager
    def _ctx():
        path = Path(lock_path)
        local = _advisory_local()
        held = getattr(local, "held", None)
        if held is None:
            held = {}
            local.held = held
        key = os.path.normcase(os.path.abspath(os.fspath(path)))
        if reentrant:
            depth = held.get(key, 0)
            if depth > 0:
                held[key] = depth + 1
                try:
                    yield
                finally:
                    held[key] = depth
                return
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b") as handle:
            flock(handle.fileno(), LOCK_EX)
            held[key] = held.get(key, 0) + 1
            try:
                yield
            finally:
                remaining = held.get(key, 1) - 1
                if remaining <= 0:
                    held.pop(key, None)
                else:
                    held[key] = remaining
                flock(handle.fileno(), LOCK_UN)

    return _ctx()


class _WeakLock:
    """Thin weak-referenceable proxy around ``threading.Lock`` / ``RLock``."""

    __slots__ = ("_lock", "__weakref__")

    def __init__(self, reentrant: bool = False) -> None:
        import threading

        self._lock = threading.RLock() if reentrant else threading.Lock()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()

    def locked(self) -> bool:
        fn = getattr(self._lock, "locked", None)
        return bool(fn()) if callable(fn) else False

    def __enter__(self) -> "_WeakLock":
        self._lock.acquire()
        return self

    def __exit__(self, *args) -> None:
        self._lock.release()


class KeyedLocks:
    """One in-process ``threading.Lock`` (or ``RLock``) per key, made on first use.

    ``locks(key)`` returns the same lock while any caller still holds a reference
    to it, then reclaims idle entries automatically via a WeakValueDictionary.
    """

    def __init__(self, *, reentrant: bool = False) -> None:
        import threading
        import weakref

        self._reentrant = reentrant
        self._locks: "weakref.WeakValueDictionary[str, _WeakLock]" = weakref.WeakValueDictionary()
        self._master = threading.Lock()

    def __call__(self, key: str) -> _WeakLock:
        with self._master:
            lock = self._locks.get(key)
            if lock is None:
                lock = _WeakLock(reentrant=self._reentrant)
                self._locks[key] = lock
            return lock
