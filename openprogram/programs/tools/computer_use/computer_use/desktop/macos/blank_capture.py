"""Detection and repaint recovery for solid-blank occluded macOS window captures.

Shared by ``computer_use.desktop.macos.state`` and Live Control so both the
direct window-watch path and delegated ``computer_use`` jobs recover from
occluded GPU/CEF surfaces (for example Steam Helper) that capture solid black.
"""
from __future__ import annotations

import io
import logging
import time
from typing import Any, Callable

from . import frameworks

_log = logging.getLogger(__name__)

UNOCCLUDE_RAISE_WAIT_S = 0.25
UNOCCLUDE_ACTIVATE_TIMEOUT_S = 1.4
UNOCCLUDE_POLL_S = 0.15
UNOCCLUDE_COOLDOWN_S = 2.0


class BlankCaptureError(ValueError):
    """A captured window image was solid/uniform blank (commonly an occluded GPU/CEF surface)."""


def is_blank_frame(image_bytes: bytes, *, max_spread: int = 2) -> bool:
    """Return True if an encoded PNG/JPEG frame is solid or uniform blank."""
    if not image_bytes:
        return False
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as image:
            if image.width <= 0 or image.height <= 0:
                return False
            extrema = image.convert("RGB").getextrema()
            return all((hi - lo) <= max_spread for lo, hi in extrema)
    except Exception:
        return False


def _window_rows() -> list[dict[str, Any]]:
    _, _, cg, _ = frameworks._frameworks()
    return list(cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or [])


def _rect_overlaps(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> bool:
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def window_is_occluded(
    window_id: int,
    bounds: tuple[float, float, float, float] | None = None,
    *,
    rows: list[dict[str, Any]] | None = None,
) -> bool:
    """Return True if an on-screen layer-0 window lies above ``window_id`` overlapping ``bounds``."""
    if not window_id:
        return False
    if rows is None:
        try:
            rows = _window_rows()
        except Exception:
            return False
    target_rect = tuple(float(v) for v in bounds) if bounds and len(bounds) == 4 else None
    above: list[tuple[float, float, float, float]] = []
    for row in rows:
        if int(row.get("kCGWindowLayer", 0) or 0) != 0:
            continue
        if float(row.get("kCGWindowAlpha", 1) or 0) <= 0:
            continue
        raw = row.get("kCGWindowBounds") or {}
        rw, rh = float(raw.get("Width", 0) or 0), float(raw.get("Height", 0) or 0)
        if rw <= 1 or rh <= 1:
            continue
        rect = (float(raw.get("X", 0) or 0), float(raw.get("Y", 0) or 0), rw, rh)
        cur_id = int(row.get("kCGWindowNumber", 0) or 0)
        if cur_id == window_id:
            use_rect = target_rect or rect
            return any(_rect_overlaps(other, use_rect) for other in above)
        above.append(rect)
    return False


def blank_frame_error(*, occluded: bool, attempted_surface: bool = False) -> str:
    if attempted_surface:
        return (
            "background window rendered blank/black even after raising and activating it; "
            "bring the window into view manually or switch to Drive mode (show_app) so it can paint"
        )
    if occluded:
        return (
            "background window rendered blank/black while covered by other windows; "
            "bring the window into view or call show_app in Drive mode so it can paint"
        )
    return "background window rendered blank/black; bring the window into view so it can paint"


def unocclude_blank_window(
    *,
    capture: Callable[[], tuple[bytes | None, float]],
    window_id: int,
    pid: int,
    bounds: tuple[float, float, float, float],
    win: Any = None,
    comp: Any = None,
    launcher_pids: tuple[int, ...] = (),
    check: Callable[[], None] = lambda: None,
    sleep: Callable[[float], None] = time.sleep,
    occluded_fn: Callable[..., bool] | None = None,
    desktop_fn: Callable[[], Any] | None = None,
    raise_wait_s: float = UNOCCLUDE_RAISE_WAIT_S,
    activate_timeout_s: float = UNOCCLUDE_ACTIVATE_TIMEOUT_S,
    poll_s: float = UNOCCLUDE_POLL_S,
    restore_front: bool = False,
) -> tuple[bytes, float, bool]:
    """Attempt to un-occlude a blank/black window so its GPU/CEF surface repaints.

    Tries non-activating ``AXRaise`` first, then activates the owning/launcher app
    and polls recapture until non-blank. Returns ``(png_bytes, scale, activated)``.
    Raises ``BlankCaptureError`` if the window remains blank.

    Both phases run inside ``front.forward()`` so the foreground guard does not
    restack or hide the window before the repaint capture finishes. When
    ``restore_front`` is True, the previously frontmost app and window stacking
    order are restored before exiting ``front.forward()``.
    """
    from openprogram.host._platform import front

    is_occluded = occluded_fn or window_is_occluded
    get_desktop = desktop_fn or front.desktop

    def _raise_win() -> None:
        if win is not None and comp is not None and callable(getattr(comp, "_perform", None)):
            try:
                comp._perform(win, "AXRaise")
            except Exception:
                _log.debug("AXRaise failed for window %s", window_id, exc_info=True)
            return
        desk = get_desktop()
        if desk is not None and callable(getattr(desk, "raise_window", None)):
            try:
                desk.raise_window(pid, window_id)
            except Exception:
                _log.debug("raise_window failed pid=%s wid=%s", pid, window_id, exc_info=True)

    # Step 1: non-activating AXRaise within the app's window stack.
    # Hold front.forward() so a recent focus-theft settle window does not push
    # the window back behind another window before the repaint capture completes.
    check()
    with front.forward():
        _raise_win()
        if raise_wait_s > 0:
            sleep(raise_wait_s)
        check()
        png, scale = capture()
        if png and not is_blank_frame(png):
            return png, scale, False

    # Step 2: if still covered by other apps, activate owning/launcher app so GPU/CEF repaints.
    if not is_occluded(window_id, bounds):
        raise BlankCaptureError(blank_frame_error(occluded=False))

    desk = get_desktop()
    if desk is None or not callable(getattr(desk, "activate", None)):
        raise BlankCaptureError(blank_frame_error(occluded=True))

    target_pids = tuple(dict.fromkeys([pid, *(p for p in launcher_pids if p > 0)]))
    tried: set[int] = set()

    def _activate_next() -> bool:
        for candidate in target_pids:
            if candidate in tried:
                continue
            tried.add(candidate)
            try:
                desk.activate(candidate)
            except Exception:
                _log.debug("activate failed pid=%s", candidate, exc_info=True)
            _raise_win()
            return True
        return False

    check()
    with front.forward():
        prev_pid: int | None = None
        prev_stack: list[Any] = []
        if restore_front:
            try:
                prev_pid = desk.front()
                prev_stack = list(desk.stack() or [])
            except Exception:
                _log.debug("reading front app before blank-window repaint failed", exc_info=True)
                prev_pid = None
                prev_stack = []
        try:
            _activate_next()
            deadline = time.monotonic() + max(0.0, activate_timeout_s)
            polls = 0
            while True:
                check()
                if poll_s > 0:
                    sleep(min(poll_s, max(0.0, deadline - time.monotonic())))
                check()
                png, scale = capture()
                if png and not is_blank_frame(png):
                    return png, scale, True
                polls += 1
                if polls == 2 and is_occluded(window_id, bounds):
                    _activate_next()
                if time.monotonic() >= deadline:
                    break
        finally:
            if restore_front and prev_pid and prev_pid not in target_pids and tried:
                try:
                    for rpid, rwid in front.restack(prev_stack, lambda p: p in tried):
                        try:
                            desk.raise_window(rpid, rwid)
                        except Exception:
                            break
                    desk.activate(prev_pid)
                except Exception:
                    _log.debug("restoring front app after blank-window repaint failed", exc_info=True)

    raise BlankCaptureError(blank_frame_error(occluded=True, attempted_surface=True))


__all__ = [
    "BlankCaptureError",
    "UNOCCLUDE_ACTIVATE_TIMEOUT_S",
    "UNOCCLUDE_COOLDOWN_S",
    "UNOCCLUDE_POLL_S",
    "UNOCCLUDE_RAISE_WAIT_S",
    "blank_frame_error",
    "is_blank_frame",
    "unocclude_blank_window",
    "window_is_occluded",
]
