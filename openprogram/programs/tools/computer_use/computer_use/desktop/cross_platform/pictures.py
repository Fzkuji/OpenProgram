"""Whether two pictures of a screen or a window differ, finely enough for a tick or a word."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from functools import cached_property
import io

# The grid two pictures are compared on. A coarser one averages a tick or a changed word away.
GRID = (640, 400)
# How far a cell's brightness moves before it counts, so that JPEG noise does not, and how many cells must move.
_BRIGHTNESS = 12
_CELLS = 3

Grid = tuple[int, int, int, int, bytes]


def luma_grid(picture: bytes, width: int, height: int) -> Grid | None:
    """``(picture width, picture height, grid width, grid height, one brightness byte a cell)`` of a PNG or JPEG;
    None when it cannot be decoded. With AppKit and Quartz on macOS, Pillow elsewhere."""
    try:
        import AppKit
        import Quartz
    except ImportError:
        return _pillow_grid(picture, width, height)
    try:
        from objc import autorelease_pool
    except ImportError:
        autorelease_pool = nullcontext
    try:
        # A pooled worker thread has no pool of its own, and each decoded picture holds megabytes.
        with autorelease_pool():
            rep = AppKit.NSBitmapImageRep.imageRepWithData_(
                AppKit.NSData.dataWithBytes_length_(picture, len(picture)))
            image = rep.CGImage() if rep is not None else None
            if image is None:
                return None
            full_w, full_h = int(rep.pixelsWide()), int(rep.pixelsHigh())
            if full_w <= 0 or full_h <= 0:
                return None
            grid_w, grid_h = min(width, full_w), min(height, full_h)
            context = Quartz.CGBitmapContextCreate(None, grid_w, grid_h, 8, grid_w,
                                                   Quartz.CGColorSpaceCreateDeviceGray(), 0)
            if context is None:
                return None
            Quartz.CGContextDrawImage(context, Quartz.CGRectMake(0, 0, grid_w, grid_h), image)
            cells = Quartz.CGBitmapContextGetData(context)
            return (full_w, full_h, grid_w, grid_h, bytes(cells.as_buffer(grid_w * grid_h))) if cells else None
    except Exception:
        return None


def _pillow_grid(picture: bytes, width: int, height: int) -> Grid | None:
    try:
        from PIL import Image

        with Image.open(io.BytesIO(picture)) as image:
            full_w, full_h = image.size
            grid_w, grid_h = min(width, full_w), min(height, full_h)
            # A JPEG decodes at a fraction of its size for next to nothing; the grid needs no more.
            image.draft("L", (grid_w * 2, grid_h * 2))
            cells = image.convert("L").resize((grid_w, grid_h), Image.Resampling.BOX).tobytes()
            return full_w, full_h, grid_w, grid_h, cells
    except Exception:
        return None


@dataclass(frozen=True)
class Picture:
    """An encoded picture, decoded once however often it is compared."""
    data: bytes

    @cached_property
    def grid(self) -> Grid | None:
        return luma_grid(self.data, *GRID)

    def differs(self, other: Picture) -> bool:
        """Whether anything can be seen to have changed; two pictures that cannot be compared differ."""
        if self.data == other.data:
            return False
        one, two = self.grid, other.grid
        if one is None or two is None or one[:4] != two[:4]:
            return True
        width, moved = one[2], 0
        for start in range(0, len(one[4]), width):
            row, now = one[4][start:start + width], two[4][start:start + width]
            if row == now:
                continue
            moved += sum(abs(a - b) > _BRIGHTNESS for a, b in zip(row, now))
            if moved >= _CELLS:
                return True
        return False


def pictures_differ(before: bytes, now: bytes) -> bool:
    """Whether anything can be seen to have changed between two pictures, however small: a tick, a word, a caret."""
    return Picture(before).differs(Picture(now))


__all__ = ["Picture", "luma_grid", "pictures_differ"]
