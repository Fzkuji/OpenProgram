"""Short, in-memory observations of specific background windows. Never used for desktop input."""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
import time
from typing import TYPE_CHECKING, Any, Callable

from .frames import Frame, diff_box
from .macos_capture import BlankCaptureError

if TYPE_CHECKING:
    from .macos_drag import Motion

UNOCCLUDE_COOLDOWN_S = 2.0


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
    motion: Motion | None = None
    history: deque[Frame] = field(default_factory=lambda: deque(maxlen=3))
    document: str | None = None
    notify: bool = False
    element: Any = field(default=None, repr=False)
    aliases: tuple[str, ...] = ()
    _last_unocclude_at: float = field(default=-1e9, repr=False)

    @property
    def launcher_pids(self) -> tuple[int, ...]:
        pids: list[int] = []
        for alias in self.aliases:
            if alias.casefold().startswith("pid:"):
                raw = alias[4:]
                if raw.isdigit():
                    value = int(raw)
                    if value > 0 and value != self.pid and value not in pids:
                        pids.append(value)
        return tuple(pids)

    def matches_app(self, app: str) -> bool:
        needle = app.casefold()
        return needle in (
            self.app.casefold(),
            self.bundle.casefold(),
            f"pid:{self.pid}",
            *(alias.casefold() for alias in self.aliases),
        )

    def reset_view(self) -> None:
        self.revision += 1
        self.previous = self.delivered = None
        self.history.clear()

    def close(self) -> None:
        if self.motion:
            self.motion.cancel("watch ended")
        self.reset_view()

    def picture(self, seq: int | None) -> Frame:
        if self.delivered and self.delivered.seq == seq:
            return self.delivered
        for frame in self.history:
            if frame.seq == seq and self.delivered and same_geometry(frame, self.delivered):
                return frame
        raise ValueError("window picture expired, inspect the latest view")

    def check_window(self, comp: Any, win: Any) -> None:
        if comp._ax_window_id(win) != self.window or comp._attr(win, "AXMinimized") is True:
            raise ValueError("window changed or minimized")
        document = comp._attr(win, "AXDocument")
        if self.document is not None and self.document != document:
            raise ValueError("window document changed")
        if isinstance(document, str):
            self.document = document
        sheets = comp._attr(win, "AXSheets")
        if isinstance(sheets, (tuple, list)) and sheets:
            raise ValueError("sheet opened, inspect the current window")

    @property
    def key(self) -> tuple[int, int]:
        return self.pid, self.window

    def capture(self, comp: Any, win: Any, allowed: Callable[[], None]) -> Frame:
        from .macos_capture import (
            BlankCaptureError,
            _png_to_jpeg,
            blank_frame_error,
            hidden_from_capture,
            is_blank_frame,
            read_refused_apps,
            unocclude_blank_window,
            window_is_occluded,
        )

        def check():
            allowed()
            if (time.monotonic() >= self.expires or hidden_from_capture(
                    self.bundle, self.app, refused=read_refused_apps()) or comp._ax_window_id(win) != self.window):
                raise ValueError("background window unavailable")

        check()
        self.check_window(comp, win)
        bounds = comp._frame(win)
        if not bounds or min(bounds[2:]) < 1:
            raise ValueError("window has no visible content")
        began = time.monotonic()
        png, scale = comp.capture_window(self.pid, bounds, window_id=self.window)
        if not png:
            raise ValueError("window unavailable for capture")
        if is_blank_frame(png):
            occluded = window_is_occluded(self.window, bounds)
            now = time.monotonic()
            if occluded and now - self._last_unocclude_at >= UNOCCLUDE_COOLDOWN_S:
                self._last_unocclude_at = now
                began = now
                png, scale, _ = unocclude_blank_window(
                    capture=lambda: comp.capture_window(self.pid, bounds, window_id=self.window),
                    window_id=self.window,
                    pid=self.pid,
                    bounds=bounds,
                    win=win,
                    comp=comp,
                    launcher_pids=self.launcher_pids,
                    check=check,
                )
            else:
                raise BlankCaptureError(blank_frame_error(occluded=occluded))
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
        self._blank_errors: OrderedDict[int, str] = OrderedDict()

    def record_blank_error(self, window_id: int, message: str) -> None:
        self._blank_errors[window_id] = message
        self._blank_errors.move_to_end(window_id)
        while len(self._blank_errors) > 16:
            self._blank_errors.popitem(last=False)

    def clear_blank_error(self, window_id: int) -> None:
        self._blank_errors.pop(window_id, None)

    def blank_error(self, window_id: int) -> str | None:
        return self._blank_errors.get(window_id)

    def clear(self) -> None:
        for watch in self.items.values():
            watch.close()
        self.items.clear()
        self._blank_errors.clear()

    def _prune(self) -> None:
        now = time.monotonic()
        for key in [key for key, watch in self.items.items() if watch.expires <= now]:
            self.items.pop(key).close()

    def __bool__(self) -> bool:
        self._prune()
        return bool(self.items)

    def sources(self) -> tuple[tuple[int, int], ...]:
        return tuple((w.window, w.delivered.seq) for w in self.items.values() if w.delivered is not None)

    def add(self, watch: Watch) -> None:
        self._prune()
        old = self.items.get(watch.key)
        if old and old is not watch:
            if old.motion:
                raise ValueError("window already watched, use the active action id")
            old.close()
        self.items[watch.key] = watch
        self.items.move_to_end(watch.key, last=False)
        self._blank_errors.pop(watch.window, None)

    def select(self, app: str, window: int | None) -> Watch:
        self._prune()
        matches = [w for w in self.items.values() if (window is None or w.window == window) and w.matches_app(app)]
        if len(matches) != 1:
            raise ValueError("watch that exact window and use the picture sent for it")
        if matches[0].delivered is None:
            raise ValueError("window picture pending or changed, inspect the latest picture; nothing sent")
        return matches[0]

    def remove(self, app: str, window: int | None) -> bool:
        selected = [key for key, row in self.items.items() if (window is None or window == row.window)
                    and row.matches_app(app)]
        for key in selected:
            self.items.pop(key).close()
        return bool(selected)

    def current(self, watch: Watch) -> bool:
        return self.items.get(watch.key) is watch and time.monotonic() < watch.expires

    async def next_picture(self, operate: Callable, stopped: Callable[[], bool],
                           watch: Watch | None = None) -> tuple[Watch, Frame] | None:
        if not self:
            return None
        watch = watch or next(iter(self.items.values()))
        if not self.current(watch):
            return None
        key, revision = watch.key, watch.revision
        self.items.move_to_end(key)
        step = {"app": f"pid:{watch.pid}", "window": watch.window}
        deadline = time.monotonic() + 4

        def check() -> None:
            if stopped() or time.monotonic() >= deadline or not self.current(watch) or revision != watch.revision:
                raise ValueError("interrupted")

        try:
            result = await asyncio.wait_for(asyncio.to_thread(operate, step, watch, check), timeout=4)
            check()
            frame = result["_frame"]
            self._blank_errors.pop(watch.window, None)
            if watch.previous is not None and watch.delivered and same_geometry(frame, watch.delivered):
                fraction, rect = await asyncio.to_thread(diff_box, watch.previous, frame.jpeg)
                if rect is None:
                    return None
                frame = replace(frame, changed_fraction=fraction, changed_rect=rect)
                check()
            return watch, frame
        except BlankCaptureError as exc:
            self.record_blank_error(watch.window, str(exc))
            if not stopped() and self.items.get(key) is watch and watch.revision == revision:
                self.items.pop(key).close()
            return None
        except Exception:
            if not stopped() and self.items.get(key) is watch and watch.revision == revision:
                self.items.pop(key).close()
            return None
