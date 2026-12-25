"""A little disk space kept for deleting.

A deletion is noted before anything is taken away: in the record of the
conversation, in the list of the deleted ones, in the catalog. Each note needs
a few pages, and a full disk has none. ``disk-reserve`` in the state directory
holds them until then: :func:`use` deletes it when a deletion begins with less
room than that, and :func:`keep` makes it again once there is space.

Without it, such as when another program took the space first, a conversation
is still deleted (``store/record/removal.py``).
"""
from __future__ import annotations

import errno
import logging
import os
import threading
from pathlib import Path

from openprogram.host._platform import disk_space
from openprogram.host._platform.filesystem import replace_file

_log = logging.getLogger(__name__)

FILE = "disk-reserve"
#: What the notes of one deletion need several times over: a journal and its index for each of about ten databases.
BYTES = 4 * 1024 ** 2
#: A disk with less than this left soon has none, so the reserve is made before the next turn begins.
_MADE_BELOW = 2 * 1024 ** 3

_lock = threading.Lock()


def _path() -> Path:
    from openprogram.state.paths import get_state_dir

    return Path(get_state_dir()) / FILE


def use() -> bool:
    """Give the kept space back when the disk has less left than that. Whether it did."""
    try:
        path = _path()
        space = disk_space.space_of(path)
        if space is None or space.free >= BYTES:
            return False
        with _lock:
            path.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        _log.warning("the space kept for deleting was not given back", exc_info=True)
        return False
    _log.info("the disk is full: %d bytes kept for deleting are given back", BYTES)
    return True


def keep(*, only_when_low: bool = False) -> None:
    """Make the reserve when it is missing and there is room for it and for a turn's end.

    ``only_when_low``: not while the disk has much space left, for a caller that comes by often.
    """
    try:
        path = _path()
        space = disk_space.space_of(path)
        if space is None or space.free < disk_space.STOP_BELOW + BYTES or only_when_low and space.free >= _MADE_BELOW:
            return
        with _lock:
            if not path.exists():
                _make(path)
    except OSError:
        _log.info("no space is kept for deleting", exc_info=True)


def _make(path: Path) -> None:
    beside = path.with_name(FILE + ".new")
    try:
        with open(beside, "wb") as handle:
            # Random, so that a file system that compresses or leaves out zeros gives it real blocks.
            handle.write(os.urandom(BYTES))
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(beside, path)
    except OSError as error:
        beside.unlink(missing_ok=True)
        if error.errno != errno.ENOENT:     # the state directory is not there yet, or no longer
            raise


__all__ = ["BYTES", "FILE", "keep", "use"]
