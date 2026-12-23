"""What is kept of each file read as it grows, for as long as it is looked at.

A file let go is read again from its start. A limit by number lets go of files
still being written once there are more of them than it holds: looked at in
turn, each is gone when its turn comes, and every look reads all of them whole.
So a file is let go only when nobody looked at it for :data:`KEPT_SECONDS`;
the number is limited far above what one person's agents write at once.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from typing import Generic, Optional, TypeVar

T = TypeVar("T")

#: Longer than ``live.HOT_WINDOW_SECONDS``, within which every full pass looks at a file written.
KEPT_SECONDS = 900.0
LIMIT = 1000


class FollowedFiles(Generic[T]):
    """By path. The owner's lock guards it."""

    def __init__(self) -> None:
        self._files: OrderedDict[str, tuple[float, T]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._files)

    def take(self, path: str) -> Optional[T]:
        """What is kept of ``path``, no longer kept: ``keep`` puts it back."""
        found = self._files.pop(path, None)
        return found[1] if found is not None else None

    def keep(self, path: str, value: T) -> None:
        now = time.monotonic()
        self._files[path] = (now, value)
        self._files.move_to_end(path)
        while True:
            oldest, (looked, _value) = next(iter(self._files.items()))
            if now - looked < KEPT_SECONDS and len(self._files) <= LIMIT:
                return
            del self._files[oldest]
