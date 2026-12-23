"""What was read out of a Topic file, kept until that file changes.

For lists a page asks for again and again. A write goes by the files
themselves and never reads through this.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

# Results held in all, the ones used last; a workspace has hundreds of files.
_MAX_KEPT = 8192
# A file changed this recently is read again: a second write within one step
# of the file system's clock would leave the same size and time.
_SETTLED_NS = 2_000_000_000

_lock = threading.Lock()
_kept: OrderedDict[tuple[str, str], tuple[tuple[int, ...], Any]] = OrderedDict()


def read_kept(path: Path, what: str, read: Callable[[Path], T]) -> T:
    """``read(path)``, or its earlier result while the file is the same.

    ``what`` names the reading, so several can be kept of one file. The
    result is shared between callers and must not be changed. Raises
    ``OSError`` when the file is gone.
    """
    # Before the read: a file replaced during it no longer has this stamp.
    info = path.stat()
    stamp = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    key = (what, str(path))
    with _lock:
        held = _kept.get(key)
        if held is not None and held[0] == stamp:
            _kept.move_to_end(key)
            return held[1]
    value = read(path)
    if time.time_ns() - max(info.st_mtime_ns, info.st_ctime_ns) >= _SETTLED_NS:
        with _lock:
            _kept[key] = (stamp, value)
            _kept.move_to_end(key)
            while len(_kept) > _MAX_KEPT:
                _kept.popitem(last=False)
    return value


__all__ = ["read_kept"]
