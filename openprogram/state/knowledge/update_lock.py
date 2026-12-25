"""One update of a collection at a time, from the App or from the command line.

The lock belongs to the process that holds it, so the system frees it when the
process ends. An update notes its beginning in the index (``KnowledgeIndex.begin``)
and removes the note at its end: a note without a lock is an update that was cut off.
"""
from __future__ import annotations

import errno
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from openprogram.host._platform.locking import LOCK_EX, LOCK_NB, LOCK_UN, flock

_NAME = "update.lock"
_HELD = (errno.EACCES, errno.EAGAIN, errno.EDEADLK)


def _taken(descriptor: int) -> bool:
    """Take the lock now; ``False`` when another update has it."""
    try:
        flock(descriptor, LOCK_EX | LOCK_NB)
        return True
    except OSError as error:
        if isinstance(error, BlockingIOError) or error.errno in _HELD:
            return False
        raise


@contextmanager
def update_lock(folder: Path, waiting: Callable[[], None]) -> Iterator[None]:
    """Hold the lock of the collection in ``folder``. ``waiting`` is called twice a second until it is free."""
    with open(folder / _NAME, "a+b") as handle:
        while not _taken(handle.fileno()):
            waiting()
            time.sleep(0.5)
        try:
            yield
        finally:
            flock(handle.fileno(), LOCK_UN)


def is_updating(folder: Path) -> bool:
    """Whether some process updates the collection in ``folder`` now."""
    try:
        with open(folder / _NAME, "r+b") as handle:
            if not _taken(handle.fileno()):
                return True
            flock(handle.fileno(), LOCK_UN)
            return False
    except OSError:     # never updated, or it cannot be looked at
        return False


__all__ = ["is_updating", "update_lock"]
