"""What a file says, read again only after the file changed.

For loops that look at the same many files again and again: a look costs one
``stat`` a file, and only a file whose size or time moved is opened.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable, Generic, TypeVar

T = TypeVar("T")


class Unchanged(Generic[T]):
    """``read(path)``, remembered by the file's time and size.

    ``read`` raises OSError for a file that cannot be read; nothing is
    remembered then. The value is shared between callers, who do not change it.
    """

    def __init__(self, read: Callable[[Path], T], *, limit: int = 20_000) -> None:
        self._read = read
        self._limit = limit
        self._known: dict[str, tuple[tuple[int, int, int], T]] = {}
        self._lock = threading.Lock()

    def __call__(self, path: Path) -> T:
        found = path.stat()
        stamp = (found.st_mtime_ns, found.st_size, found.st_ino)
        key = str(path)
        with self._lock:
            known = self._known.get(key)
        if known is not None and known[0] == stamp:
            return known[1]
        value = self._read(path)
        with self._lock:
            if len(self._known) >= self._limit:
                self._known.clear()
            self._known[key] = (stamp, value)
        return value


__all__ = ["Unchanged"]
