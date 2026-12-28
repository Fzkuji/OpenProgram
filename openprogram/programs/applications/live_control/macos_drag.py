"""One adjustable drag on one Mac window. The native driver alone posts and releases the button."""
from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

from .frames import Frame
from .window_watch import Watch

Point = tuple[float, float]
# A client or network can disappear between down and up. Never hold a button indefinitely.
HOLD_IDLE_SECONDS = 20.0
TICK = 1 / 60


def pixel(frame: Frame, x: Any, y: Any) -> Point:
    if not (type(x) in (int, float) and type(y) in (int, float) and 0 <= x < frame.width and 0 <= y < frame.height):
        raise ValueError("expected x and y inside the window picture")
    return x, y


def duration(row: dict) -> float | None:
    if "duration_ms" not in row:
        return None
    value = row["duration_ms"]
    if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
        raise ValueError("duration_ms must be positive")
    return value / 1000


class Motion:
    """The event loop replaces only the unfinished part of the path. One worker consumes it."""

    def __init__(self, key: str, watch: Watch, frame: Frame, *, release: bool, seconds: float | None,
                 event: Callable[[str, int], None]) -> None:
        self.key, self.watch, self.frame = key, watch, frame
        self._changed = threading.Condition()
        self._event = event
        self._release = release
        self._seconds = seconds
        self._destination: Point | None = None
        self._last: Point | None = None
        self.start: Point | None = None
        self.barrier: threading.Barrier | None = None
        self.revision = 1
        self.phase = "preparing"
        self.reason = ""
        self.down_at = self.up_at = 0.0

    def bind(self, start: Point, end: Point) -> None:
        with self._changed:
            self.start = self._last = self.frame.to_screen_point(*start)
            if self._destination is None:
                self._destination = self.frame.to_screen_point(*end)

    def _pixels(self, point: Point) -> Point:
        x, y, width, height = self.frame.screen_area
        return round((point[0] - x) * self.frame.width / width), round((point[1] - y) * self.frame.height / height)

    def report(self) -> dict:
        with self._changed:
            info = {"id": self.key, "window": self.watch.window, "frame": self.frame.seq,
                    "revision": self.revision, "phase": self.phase, "verified": False}
            if self.down_at:
                info["down_ms"] = round(self.down_at * 1000)
                if self._last is not None:
                    info["position"] = self._pixels(self._last)
            if self.up_at:
                info["up_ms"] = round(self.up_at * 1000)
            if self.reason:
                info["reason"] = self.reason
            return info

    def cancel(self, reason: str = "cancelled") -> None:
        with self._changed:
            if self.reason or self.up_at:
                return
            self.reason = reason
            self.revision += 1
            self._changed.notify_all()
            if self.barrier is not None and not self.down_at:
                self.barrier.abort()

    def check(self) -> None:
        if self.reason:
            raise ValueError(self.reason)

    def update(self, op: str, row: dict) -> None:
        """Corrections use the same picture geometry and never send a second mouse-down."""
        seconds = duration(row)
        end = None
        if op != "mouse_up" or "x" in row or "y" in row:
            end = pixel(self.frame, row.get("x"), row.get("y"))
        with self._changed:
            self.check()
            if self.phase in ("releasing", "released"):
                raise ValueError("already releasing, inspect the new picture")
            if "revision" in row and row["revision"] != self.revision:
                raise ValueError("action has a newer revision")
            # The pending group is validating the original two contact patches.
            if not self.down_at:
                if op == "mouse_up" and end is None:
                    self.cancel()
                    return
                raise ValueError("still preparing, wait for pressed before steering or cancel the action")
            if end is not None:
                self._destination = self.frame.to_screen_point(*end)
                self._seconds = seconds
            if op != "steer":
                self._release = op == "mouse_up"
            self.revision += 1
            self._changed.notify_all()

    def ready(self) -> None:
        self.check()
        if self.barrier is not None:
            try:
                self.barrier.wait(timeout=4)
            except threading.BrokenBarrierError:
                raise ValueError("another window was not ready, group not started") from None
        self.check()

    def pressed(self) -> None:
        with self._changed:
            self.down_at = time.monotonic()
            self.phase = "pressed"
            self._event(self.phase, self.revision)

    def moved(self, point: Point) -> None:
        with self._changed:
            self._last = point

    def released(self) -> None:
        with self._changed:
            self.up_at = time.monotonic()
            self.phase = "released"
            self._event(self.phase, self.revision)

    def points(self, check: Callable[[], None]) -> Iterator[Point]:
        seen = 0
        # Give the receiver time to enter its tracking loop. Use elapsed time, not sleeps per pixel.
        earliest = self.down_at + 0.07
        while True:
            check()
            with self._changed:
                self.check()
                now = time.monotonic()
                if self.revision != seen:
                    seen = self.revision
                    a, b = self._last, self._destination
                    assert a is not None and b is not None
                    begin = max(earliest, now)
                    distance = math.dist(a, b)
                    span = (self._seconds or min(0.65, max(0.12, distance / 850))) if distance else 0.0
                    arrived = not span
                    deadline = begin + span + HOLD_IDLE_SECONDS
                    self.phase = "moving" if span else "holding"
                if now < begin:
                    self._changed.wait(min(TICK, begin - now))
                    continue
                if arrived:
                    if self._release:
                        if now < begin + span + 0.05:
                            self._changed.wait(TICK)
                            continue
                        self.phase = "releasing"
                        return
                    if now >= deadline:
                        self.cancel("held input timed out")
                        self.check()
                    self._changed.wait(0.05)
                    continue
                t = min(1.0, (now - begin) / span)
                arrived = t == 1.0
                point = b if arrived else (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
            yield point
            with self._changed:
                if self.revision == seen and not self.reason:
                    if arrived and not self._release:
                        self.phase = "holding"
                        self._event(self.phase, seen)
                    self._changed.wait(max(0, TICK - (time.monotonic() - now)))
