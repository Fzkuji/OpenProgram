"""The engine turns running in this process, by the agent session they write into.

An engine (``runtime.harnesses``) counts a turn in while it writes into an
agent's own session, and out when it has kept what it wrote; the app sync
leaves a session alone while any turn is counted in it, and writes what it
read only when no turn started since (``started``, ``unchanged``).

A process that reads for this one runs no engine: it is given the counts
(``counts``, ``take``), and told of each turn that begins or ends (``watch``).
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Callable, Iterable, Iterator, Optional

#: How many turns run in each (provider, agent session id).
running: dict[tuple[str, str], int] = {}
#: How many turns have started in each, ever: a reading taken before one started is stale.
_started: dict[tuple[str, str], int] = {}
#: Held while the sync writes what it read of one agent session. A turn that starts in
#: another session does not wait for it: a long import takes seconds.
_writing: dict[tuple[str, str], threading.Lock] = {}
#: Guards the three above, for a moment only; taken inside a session's own lock.
_lock = threading.Lock()
#: Called after a turn began or ended, on that turn's thread: it returns at once.
_watcher: Optional[Callable[[], None]] = None


class Busy(Exception):
    """An engine turn started in the agent session after the sync read it."""


def _writing_lock(key: tuple[str, str]) -> threading.Lock:
    with _lock:
        return _writing.setdefault(key, threading.Lock())


def enter_running(key: tuple[str, str]) -> None:
    with _writing_lock(key), _lock:
        running[key] = running.get(key, 0) + 1
        _started[key] = _started.get(key, 0) + 1
    _tell()


def watch(watcher: Optional[Callable[[], None]]) -> None:
    """Have ``watcher`` called after each turn that begins or ends; None: nobody."""
    global _watcher
    _watcher = watcher


def _tell() -> None:
    watcher = _watcher
    if watcher is not None:
        watcher()


def counts() -> list[tuple[str, str, int, int]]:
    """Provider, agent session, turns started and turns running, of each session an engine ran in."""
    with _lock:
        return [(*key, began, running.get(key, 0)) for key, began in _started.items()]


def take(values: Iterable[Iterable]) -> None:
    """Count what the process with the engines counted (``counts``). Taken before a file is
    opened, they are older than what it says: a turn they miss makes the reading stale."""
    given = {(str(provider), str(session)): (int(began), int(now)) for provider, session, began, now in values}
    with _lock:
        for counted, place in ((_started, 0), (running, 1)):
            counted.update((key, both[place]) for key, both in given.items() if both[place])
            for key in [key for key in counted if not given.get(key, (0, 0))[place]]:
                del counted[key]


def started(key: tuple[str, str]) -> int:
    """How many engine turns have started in ``key``: taken before the sync reads it."""
    with _lock:
        return _started.get(key, 0)


@contextmanager
def unchanged(key: tuple[str, str], since: int) -> Iterator[bool]:
    """Whether no engine turn ran in ``key`` since ``started`` said ``since``; while the
    block runs, no turn starts there, so what the sync read is what it writes."""
    with _writing_lock(key):
        with _lock:
            still = not running.get(key) and _started.get(key, 0) == since
        yield still


def leave_running(key: tuple[str, str]) -> None:
    with _lock:
        left = running.get(key, 0) - 1
        if left > 0:
            running[key] = left
        else:
            running.pop(key, None)
    _tell()


def is_running(key: tuple[str, str]) -> bool:
    return running.get(key, 0) > 0
