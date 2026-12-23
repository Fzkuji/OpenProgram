"""Wake whatever waits on a stop signal the moment it is set.

A run's stop signal is a plain Event (a ``threading.Event`` for the turn,
an ``asyncio.Event`` inside its loop). It stays plain because request
options holding it are deep-copied, and an Event with a waiter attached
cannot be. What must happen when it is set (wake the turn's event loop,
cancel the task reading the provider stream) is registered here instead,
in a table keyed by the signal that is never copied, and :func:`fire`
runs it right after the signal is set (Codex: ``or_cancel(&token)`` on the
stream read, no polling).

Run stop callbacks directly on their owner loop, using a single
thread-safe handoff only when crossing threads or loops. Execution
commands remain deferred: they may be fired inside a store transaction.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import threading
import weakref
from dataclasses import dataclass
from typing import Any, Callable

_log = logging.getLogger(__name__)
_handles = itertools.count(1)


@dataclass(frozen=True, slots=True)
class _Entry:
    callback: Callable[[], None]
    loop: asyncio.AbstractEventLoop | None
    signal: weakref.ReferenceType[Any] | None = None


class _Registry:
    """Index both ways so cleanup never scans unrelated turns under the lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[int | str, dict[int, _Entry]] = {}
        self._keys: dict[int, int | str] = {}

    def add(self, key: int | str, entry: _Entry) -> int:
        handle = next(_handles)
        with self._lock:
            self._entries.setdefault(key, {})[handle] = entry
            self._keys[handle] = key
        return handle

    def remove(self, handle: int) -> None:
        with self._lock:
            key = self._keys.pop(handle, None)
            if key is None:
                return
            bucket = self._entries[key]
            entry = bucket.pop(handle)
            if not bucket:
                del self._entries[key]
        # Dropping a callback can release arbitrary objects, including
        # owners which unregister their own callbacks.
        del entry

    def snapshot(self, key: int | str) -> tuple[_Entry, ...]:
        with self._lock:
            bucket = self._entries.get(key)
            return tuple(bucket.values()) if bucket else ()


_signals = _Registry()
_executions = _Registry()


def register(signal: Any, callback: Callable[[], None], *, loop: Any = None) -> int:
    """Run callback on the given loop or, if omitted, in the firing thread."""
    return _signals.add(id(signal), _Entry(callback, loop, weakref.ref(signal)))


def unregister(handle: int) -> None:
    _signals.remove(handle)


def _deliver(entry: _Entry, *, current: asyncio.AbstractEventLoop | None = None) -> None:
    try:
        if entry.loop is None or entry.loop is current:
            entry.callback()
        elif not entry.loop.is_closed():
            try:
                entry.loop.call_soon_threadsafe(entry.callback)
            except RuntimeError:
                if not entry.loop.is_closed():
                    raise
    except Exception:
        _log.warning("wakeup failed", exc_info=True)


def fire(signal: Any) -> None:
    """Notify a snapshot of the signal's waiters outside the registry lock."""
    entries = _signals.snapshot(id(signal))
    if not entries:
        return
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    for entry in entries:
        # A stale registration must not match a reused object id.
        if entry.signal is not None and entry.signal() is signal:
            _deliver(entry, current=current)


def set_and_fire(signal: Any) -> None:
    """Set signal and wake what waits on it."""
    signal.set()
    fire(signal)


def registered(signal: Any) -> int:
    """How many callbacks wait on this signal."""
    return sum(
        1 for entry in _signals.snapshot(id(signal))
        if entry.signal is not None and entry.signal() is signal
    )


def register_execution(
    execution_id: str,
    callback: Callable[[], None],
    *,
    loop: Any = None,
) -> int:
    """Register a callback for commands accepted by this execution."""
    return _executions.add(execution_id, _Entry(callback, loop))


def unregister_execution(handle: int) -> None:
    _executions.remove(handle)


def fire_execution(execution_id: str) -> None:
    """Defer loop-bound command callbacks even on the calling loop."""
    if execution_id:
        for entry in _executions.snapshot(execution_id):
            _deliver(entry)


__all__ = [
    "fire",
    "fire_execution",
    "register",
    "register_execution",
    "registered",
    "set_and_fire",
    "unregister",
    "unregister_execution",
]
