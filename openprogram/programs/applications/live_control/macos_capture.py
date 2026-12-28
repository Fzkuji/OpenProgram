"""macOS continuous change-gated screen capture for Live Control.

Excludes OpenProgram's own overlay windows and apps explicitly listed in
``computer_use.refused_apps``, reusing ``MacScreen`` and ``_Frameworks``
from ``computer_use``.
"""
from __future__ import annotations

import importlib.util
import logging
import platform
import threading
import time
from typing import TYPE_CHECKING, Any, Callable

from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.protected_bundles import (
    OWN_PREFIX,
    hidden_from_capture,
)
from openprogram.programs.tools.computer_use.computer_use.desktop.macos.blank_capture import (
    UNOCCLUDE_ACTIVATE_TIMEOUT_S,
    UNOCCLUDE_POLL_S,
    UNOCCLUDE_RAISE_WAIT_S,
    BlankCaptureError,
    blank_frame_error,
    is_blank_frame,
    unocclude_blank_window,
    window_is_occluded,
)

from .frames import Frame, FrameRing, diff_box

if TYPE_CHECKING:
    from .elements import WindowTarget

_log = logging.getLogger(__name__)

MAX_CAPTURE_LONG_EDGE = 1568
DEFAULT_JPEG_QUALITY = 0.70
_REQUIRED_SPECS = ("AppKit", "ApplicationServices", "Quartz", "ScreenCaptureKit")


def read_refused_apps() -> frozenset[str]:
    """Snapshot ``computer_use.refused_apps`` as lower-cased names and bundle IDs."""
    try:
        from openprogram.state.user.config import read_config

        listed = (read_config().get("computer_use") or {}).get("refused_apps")
    except Exception:
        _log.debug("failed to read computer_use.refused_apps", exc_info=True)
        return frozenset()
    if not isinstance(listed, list):
        return frozenset()
    return frozenset(str(item).strip().lower() for item in listed if str(item).strip())


def support(system: str | None = None) -> dict[str, Any]:
    """Check whether this host supports Live Control without touching NSApplication or TCC."""
    if (system or platform.system()) != "Darwin":
        return {"available": False, "reason": "Live Control is only available on macOS."}
    missing = [name for name in _REQUIRED_SPECS if importlib.util.find_spec(name) is None]
    if missing:
        return {"available": False, "reason": "missing PyObjC frameworks: " + ", ".join(missing)}
    return {"available": True, "reason": ""}


def check_access() -> dict[str, Any]:
    """Check whether macOS Accessibility and Screen Recording grants are present."""
    sup = support()
    if not sup["available"]:
        return {"available": False, "reason": sup["reason"], "capability": None}
    try:
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _Frameworks
        _, ax, cg, _ = _Frameworks.get()
    except Exception as exc:
        return {"available": False, "reason": f"macOS frameworks unavailable: {exc}", "capability": None}
    if not cg.CGPreflightScreenCaptureAccess():
        return {
            "available": False,
            "reason": (
                "OpenProgram needs Screen Recording access. Grant it in System Settings > "
                "Privacy & Security > Screen & System Audio Recording."
            ),
            "capability": "screen_recording",
        }
    if not ax.AXIsProcessTrusted():
        return {
            "available": False,
            "reason": (
                "OpenProgram needs Accessibility access. Grant it in System Settings > "
                "Privacy & Security > Accessibility."
            ),
            "capability": "accessibility",
        }
    return {"available": True, "reason": "", "capability": None}


def _png_to_jpeg(png_bytes: bytes, quality: float = DEFAULT_JPEG_QUALITY) -> tuple[bytes, int, int]:
    import AppKit

    nsdata = AppKit.NSData.dataWithBytes_length_(png_bytes, len(png_bytes))
    rep = AppKit.NSBitmapImageRep.imageRepWithData_(nsdata)
    if rep is None:
        raise ValueError("Unable to decode PNG screenshot")
    data = rep.representationUsingType_properties_(
        AppKit.NSBitmapImageFileTypeJPEG,
        {AppKit.NSImageCompressionFactor: quality},
    )
    if data is None:
        raise ValueError("Unable to encode screenshot as JPEG")
    return bytes(data), int(rep.pixelsWide()), int(rep.pixelsHigh())


def _window_rows() -> list[dict[str, Any]]:
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _Frameworks

    _, _, cg, _ = _Frameworks.get()
    return list(cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or [])


def _resolve_target_app_pids(target_app: str) -> set[int]:
    try:
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import backend as mac_backend

        comp = mac_backend()
        app = comp.resolve_app(target_app, launch=False)
        if app is None:
            return set()
        assoc = getattr(comp, "associated_pids", None)
        raw_pids = assoc(app) if callable(assoc) else None
        if isinstance(raw_pids, (list, tuple, set)) and raw_pids:
            return {int(p) for p in raw_pids}
        return {int(app.processIdentifier())}
    except Exception:
        return set()


def _select_display(displays: list[Any], display_id: int | None = None, target_app: str | None = None) -> Any:
    if display_id is not None:
        matched = next((d for d in displays if d.id == display_id), None)
        if matched is not None:
            return matched
    if target_app:
        needle = target_app.strip().lower()
        target_pids: set[int] | None = None
        try:
            rows = _window_rows()
        except Exception:
            rows = []
        fallback_disp = None
        for row in rows:
            if int(row.get("kCGWindowLayer", 0) or 0) != 0:
                continue
            if float(row.get("kCGWindowAlpha", 1) or 0) <= 0:
                continue
            bounds = row.get("kCGWindowBounds") or {}
            bw, bh = float(bounds.get("Width", 0) or 0), float(bounds.get("Height", 0) or 0)
            if bw <= 1 or bh <= 1:
                continue
            owner_name = str(row.get("kCGWindowOwnerName") or "").strip().lower()
            has_pid = "kCGWindowOwnerPID" in row
            owner_pid = int(row.get("kCGWindowOwnerPID", -1)) if has_pid else -1
            if has_pid:
                if target_pids is None:
                    target_pids = _resolve_target_app_pids(target_app)
                matched_row = owner_pid in target_pids if target_pids else bool(needle and owner_name == needle)
            else:
                matched_row = bool(needle and owner_name == needle)
            if matched_row:
                center = (float(bounds.get("X", 0) or 0) + bw / 2.0, float(bounds.get("Y", 0) or 0) + bh / 2.0)
                for disp in displays:
                    if disp.contains(center):
                        if bw >= 80 and bh >= 60:
                            return disp
                        if fallback_disp is None:
                            fallback_disp = disp
                        break
        if fallback_disp is not None:
            return fallback_disp
    return next((d for d in displays if d.main), displays[0])


def _own_main_window(window: Any) -> bool:
    """A window of OpenProgram like any application's, not the bar, the border or a hint over the screen."""
    owner = window.owningApplication()
    return (owner is not None and str(owner.bundleIdentifier() or "").lower().startswith(OWN_PREFIX)
            and int(window.windowLayer()) == 0)


def _default_capture(
    display_id: int | None = None,
    *,
    target_app: str | None = None,
    refused: frozenset[str] | None = None,
) -> tuple[bytes, int, int, int, tuple[float, float], float] | None:
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import capture as mac_capture
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import MacScreen, backend as screen_backend

    screen = screen_backend()
    displays = screen.displays()
    if not displays:
        return None
    target = _select_display(displays, display_id=display_id, target_app=target_app)
    phys_long_edge = max(1.0, target.size[0] * target.backing, target.size[1] * target.backing)
    scale = min(1.0, float(MAX_CAPTURE_LONG_EDGE) / phys_long_edge) * target.backing
    effective_refused = read_refused_apps() if refused is None else refused

    def hidden(owner: Any) -> bool:
        return owner.own or hidden_from_capture(owner.bundle, owner.name, refused=effective_refused)

    if type(screen) is MacScreen:
        image = mac_capture.display_image(
            target.id,
            target.size,
            scale,
            hidden=hidden,
            kept=_own_main_window,
            cursor=False,
        )
        jpeg, w, h = mac_capture.jpeg_with_size(image, quality=DEFAULT_JPEG_QUALITY)
    else:
        png_bytes = screen.capture(target, scale, hidden=hidden)
        jpeg, w, h = _png_to_jpeg(png_bytes)
    effective_scale = w / max(1.0, target.size[0])
    return jpeg, w, h, target.id, target.origin, effective_scale


def _shows(captured: tuple[Any, ...], window: WindowTarget) -> bool:
    """Whether a picture of a display is of the display the window is on."""
    _jpeg, width, height, _display, (left, top), scale = captured
    x, y = window.bounds[0] + window.bounds[2] / 2.0, window.bounds[1] + window.bounds[3] / 2.0
    return scale <= 0 or left <= x < left + width / scale and top <= y < top + height / scale


def _window_picture(window: WindowTarget, refused: frozenset[str]):
    """``(captured, display area)`` of one window that others cover, with the app's menus and sheets over it."""
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import capture as mac_capture
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import backend as mac_backend
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import backend as screen_backend

    displays = screen_backend().displays()
    if not displays:
        return None
    x, y, width, height = window.bounds
    display = next((d for d in displays if d.contains((x + width / 2.0, y + height / 2.0))), displays[0])
    display_area = (*display.origin, *display.size)
    if not window.group:
        # On another Space, which only a capture of the window itself reaches.
        png_bytes, scale = mac_backend().capture_window(window.pid, window.bounds, window_id=window.window_id)
        if png_bytes is None:
            return None
        jpeg, w, h = _png_to_jpeg(png_bytes)
        return (jpeg, w, h, display.id, (x, y), scale), display_area
    left, top = max(window.area[0], display.origin[0]), max(window.area[1], display.origin[1])
    right = min(window.area[0] + window.area[2], display.origin[0] + display.size[0])
    bottom = min(window.area[1] + window.area[3], display.origin[1] + display.size[1])
    if right - left < 1 or bottom - top < 1:
        return None
    long_edge = max(right - left, bottom - top) * display.backing
    image = mac_capture.display_image(
        display.id, display.size, min(1.0, MAX_CAPTURE_LONG_EDGE / long_edge) * display.backing,
        hidden=lambda owner: hidden_from_capture(owner.bundle, owner.name, refused=refused),
        region=(left - display.origin[0], top - display.origin[1], right - left, bottom - top),
        only=lambda one: int(one.windowID()) in window.group)
    jpeg, w, h = mac_capture.jpeg_with_size(image, quality=DEFAULT_JPEG_QUALITY)
    return (jpeg, w, h, display.id, (left, top), w / (right - left)), display_area


def _capture_here(display_id: int | None, *, target_app: str | None, refused: frozenset[str]):
    """One picture of the display in use, with this computer's own capture."""
    from . import host

    if host.windows():
        from . import windows_desktop
        return windows_desktop.capture(display_id, target_app=target_app, refused=refused)
    return _default_capture(display_id, target_app=target_app, refused=refused)


class ScreenStream:
    """Background capture loop pushing change-gated frames into a ``FrameRing``."""

    def __init__(
        self,
        ring: FrameRing,
        *,
        active_fps: float = 8.0,
        idle_fps: float = 0.5,
        display_id: int | None = None,
        target_app: str | None = None,
        refused: frozenset[str] | None = None,
        capture_fn: Callable[[], tuple[bytes, int, int, int, tuple[float, float], float] | None] | None = None,
        on_frame: Callable[[Frame], None] | None = None,
        should_capture: Callable[[], bool] | None = None,
        target_window: Callable[[], WindowTarget | None] | None = None,
    ) -> None:
        self.ring = ring
        self.active_fps = max(0.2, active_fps)
        self.idle_fps = max(0.1, idle_fps)
        self.display_id = display_id
        self.target_app = target_app
        self.refused: frozenset[str] = read_refused_apps() if refused is None else frozenset(refused)
        self._capture_fn = capture_fn or (
            lambda: _capture_here(self.display_id, target_app=self.target_app, refused=self.refused)
        )
        self._on_frame = on_frame
        self._should_capture = should_capture
        # The window the steps go to; the picture is of it alone while others cover it.
        self._target_window = target_window
        self._capturing = threading.Lock()
        self._publishing = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._busy_until = 0.0
        self._thread: threading.Thread | None = None
        self._prev_jpeg: bytes | None = None
        self._prev_place: tuple[Any, ...] | None = None
        self.last_error: str | None = None

    def mark_active(self, hold_s: float = 4.0) -> None:
        self._busy_until = max(self._busy_until, time.monotonic() + hold_s)
        self._wake.set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._wake.clear()
        self._thread = threading.Thread(target=self._run, name="live-control-capture", daemon=True)
        self._thread.start()

    def request_stop(self) -> None:
        """Prevent publication now without waiting for screen capture or image comparison."""
        with self._publishing:
            self._stop.set()
            self._prev_jpeg = None
        self._wake.set()

    def stop(self) -> None:
        self.request_stop()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def step_once(self) -> Frame | None:
        """Capture one frame and push it only if changed (or first frame)."""
        with self._capturing:
            frame = None if self._stop.is_set() else self._capture(only_changed=True)
        return self._told(frame)

    def capture_now(self) -> Frame | None:
        """A picture that is taken from now on, whether it differs from the last one or not; None if there is none."""
        try:
            with self._capturing:
                frame = None if self._stop.is_set() else self._capture(only_changed=False)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"[:240]
            return None
        return self._told(frame)

    def _picture(self) -> tuple[Any, WindowTarget | None, tuple[float, float, float, float] | None]:
        """``(captured, window, display area)``: of the display, or of the target window when that does not show it."""
        window = captured = None
        try:
            window = self._target_window() if self._target_window is not None else None
        except Exception:
            _log.debug("the target window could not be found", exc_info=True)
        if window is None or not window.covered:
            captured = self._capture_fn()
        if window is not None and (window.covered or captured is not None and not _shows(captured, window)):
            try:
                if found := _window_picture(window, self.refused):
                    if is_blank_frame(found[0][0]):
                        _log.debug("ignoring blank occluded capture for window %s", window.window_id)
                    else:
                        return found[0], window, found[1]
            except Exception:
                _log.debug("the target window could not be captured alone", exc_info=True)
        return captured or self._capture_fn(), None, None

    def _capture(self, *, only_changed: bool) -> Frame | None:
        # Queueing and encoding can straddle a click. Only sampling that began after it proves an effect.
        began = time.monotonic()
        captured, window, display_area = self._picture()
        if captured is None or self._stop.is_set():
            return None
        jpeg, width, height, did, origin, scale = captured
        # The same picture at another place is a new one: points on it lead elsewhere.
        place = (did, tuple(origin), scale, width, height, window.key if window is not None else None,
                 (window.bounds, window.group) if window is not None else None)
        frac, rect = diff_box(self._prev_jpeg, jpeg)
        changed = rect is not None or place != self._prev_place
        if self._prev_jpeg is not None and rect is None:
            if only_changed and not changed:
                return None
            rect = (0, 0, width, height)
        with self._publishing:
            if self._stop.is_set():
                return None
            self._prev_jpeg, self._prev_place = jpeg, place
            return self.ring.push(
                jpeg=jpeg, ts=began,
                width=width,
                height=height,
                display_id=did,
                origin=origin,
                scale=scale,
                logical_size=(width / scale, height / scale) if scale > 0 else None,
                app_name=window.app_name if window is not None else None,
                changed=changed,
                changed_rect=rect,
                changed_fraction=frac,
                window=window,
                display_area=display_area,
            )

    def _told(self, frame: Frame | None) -> Frame | None:
        if frame is None:
            return None
        if self._on_frame is not None:
            try:
                self._on_frame(frame)
            except Exception:
                _log.debug("ScreenStream on_frame callback failed", exc_info=True)
        return frame

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            allowed = True
            if self._should_capture is not None:
                try:
                    allowed = bool(self._should_capture())
                except Exception:
                    allowed = True
            if allowed:
                started = time.monotonic()
                try:
                    self.step_once()
                    self.last_error = None
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"[:240]
                fps = self.active_fps if time.monotonic() < self._busy_until else self.idle_fps
                # Include capture cost in the interval, with backpressure on slow displays.
                elapsed = time.monotonic() - started
                wait_s = max(1.0 / fps - elapsed, min(0.25, elapsed / 2))
            else:
                # Idle cascaded / paused sessions sleep quietly (0% WindowServer/OCR overhead)
                # and wake immediately when mark_active() is called.
                wait_s = 0.5
            self._wake.wait(timeout=wait_s)
