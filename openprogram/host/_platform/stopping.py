"""The process is stopping: long passes end at their next item.

A pass that runs in a pool thread (``asyncio.to_thread``) keeps the
interpreter from exiting until it returns: Python joins those threads at
exit. The worker announces its stop here first (``runner``), and a pass over
many items (importing other apps' conversations) looks before each one, so
the stop waits for one item, not for the pass.

Each item a pass is on is named here (:func:`working_on`) until it moves on
or ends (:func:`items`). An item is what must not be cut in half: importing
a conversation creates it, writes its turns and records it in the import
ledger, and a conversation created but not recorded would be created again
by the next pass. The worker's last resort, ending a process whose threads
did not stop (``runner._bound_exit``), waits for the items in progress and
names them.
"""
from __future__ import annotations

import contextlib
import threading
import time
from typing import Iterator

_stopping = threading.Event()
_changed = threading.Condition()
_working: dict[int, str] = {}


def begin() -> None:
    """This process is stopping."""
    _stopping.set()


def requested() -> bool:
    return _stopping.is_set()


def clear() -> None:
    """For tests: the process goes on."""
    _stopping.clear()


def working_on(description: str) -> None:
    """This thread is on one item now (the one before it is done)."""
    with _changed:
        _working[threading.get_ident()] = description


@contextlib.contextmanager
def items() -> Iterator[None]:
    """A pass over items: when it ends, however it ends, this thread is on none."""
    try:
        yield
    finally:
        with _changed:
            _working.pop(threading.get_ident(), None)
            _changed.notify_all()


def in_progress() -> dict[int, str]:
    """The items being worked on, by thread id."""
    with _changed:
        return dict(_working)


def wait_for_items(timeout: float) -> dict[int, str]:
    """Wait up to ``timeout`` for every item in progress to end; those that did not."""
    deadline = time.monotonic() + timeout
    with _changed:
        while _working:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            _changed.wait(left)
        return dict(_working)


__all__ = ["begin", "clear", "in_progress", "items", "requested", "wait_for_items", "working_on"]
