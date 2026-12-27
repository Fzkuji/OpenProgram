"""In-memory, change-gated screen frame ring for Live Control.

Captured frames never touch disk; they stay in a bounded memory ring with
timestamped display geometry so executors can map coordinates accurately.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import io
import threading
import time
from typing import TYPE_CHECKING, Callable

from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.pictures import luma_grid, pictures_differ

if TYPE_CHECKING:
    from .elements import WindowTarget

_NUMPY_DISABLED = False
# The grid on which a new frame is compared with the last one: coarse, for this is done many times a second.
_GRID = (64, 36)


@dataclass(frozen=True)
class FrameSource:
    """A reference to the view used to plan an action, without keeping its image alive."""
    seq: int
    geometry: tuple
    windows: tuple[tuple[int, int], ...] = ()  # (window ID, delivered sequence) at response start


@dataclass(frozen=True)
class Frame:
    """One captured screen frame kept strictly in memory."""

    jpeg: bytes
    width: int
    height: int
    ts: float
    seq: int
    changed: bool = True
    display_id: int = 0
    origin: tuple[float, float] = (0.0, 0.0)
    scale: float = 1.0
    logical_size: tuple[float, float] | None = None
    app_name: str | None = None
    changed_rect: tuple[int, int, int, int] | None = None
    changed_fraction: float = 1.0
    meta: dict = field(default_factory=dict)
    # Set when the picture shows one window alone, because others cover it; and then the display that window is on.
    window: WindowTarget | None = None
    display_area: tuple[float, float, float, float] | None = None

    @property
    def geometry(self) -> tuple:
        """The coordinate system for an input. A new window can have exactly the old size."""
        return (self.display_id, self.origin, self.width, self.height, self.logical_size, self.scale,
                self.meta.get("background_window"),
                (self.window.key, self.window.bounds, self.window.group) if self.window else None)

    @property
    def source(self) -> FrameSource:
        return FrameSource(self.seq, self.geometry, self.meta.get("window_sources", ()))

    @property
    def surface(self) -> str:
        return f"Window {self.window.window_id} ({self.window.display_title})" if self.window else "Desktop"

    @property
    def screen_area(self) -> tuple[float, float, float, float]:
        """The display the picture is of, as x, y, width and height in screen points."""
        if self.display_area is not None:
            return self.display_area
        scale = self.scale if self.scale > 0 else 1.0
        width, height = self.logical_size or (self.width / scale, self.height / scale)
        return (*self.origin, width, height)

    def to_screen_point(self, px: float, py: float) -> tuple[float, float]:
        """Map frame pixel coordinates to Quartz global screen points."""
        if self.logical_size is not None and self.width > 0 and self.height > 0:
            lw, lh = self.logical_size
            return (
                self.origin[0] + (px / self.width) * lw,
                self.origin[1] + (py / self.height) * lh,
            )
        scale = self.scale if self.scale > 0 else 1.0
        return (self.origin[0] + px / scale, self.origin[1] + py / scale)


def _pillow_crop(jpeg: bytes, rect: tuple[int, int, int, int], quality: float) -> bytes | None:
    try:
        from PIL import Image

        with Image.open(io.BytesIO(jpeg)) as image:
            width, height = image.size
            x, y = max(0, min(width - 1, int(rect[0]))), max(0, min(height - 1, int(rect[1])))
            w, h = max(1, min(width - x, int(rect[2]))), max(1, min(height - y, int(rect[3])))
            out = io.BytesIO()
            image.convert("RGB").crop((x, y, x + w, y + h)).save(out, "JPEG", quality=int(round(quality * 100)))
            return out.getvalue()
    except Exception:
        return None


def _luma_diff_pure(
    cur_raw: bytes,
    prev_raw: bytes,
    gw: int,
    gh: int,
    threshold: int,
) -> tuple[int, int, int, int, int]:
    """Pure-Python memoryview luma cell diff returning ``(changed_cells, x0, y0, x1, y1)``."""
    mv_cur = memoryview(cur_raw)
    mv_prev = memoryview(prev_raw)
    changed = 0
    x0, y0, x1, y1 = gw, gh, -1, -1
    idx = 0
    for y in range(gh):
        for x in range(gw):
            if abs(mv_cur[idx] - mv_prev[idx]) > threshold:
                changed += 1
                if x < x0:
                    x0 = x
                if x >= x1:
                    x1 = x + 1
                if y < y0:
                    y0 = y
                if y >= y1:
                    y1 = y + 1
            idx += 1
    return changed, x0, y0, x1, y1


def diff_box(
    prev_jpeg: bytes | None,
    cur_jpeg: bytes,
    threshold: int = 24,
) -> tuple[float, tuple[int, int, int, int] | None]:
    """Return ``(changed_fraction, bounding_box_in_cur_pixels)`` or ``(0.0, None)``."""
    if prev_jpeg is not None and prev_jpeg == cur_jpeg:
        return 0.0, None
    cur = luma_grid(cur_jpeg, *_GRID)
    if cur is None:
        return (1.0, (0, 0, 1, 1))
    cw, ch, gw, gh, cur_raw = cur
    if prev_jpeg is None:
        return 1.0, (0, 0, cw, ch)
    prev = luma_grid(prev_jpeg, *_GRID)
    if prev is None or (prev[0], prev[1], prev[2], prev[3]) != (cw, ch, gw, gh):
        return 1.0, (0, 0, cw, ch)
    prev_raw = prev[4]

    np_mod = None
    if not _NUMPY_DISABLED:
        try:
            import numpy as np_mod  # type: ignore[no-redef]
        except Exception:
            np_mod = None

    if np_mod is not None:
        cur_arr = np_mod.frombuffer(cur_raw, dtype=np_mod.uint8).reshape((gh, gw))
        prev_arr = np_mod.frombuffer(prev_raw, dtype=np_mod.uint8).reshape((gh, gw))
        diff = np_mod.abs(cur_arr.astype(np_mod.int16) - prev_arr.astype(np_mod.int16)) > threshold
        ys, xs = np_mod.where(diff)
        changed_pixels = int(ys.size)
        if changed_pixels == 0:
            return 0.0, None
        x0, x1 = int(xs.min()), int(xs.max()) + 1
        y0, y1 = int(ys.min()), int(ys.max()) + 1
    else:
        changed_pixels, x0, y0, x1, y1 = _luma_diff_pure(cur_raw, prev_raw, gw, gh, threshold)
        if changed_pixels == 0:
            return 0.0, None

    sx, sy = cw / float(gw), ch / float(gh)
    full = (
        int(x0 * sx),
        int(y0 * sy),
        min(cw, int(x1 * sx) + 1),
        min(ch, int(y1 * sy) + 1),
    )
    frac = float(changed_pixels) / float(gw * gh)
    return frac, full


def crop_jpeg(
    jpeg: bytes,
    rect: tuple[int, int, int, int],
    *,
    quality: float = 0.85,
) -> bytes | None:
    """Crop ``(x, y, w, h)`` in frame pixels from ``jpeg`` and return a fresh JPEG."""
    try:
        import AppKit
        import Quartz
    except ImportError:
        return _pillow_crop(jpeg, rect, quality)
    try:

        nsdata = AppKit.NSData.dataWithBytes_length_(jpeg, len(jpeg))
        rep = AppKit.NSBitmapImageRep.imageRepWithData_(nsdata)
        if rep is None:
            return None
        cw = int(rep.pixelsWide())
        ch = int(rep.pixelsHigh())
        if cw <= 0 or ch <= 0:
            return None
        cg_img = rep.CGImage()
        if cg_img is None:
            return None
        rx, ry, rw, rh = rect
        ix = max(0, min(cw - 1, int(rx)))
        iy = max(0, min(ch - 1, int(ry)))
        iw = max(1, min(cw - ix, int(rw)))
        ih = max(1, min(ch - iy, int(rh)))
        sub_img = Quartz.CGImageCreateWithImageInRect(cg_img, Quartz.CGRectMake(ix, iy, iw, ih))
        if sub_img is None:
            return None
        sub_rep = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(sub_img)
        data = sub_rep.representationUsingType_properties_(
            AppKit.NSBitmapImageFileTypeJPEG,
            {AppKit.NSImageCompressionFactor: quality},
        )
        return bytes(data) if data is not None else None
    except Exception:
        return None


class FrameRing:
    """Thread-safe ring buffer of recent frames with asyncio change waiters."""

    def __init__(self, maxlen: int = 8) -> None:
        self._frames: deque[Frame] = deque(maxlen=max(1, maxlen))
        self._lock = threading.Lock()
        self._seq = 0
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    @property
    def seq(self) -> int:
        with self._lock:
            return self._seq

    def clear(self) -> None:
        """Drop all buffered JPEG frames immediately on session stop."""
        with self._lock:
            self._frames.clear()

    def push(
        self,
        *,
        jpeg: bytes,
        width: int,
        height: int,
        ts: float | None = None,
        display_id: int = 0,
        origin: tuple[float, float] = (0.0, 0.0),
        scale: float = 1.0,
        logical_size: tuple[float, float] | None = None,
        app_name: str | None = None,
        changed: bool = True,
        changed_rect: tuple[int, int, int, int] | None = None,
        changed_fraction: float = 1.0,
        window: WindowTarget | None = None,
        display_area: tuple[float, float, float, float] | None = None,
    ) -> Frame:
        """Append a frame and wake any async waiters."""
        with self._lock:
            self._seq += 1
            frame = Frame(
                jpeg=jpeg,
                width=width,
                height=height,
                ts=time.monotonic() if ts is None else ts,
                seq=self._seq,
                changed=changed,
                display_id=display_id,
                origin=origin,
                scale=scale,
                logical_size=logical_size,
                app_name=app_name,
                changed_rect=changed_rect,
                changed_fraction=changed_fraction,
                window=window,
                display_area=display_area,
            )
            self._frames.append(frame)
            waiters = list(self._waiters)
        for loop, event in waiters:
            if not loop.is_closed():
                loop.call_soon_threadsafe(event.set)
        return frame

    def newest(self) -> Frame | None:
        with self._lock:
            return self._frames[-1] if self._frames else None

    async def changed_since(self, started: float, timeout: float) -> Frame | None:
        """Wait for pixels sampled after the input, even if an older capture finished later."""
        return await self.wait_for(lambda f: f.ts >= started and f.changed, timeout)

    def at(self, seq: int) -> Frame | None:
        """The picture sent for a particular action, if it is still in memory."""
        with self._lock:
            return next((item for item in reversed(self._frames) if item.seq == seq), None)

    def latest(self, n: int = 1) -> list[Frame]:
        with self._lock:
            if n <= 0:
                return []
            return list(self._frames)[-n:]

    async def wait_for(
        self,
        predicate: Callable[[Frame], bool],
        timeout: float = 5.0,
    ) -> Frame | None:
        """Wait until the newest frame satisfies ``predicate`` or timeout elapses."""
        deadline = time.monotonic() + max(0.0, timeout)
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        entry = (loop, event)
        with self._lock:
            self._waiters.append(entry)
        try:
            while True:
                cur = self.newest()
                if cur is not None and predicate(cur):
                    return cur
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                event.clear()
                cur = self.newest()
                if cur is not None and predicate(cur):
                    return cur
                try:
                    await asyncio.wait_for(event.wait(), timeout=remaining)
                except TimeoutError:
                    return None
        finally:
            with self._lock:
                if entry in self._waiters:
                    self._waiters.remove(entry)


__all__ = ["Frame", "FrameRing", "crop_jpeg", "diff_box", "pictures_differ"]
