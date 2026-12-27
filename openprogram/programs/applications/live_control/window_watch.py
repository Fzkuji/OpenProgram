"""Short, in-memory observations of specific background windows. Never used for desktop input."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import time
from typing import Any, Callable

from .frames import Frame, diff_box


@dataclass
class Watch:
    pid: int
    window: int
    app: str
    bundle: str
    expires: float = float("inf")
    previous: bytes | None = None
    delivered: Frame | None = None
    # Identity of the last picture consumed by an input. A late read of that picture is obsolete.
    revision: int = 0
    busy: bool = False

    @property
    def key(self) -> tuple[int, int]:
        return self.pid, self.window

    def capture(self, comp: Any, win: Any, allowed: Callable[[], None]) -> Frame:
        from .macos_capture import _png_to_jpeg, hidden_from_capture, read_refused_apps

        def check():
            allowed()
            if (time.monotonic() >= self.expires or hidden_from_capture(
                    self.bundle, self.app, refused=read_refused_apps()) or comp._ax_window_id(win) != self.window):
                raise ValueError("background window unavailable")

        check()
        bounds = comp._frame(win)
        if not bounds or min(bounds[2:]) < 1:
            raise ValueError("window has no visible content")
        began = time.monotonic()
        png, scale = comp.capture_window(self.pid, bounds, window_id=self.window)
        if not png:
            raise ValueError("window unavailable for capture")
        jpeg, width, height = _png_to_jpeg(png)
        check()
        if tuple(comp._frame(win) or ()) != tuple(bounds):
            raise ValueError("window moved during capture")
        return Frame(jpeg=jpeg, width=width, height=height, ts=began, seq=0, scale=scale,
                     origin=(bounds[0], bounds[1]), logical_size=(bounds[2], bounds[3]),
                     app_name=self.app, meta={"background_window": self.window})


def same_geometry(one: Frame, other: Frame) -> bool:
    # The watch already binds PID and window ID. A delivered frame also carries transport metadata.
    return (one.screen_area, one.width, one.height, one.scale) == (other.screen_area, other.width, other.height, other.scale)


class Watches:
    """Each watched window owns its latest delivered picture and input revision."""

    def __init__(self) -> None:
        self.items: OrderedDict[tuple[int, int], Watch] = OrderedDict()

    def clear(self) -> None:
        self.items.clear()

    def _prune(self) -> None:
        now = time.monotonic()
        for key in [key for key, watch in self.items.items() if watch.expires <= now]:
            del self.items[key]

    def __bool__(self) -> bool:
        self._prune()
        return bool(self.items)

    def sources(self) -> tuple[tuple[int, int], ...]:
        return tuple((w.window, w.delivered.seq) for w in self.items.values() if w.delivered is not None)

    def add(self, watch: Watch) -> None:
        self._prune()
        self.items[watch.key] = watch
        self.items.move_to_end(watch.key, last=False)

    def select(self, app: str, window: int | None) -> Watch:
        self._prune()
        matches = [w for w in self.items.values() if (window is None or w.window == window)
                   and app.casefold() in (w.app.casefold(), w.bundle.casefold(), f"pid:{w.pid}")]
        if len(matches) != 1 or matches[0].delivered is None:
            raise ValueError("watch that exact window and use the picture sent for it")
        return matches[0]

    def remove(self, app: str, window: int | None) -> bool:
        selected = [key for key, row in self.items.items() if (window is None or window == row.window)
                    and app.casefold() in (row.app.casefold(), row.bundle.casefold(), f"pid:{row.pid}")]
        for key in selected:
            del self.items[key]
        return bool(selected)

    def current(self, watch: Watch) -> bool:
        return self.items.get(watch.key) is watch and time.monotonic() < watch.expires

    async def next_picture(self, operate: Callable, stopped: Callable[[], bool],
                           watch: Watch | None = None) -> tuple[Watch, Frame] | None:
        if not self:
            return None
        watch = watch or next(iter(self.items.values()))
        if not self.current(watch) or watch.busy:
            return None
        key, revision = watch.key, watch.revision
        self.items.move_to_end(key)
        step = {"app": f"pid:{watch.pid}", "window": watch.window}
        deadline = time.monotonic() + 3

        def check() -> None:
            if stopped() or time.monotonic() >= deadline or not self.current(watch) or revision != watch.revision:
                raise ValueError("interrupted")

        try:
            result = await asyncio.wait_for(asyncio.to_thread(operate, step, watch, check), timeout=3)
            check()
            frame = result["_frame"]
            if watch.previous is not None and watch.delivered and same_geometry(frame, watch.delivered):
                if (await asyncio.to_thread(diff_box, watch.previous, frame.jpeg))[1] is None:
                    return None
                check()
            return watch, frame
        except Exception:
            if self.items.get(key) is watch and watch.revision == revision:
                del self.items[key]
            return None
