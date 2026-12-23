"""Notices of changed files without the operating system: most tests ask what our code does with one."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from openprogram.host._platform import changes, file_events
from openprogram.host._platform.file_event_sources import Batch, Placed, Source


class Told(Source):
    """A source that tells what the test says, and nothing else."""

    def __init__(self, *, punctual: bool = True) -> None:
        super().__init__()
        #: Whether the notice of the hub's own file comes at once.
        self.punctual = punctual
        self.batch = Batch()
        #: What was asked for, one pair of (folders, trees) per request.
        self.placed: list[tuple[set[str], set[str]]] = []
        self.refuses: set[str] = set()

    def place(self, flat: set[str], trees: set[str], exact: bool) -> Placed:
        self.placed.append((flat, trees))
        self.made += 1
        return Placed(replaced=True, refused=frozenset(self.refuses & (flat | trees)))

    def probe(self, number: int) -> None:
        self.asked = number
        if self.punctual:
            self.batch.probes.append(number)

    def wait(self, timeout: float | None) -> Batch:
        if self.batch == Batch():
            super().wait(timeout)
        batch, self.batch = self.batch, Batch()
        return batch


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Notices:
    """A hub on the test's own thread and clock."""

    def __init__(self, *, punctual: bool = True, announce: Callable[..., None] = changes.signal) -> None:
        self.source, self.clock = Told(punctual=punctual), Clock()
        self.hub = file_events.Hub(self.source, announce, self.clock)

    def watch(self, *entries: file_events.Watched) -> None:
        self.hub.set((*self.hub.entries, *entries), more=True)

    def after(self, seconds: float, step: float = 0.5) -> None:
        """Let ``seconds`` pass; the hub wakes at least every ``step``."""
        until = self.clock.now + seconds
        while self.clock.now < until:
            self.clock.now = min(until, self.clock.now + step)
            self.hub.step()

    def tell(self, *paths: str | os.PathLike) -> None:
        self.source.batch.paths += map(str, paths)
        self.hub.step()


def tell(*paths: str | os.PathLike) -> None:
    """Notices of ``paths``, to everything ``changes.watch`` registered."""
    notices = Notices()
    notices.hub.set(file_events._watched, more=False)
    # Notices name real folders; the file itself may be a link, or gone.
    notices.tell(*(Path(os.path.realpath(Path(path).parent), Path(path).name) for path in paths))
    notices.after(max((entry.gather for entry in file_events._watched), default=0.0))


__all__ = ["Notices", "Told", "tell"]
