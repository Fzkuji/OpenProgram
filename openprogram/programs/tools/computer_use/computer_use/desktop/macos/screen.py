"""The whole display of this Mac, operated with the real pointer and keyboard.

The ``window`` driver (:mod:`.computer`) reads one window and posts its input to
that window's process, so the user keeps the pointer and the front app.
This module is the other route: it reads a whole display and posts pointer
and key events at the HID tap, where the hardware's own events enter. The
real pointer moves, the event goes to whatever lies under it, keys go to the
front application, and system shortcuts work. That is what the desktop, the
menu bar, system dialogs, drags across windows and windows that ignore
background input need.

It holds no policy. The provider (``providers/screen/local.py``) asks it
what is under a point and what has keyboard focus, decides, and only then
asks it to send. A screenshot leaves out the applications the provider
names, which ScreenCaptureKit does by whole application.

Nothing here prompts for access: the grants are read with the preflight
calls, and a capture or an event without them fails.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import os
import platform
import threading
import time
from typing import Any, Callable, Iterable

from ..cross_platform import held_input, keys as keymap
from ..cross_platform.base import BadArgument, ComputerUseError, NotDispatched, check_cancelled, glide
from .skylight import SYNTHETIC_EVENT_USER_DATA, tag_synthetic_event
from .window_watch import OVERLAY_TITLE

_log = logging.getLogger(__name__)

_HOLD_MODIFIERS: dict[str, tuple[str, int, int]] = {
    "shift": ("shift", keymap.SHIFT, 56),
    "ctrl": ("ctrl", keymap.CONTROL, 59),
    "control": ("ctrl", keymap.CONTROL, 59),
    "opt": ("opt", keymap.OPTION, 58),
    "option": ("opt", keymap.OPTION, 58),
    "alt": ("opt", keymap.OPTION, 58),
    "cmd": ("cmd", keymap.COMMAND, 55),
    "command": ("cmd", keymap.COMMAND, 55),
    "super": ("cmd", keymap.COMMAND, 55),
}

# Both OpenProgram Apps (stable and Dev) and the worker's runtime share this bundle id prefix.
OWN_PREFIX = "ai.openprogram."
# The menu bar and other system chrome belong to this owner; a point there goes to the front application.
_WINDOW_SERVER = "Window Server"
# Window levels: the Dock's, and the menu bar's with its status items.
_DOCK_LAYER = 20
_MENU_BAR_LAYERS = frozenset({24, 25})
# How long an application may take to say what is under a point.
_AX_TIMEOUT = 0.5
MAX_DRAG_STEPS = 48
TICKS_PER_PAGE = 10
LINES_PER_TICK = 3
PIXELS_PER_EVENT = 40
# Keys that select everything in the focused field, and that submit it.
SELECT_ALL = "super+a"
SUBMIT = "Return"
SYSTEM = "macOS"


@dataclass(frozen=True)
class Display:
    """One display: its id, its top left and size in global points, its pixels per point."""
    id: int
    origin: tuple[float, float]
    size: tuple[float, float]
    backing: float = 1.0
    main: bool = False

    def contains(self, point: tuple[float, float]) -> bool:
        return (self.origin[0] <= point[0] < self.origin[0] + self.size[0]
                and self.origin[1] <= point[1] < self.origin[1] + self.size[1])


@dataclass(frozen=True)
class Owner:
    """The application a point or the keyboard focus belongs to."""
    pid: int
    bundle: str = ""
    name: str = ""

    @property
    def own(self) -> bool:
        """OpenProgram itself: either App, the worker, or this process."""
        return self.bundle.lower().startswith(OWN_PREFIX) or self.pid == os.getpid()

    @property
    def label(self) -> str:
        return self.name or self.bundle or f"process {self.pid}"


def hit_row(rows: Iterable[dict], point: tuple[float, float],
            own: Callable[[int], bool] = lambda pid: False) -> dict | None:
    """The window a pointer event at ``point`` most likely reaches, from the window server's rows, front to back.

    The list has no flag for a window that lets events through, and several
    such windows span the whole display: the Dock's, screen-sharing tools'
    overlays, and the App's own overlay, which draws the agent cursor and the
    control glow over the operated window. So only rows that take clicks as
    a rule count: application windows and panels below the Dock's level, the
    menu bar and its status items, and any window of OpenProgram except its
    overlay, so that OpenProgram is never missed. Transparent and empty rows
    take nothing.
    """
    x, y = point
    for row in rows:
        if row.get("kCGWindowName") == OVERLAY_TITLE or float(row.get("kCGWindowAlpha", 1) or 0) <= 0:
            continue
        bounds = row.get("kCGWindowBounds") or {}
        left, top = float(bounds.get("X", 0)), float(bounds.get("Y", 0))
        width, height = float(bounds.get("Width", 0)), float(bounds.get("Height", 0))
        if width <= 0 or height <= 0 or not (left <= x < left + width and top <= y < top + height):
            continue
        layer = int(row.get("kCGWindowLayer", 0) or 0)
        if layer < _DOCK_LAYER or layer in _MENU_BAR_LAYERS or own(int(row.get("kCGWindowOwnerPID", -1))):
            return row
    return None


def scroll_ticks(direction: str, pages: float, pixels: float, scale: float = 1.0) -> tuple[int, int, int, bool]:
    """``(ticks, dy, dx, in_pixels)`` of a wheel scroll; a positive delta reveals content above or to the left."""
    if pixels:
        ratio = float(scale) if scale and float(scale) > 0 else 1.0
        points = float(pixels) / ratio
        ticks = max(1, int(math.ceil(points / PIXELS_PER_EVENT)))
        step, in_pixels = max(1, int(round(points / ticks))), True
    else:
        ticks = max(1, int(round(pages * TICKS_PER_PAGE)))
        step, in_pixels = LINES_PER_TICK, False
    dy = {"up": step, "down": -step}.get(direction, 0)
    dx = {"left": step, "right": -step}.get(direction, 0)
    return ticks, dy, dx, in_pixels


def _frameworks():
    from . import frameworks as macos
    state = macos.support()
    if not state["available"]:
        raise ComputerUseError(state["reason"])
    return macos._Frameworks.get()


def bundle_path(pid: int) -> str:
    """The folder of the application a process belongs to, as ``/Applications/Slack.app``; "" without one."""
    appkit, _, _, _ = _frameworks()
    app = appkit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    url = app.bundleURL() if app is not None else None
    return str(url.path()) if url is not None else ""


class MacScreen:
    """This Mac's displays, read whole, and its real pointer and keyboard."""

    system = SYSTEM
    select_all = SELECT_ALL
    submit = SUBMIT
    _takes_scroll_scale = True

    def __init__(self, *, event_tag: int = SYNTHETIC_EVENT_USER_DATA) -> None:
        self._lock = threading.Lock()
        self._event_tag = int(event_tag)
        self._state_lock = threading.RLock()
        self._held: dict[str, tuple[int, int]] = {}
        self._held_mouse: tuple[tuple[float, float], str] | None = None
        self._abort = threading.Event()
        self._abort_gen: int = 0
        self._cg_provider: Callable[[], Any] | None = None
        self._pointer_provider: Callable[[], tuple[float, float]] | None = None

    # -- what it can do now ---------------------------------------------------

    @staticmethod
    def support() -> dict[str, Any]:
        from . import frameworks as macos
        return macos.support()

    def grants(self) -> dict[str, bool]:
        """Which grants this process holds, read without asking: screen recording and accessibility."""
        _, ax, cg, _ = _frameworks()
        return {"screen_recording": bool(cg.CGPreflightScreenCaptureAccess()),
                "accessibility": bool(ax.AXIsProcessTrusted())}

    def locked(self) -> bool:
        from . import frameworks as macos
        return macos._screen_locked()

    def version(self) -> str:
        return platform.mac_ver()[0]

    # -- reading --------------------------------------------------------------

    def displays(self) -> list[Display]:
        """The active displays, main first. Needs no grant."""
        _, _, cg, _ = _frameworks()
        error, ids, count = cg.CGGetActiveDisplayList(32, None, None)
        if error:
            raise ComputerUseError(f"the displays could not be listed (error {error})")
        main = int(cg.CGMainDisplayID())
        found = []
        for display_id in list(ids or [])[:count]:
            bounds = cg.CGDisplayBounds(display_id)
            width, height = float(bounds.size.width), float(bounds.size.height)
            backing = 1.0
            mode = cg.CGDisplayCopyDisplayMode(display_id)
            if mode is not None and cg.CGDisplayModeGetWidth(mode):
                backing = float(cg.CGDisplayModeGetPixelWidth(mode)) / float(cg.CGDisplayModeGetWidth(mode))
            found.append(Display(int(display_id), (float(bounds.origin.x), float(bounds.origin.y)),
                                 (width, height), max(1.0, backing), int(display_id) == main))
        return sorted(found, key=lambda display: not display.main)

    def capture(self, display: Display, scale: float, *, region: tuple[float, float, float, float] | None = None,
                hidden: Callable[[Owner], bool] = lambda owner: False) -> bytes:
        """PNG of ``display`` (or of ``region``, display-relative points) at ``scale`` pixels per point.

        The applications ``hidden`` names are left out whole; what lies beneath
        their windows shows instead. The pointer is not drawn.
        """
        _frameworks()
        from . import capture as mac_capture

        image = mac_capture.display_image(
            display.id,
            display.size,
            scale,
            hidden=hidden,
            region=region,
            cursor=False,
        )
        return mac_capture.png(image)

    def _owner(self, pid: int, name: str = "") -> Owner:
        appkit, _, _, _ = _frameworks()
        app = appkit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if app is None:
            return Owner(pid, "", name)
        return Owner(pid, str(app.bundleIdentifier() or ""), str(app.localizedName() or name))

    def front(self) -> Owner | None:
        """The application keys go to. Read from the process manager: NSWorkspace is stale in a worker."""
        from openprogram.host._platform import front
        desk = front.desktop()
        pid = desk.front() if desk is not None else None
        return self._owner(pid) if pid else None

    def owner_at(self, point: tuple[float, float]) -> Owner | None:
        """The application whose window takes a pointer event at ``point``; the menu bar is the front one's.

        Accessibility answers first: its hit test is the window server's own,
        which passes over windows that let events through. The window list is
        the fallback, and is used as well when Accessibility names the App's
        overlay.
        """
        owner = self._accessible_owner(point)
        if owner is not None:
            return owner
        _, _, cg, _ = _frameworks()
        rows = list(cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or [])
        row = hit_row(rows, point, own=lambda pid: self._owner(pid).own)
        if row is None:
            return None
        if str(row.get("kCGWindowOwnerName") or "") == _WINDOW_SERVER:
            return self.front()
        return self._owner(int(row.get("kCGWindowOwnerPID", -1)), str(row.get("kCGWindowOwnerName") or ""))

    def _accessible_owner(self, point: tuple[float, float]) -> Owner | None:
        _, ax, _, _ = _frameworks()
        if not ax.AXIsProcessTrusted():
            return None
        system = ax.AXUIElementCreateSystemWide()
        ax.AXUIElementSetMessagingTimeout(system, _AX_TIMEOUT)
        code, element = ax.AXUIElementCopyElementAtPosition(system, float(point[0]), float(point[1]), None)
        if code != 0 or element is None:
            return None
        code, pid = ax.AXUIElementGetPid(element, None)
        if code != 0 or not pid:
            return None
        code, window = ax.AXUIElementCopyAttributeValue(element, "AXWindow", None)
        if code == 0 and window is not None:
            code, title = ax.AXUIElementCopyAttributeValue(window, "AXTitle", None)
            if code == 0 and str(title or "") == OVERLAY_TITLE:
                return None
        return self._owner(int(pid))

    def pointer(self) -> tuple[float, float]:
        provider = getattr(self, "_pointer_provider", None)
        if provider is not None:
            return provider()
        cg = self._cg()
        location = cg.CGEventGetLocation(cg.CGEventCreate(None))
        return float(location.x), float(location.y)

    # -- sending, at the HID tap ----------------------------------------------

    def _cg(self):
        provider = getattr(self, "_cg_provider", None)
        if provider is not None:
            return provider()
        _, _, cg, _ = _frameworks()
        return cg

    def _event_user_data(self) -> int:
        return int(getattr(self, "_event_tag", SYNTHETIC_EVENT_USER_DATA))

    def _held_flags(self) -> int:
        state_lock = getattr(self, "_state_lock", None)
        held = getattr(self, "_held", None)
        if state_lock is None or not held:
            return 0
        with state_lock:
            flags = 0
            for flag, _code in held.values():
                flags |= flag
            return flags

    def _source(self, cg):
        source = cg.CGEventSourceCreate(cg.kCGEventSourceStateHIDSystemState)
        if source is not None and hasattr(cg, "CGEventSourceSetUserData"):
            cg.CGEventSourceSetUserData(source, self._event_user_data())
        return source

    def _post(self, cg, event) -> None:
        cg.CGEventPost(cg.kCGHIDEventTap, event)

    def _post_change(self, cg, event, change: tuple[str, bool] | None) -> None:
        """Post an event that presses or lets go of ``change``; it is let go of also if this process is killed."""
        with held_input.sending([change] if change is not None else (), through=cg):
            self._post(cg, event)

    @staticmethod
    def _button_change(cg, kind) -> tuple[str, bool] | None:
        for name, down, up in (("left", "kCGEventLeftMouseDown", "kCGEventLeftMouseUp"),
                               ("right", "kCGEventRightMouseDown", "kCGEventRightMouseUp"),
                               ("middle", "kCGEventOtherMouseDown", "kCGEventOtherMouseUp")):
            if kind in (getattr(cg, down, None), getattr(cg, up, None)):
                return f"button {name}", kind == getattr(cg, up, None)
        return None

    @staticmethod
    def _mouse_kinds(cg, button: str) -> tuple[int, int, int, int]:
        if button not in ("left", "right", "middle"):
            raise BadArgument(f"unknown mouse button {button!r}")
        return {
            "left": (cg.kCGEventLeftMouseDown, cg.kCGEventLeftMouseUp, cg.kCGMouseButtonLeft, cg.kCGEventLeftMouseDragged),
            "right": (
                cg.kCGEventRightMouseDown,
                cg.kCGEventRightMouseUp,
                cg.kCGMouseButtonRight,
                getattr(cg, "kCGEventRightMouseDragged", cg.kCGEventLeftMouseDragged),
            ),
            "middle": (
                cg.kCGEventOtherMouseDown,
                cg.kCGEventOtherMouseUp,
                cg.kCGMouseButtonCenter,
                getattr(cg, "kCGEventOtherMouseDragged", cg.kCGEventLeftMouseDragged),
            ),
        }[button]

    def _mouse(self, cg, kind, point, button, flags: int = 0, click_state: int = 0,
               *, include_held: bool = True):
        source = self._source(cg)
        event = cg.CGEventCreateMouseEvent(source, kind, point, button)
        effective_flags = (flags | self._held_flags()) if include_held else flags
        if effective_flags:
            cg.CGEventSetFlags(event, effective_flags)
        if click_state:
            cg.CGEventSetIntegerValueField(event, cg.kCGMouseEventClickState, click_state)
        tag_synthetic_event(cg, event, self._event_user_data())
        self._post_change(cg, event, self._button_change(cg, kind))

    def _key(self, cg, keycode: int, down: bool, flags: int, text: str = "",
             timestamp_ns: int | None = None, *, include_held: bool = True) -> None:
        source = self._source(cg)
        event = cg.CGEventCreateKeyboardEvent(source, keycode, down)
        effective_flags = (flags | self._held_flags()) if include_held else flags
        cg.CGEventSetFlags(event, effective_flags)
        if text:
            cg.CGEventKeyboardSetUnicodeString(event, len(text.encode("utf-16-le")) // 2, text)
        if timestamp_ns is not None and hasattr(cg, "CGEventSetTimestamp"):
            cg.CGEventSetTimestamp(event, int(timestamp_ns))
        tag_synthetic_event(cg, event, self._event_user_data())
        # A typed character goes up right after it went down, without a pause in which it could stay down.
        self._post_change(cg, event, None if timestamp_ns is not None else (f"key {keycode}", not down))

    def _holding(self, cg, flags: int, body: Callable[[], None]) -> None:
        """Hold the modifier keys of ``flags`` down around ``body``, releasing them whatever happens."""
        with self._state_lock:
            already_codes = {code for _flag, code in self._held.values()}
        held, now = [], 0
        try:
            for flag, code in keymap.MODIFIER_KEYCODES.items():
                if (flags & flag) and code not in already_codes:
                    now |= flag
                    self._key(cg, code, True, now)
                    held.append((flag, code))
                    time.sleep(0.008)
            body()
        finally:
            for flag, code in reversed(held):
                now &= ~flag
                self._key(cg, code, False, now)
                time.sleep(0.008)

    def hold(self, key: str) -> None:
        """Press and hold a modifier key until :meth:`release` or :meth:`release_all`."""
        entry = _HOLD_MODIFIERS.get(str(key).strip().lower())
        if entry is None:
            raise BadArgument(f"unsupported modifier key for hold: {key!r}")
        norm, flag, keycode = entry
        cg = self._cg()
        with self._state_lock:
            gen = self._abort_gen
        with self._lock:
            self._key(cg, keycode, True, flag)
        with self._state_lock:
            aborted = self._abort_gen != gen
            if not aborted:
                self._held[norm] = (flag, keycode)
        if aborted:
            self._key(cg, keycode, False, 0, include_held=False)

    def release(self, key: str) -> None:
        """Release one held modifier key."""
        entry = _HOLD_MODIFIERS.get(str(key).strip().lower())
        if entry is None:
            return
        norm = entry[0]
        with self._state_lock:
            removed = self._held.pop(norm, None)
        if removed is not None:
            cg = self._cg()
            with self._lock:
                self._key(cg, removed[1], False, 0)

    def mouse_down(self, point: tuple[float, float], button: str = "left") -> None:
        """Press and hold a mouse button at ``point`` until :meth:`mouse_up` or :meth:`release_all`."""
        cg = self._cg()
        down, up, code, _ = self._mouse_kinds(cg, button)
        with self._state_lock:
            gen = self._abort_gen
        with self._lock:
            self._mouse(cg, down, point, code, click_state=1)
        with self._state_lock:
            aborted = self._abort_gen != gen
            if not aborted:
                self._held_mouse = (point, button)
        if aborted:
            self._mouse(cg, up, point, code, flags=0, click_state=1, include_held=False)

    def mouse_up(self, point: tuple[float, float] | None = None, button: str | None = None) -> None:
        """Release a held mouse button at ``point`` (or the current pointer position)."""
        with self._state_lock:
            held = self._held_mouse
            self._held_mouse = None
        btn = button or (held[1] if held is not None else "left")
        pt = point or (held[0] if held is not None else None)
        if pt is None:
            pt = self.pointer()
        cg = self._cg()
        _, up, code, _ = self._mouse_kinds(cg, btn)
        with self._lock:
            self._mouse(cg, up, pt, code, click_state=1)

    def release_all(self) -> None:
        """Abort active loops and release all depressed keys and mouse buttons without waiting on ``_lock``."""
        self._abort.set()
        with self._state_lock:
            self._abort_gen += 1
            held_mouse = self._held_mouse
            self._held_mouse = None
            keys_to_release = list(reversed(list(self._held.values())))
            self._held.clear()
        if held_mouse is None and not keys_to_release:
            return
        try:
            cg = self._cg()
            if held_mouse is not None:
                # The user's pointer may already be over another window when they take over.
                pt, btn = held_mouse
                _, up, code, _ = self._mouse_kinds(cg, btn)
                self._mouse(cg, up, pt, code, flags=0, click_state=1, include_held=False)
            for _flag, keycode in keys_to_release:
                self._key(cg, keycode, False, 0, include_held=False)
        except Exception:
            _log.debug("MacScreen.release_all failed", exc_info=True)

    def move(self, point: tuple[float, float], seconds: float = 0.0) -> None:
        """Move the pointer, or drag with a held button. With ``seconds`` it travels there from where it is."""
        cg = self._cg()
        self._abort.clear()
        with self._lock:
            with self._state_lock:
                held_mouse = self._held_mouse
            for at in glide(self.pointer(), point, seconds) if seconds > 0 else (point,):
                if self._abort.is_set():
                    return
                if held_mouse is not None:
                    _, _, code, drag_kind = self._mouse_kinds(cg, held_mouse[1])
                    self._mouse(cg, drag_kind, at, code, click_state=1)
                    with self._state_lock:
                        if self._held_mouse is not None:
                            self._held_mouse = (at, held_mouse[1])
                else:
                    self._mouse(cg, cg.kCGEventMouseMoved, at, cg.kCGMouseButtonLeft)
        if not seconds:
            time.sleep(0.02)

    def click(self, point: tuple[float, float], button: str, count: int, modifiers: str = "",
              hold: float = 0.0) -> None:
        cg = self._cg()
        try:
            flags = keymap.modifier_flags(modifiers)
        except keymap.KeyNameError as exc:
            raise BadArgument(str(exc)) from None
        down, up, code, _ = self._mouse_kinds(cg, button)

        def gesture() -> None:
            self._mouse(cg, cg.kCGEventMouseMoved, point, cg.kCGMouseButtonLeft, flags)
            time.sleep(0.03)
            for click in range(1, count + 1):
                self._mouse(cg, down, point, code, flags, click)
                time.sleep(max(0.03, hold))
                self._mouse(cg, up, point, code, flags, click)
                if click < count:
                    time.sleep(0.06)

        with self._lock:
            self._holding(cg, flags, gesture)

    def drag(self, start: tuple[float, float], end: tuple[float, float], seconds: float, *,
             check: Callable[[], None] | None = None) -> None:
        """Dispatch one gesture. Recheck the target under the input lock, including after the initial move."""
        cg = self._cg()
        left = cg.kCGMouseButtonLeft
        distance = math.hypot(end[0] - start[0], end[1] - start[1])
        steps = max(2, min(MAX_DRAG_STEPS, int(distance / 12) + 1))
        self._abort.clear()
        with self._lock:
            if check:
                check()
            if self._abort.is_set():
                return
            self._mouse(cg, cg.kCGEventMouseMoved, start, left)
            time.sleep(0.03)
            if check:
                check()
            if self._abort.is_set():
                return
            self._mouse(cg, cg.kCGEventLeftMouseDown, start, left, click_state=1)
            last = start
            with self._state_lock:
                self._held_mouse = (start, "left")
            try:
                if self._abort.is_set():
                    return
                time.sleep(0.12)
                for step in range(1, steps + 1):
                    if check:
                        check()
                    if self._abort.is_set():
                        break
                    t = step / steps
                    point = (start[0] + (end[0] - start[0]) * t, start[1] + (end[1] - start[1]) * t)
                    # Publish the point and post its event together. An input callback can
                    # release the button during the post, before we return to the loop.
                    with self._state_lock:
                        if self._held_mouse is None or self._abort.is_set():
                            break
                        self._held_mouse = (point, "left")
                        self._mouse(cg, cg.kCGEventLeftMouseDragged, point, left, click_state=1)
                        last = point
                    if self._abort.is_set():
                        break
                    time.sleep(max(0.012, seconds / steps))
                if not self._abort.is_set():
                    time.sleep(0.08)
                    if check:
                        check()
            finally:
                # The button never stays down, also when the drag was cancelled halfway.
                with self._state_lock:
                    still_down = self._held_mouse is not None
                    self._held_mouse = None
                if still_down:
                    self._mouse(cg, cg.kCGEventLeftMouseUp, last, left, click_state=1)

    def _display_scale(self, point: tuple[float, float] | None) -> float:
        try:
            displays = self.displays()
            if not displays:
                return 1.0
            target = point if point is not None else self.pointer()
            for display in displays:
                if display.contains(target):
                    return max(1.0, float(display.backing))
            return max(1.0, float(displays[0].backing))
        except Exception:
            return 1.0

    def scroll(self, point: tuple[float, float] | None, direction: str, pages: float, pixels: float,
               *, scale: float | None = None) -> None:
        """Wheel events where the pointer is, after moving it to ``point``: the wheel goes to the window under it."""
        cg = self._cg()
        effective_scale = (self._display_scale(point) if scale is None else float(scale)) if pixels else 1.0
        ticks, dy, dx, in_pixels = scroll_ticks(direction, pages, pixels, scale=effective_scale)
        unit = cg.kCGScrollEventUnitPixel if in_pixels else cg.kCGScrollEventUnitLine
        tag = self._event_user_data()
        self._abort.clear()
        with self._lock:
            if point is not None:
                self._mouse(cg, cg.kCGEventMouseMoved, point, cg.kCGMouseButtonLeft)
                time.sleep(0.03)
            for _ in range(ticks):
                if self._abort.is_set():
                    break
                check_cancelled()
                source = self._source(cg)
                event = cg.CGEventCreateScrollWheelEvent(source, unit, 2, dy, dx)
                tag_synthetic_event(cg, event, tag)
                self._post(cg, event)
                time.sleep(0.03)

    def press(self, chord: str, hold: float = 0.0) -> None:
        """A key chord in our spelling (``super+shift+z``) to the front application."""
        cg = self._cg()
        try:
            parsed = keymap.parse_chord(chord)
        except keymap.KeyNameError as exc:
            raise BadArgument(str(exc)) from None
        flags = parsed.flags & ~next((flag for flag, code in keymap.MODIFIER_KEYCODES.items()
                                      if code == parsed.keycode), 0)

        def key() -> None:
            self._key(cg, parsed.keycode, True, parsed.flags)
            time.sleep(max(0.012, min(hold, 10.0)))
            self._key(cg, parsed.keycode, False, parsed.flags)

        with self._lock:
            self._holding(cg, flags, key)

    def type(self, text: str) -> None:
        """Characters to the front application as typed, a newline as Return and a tab as Tab."""
        from .keyboard import UNMAPPED_KEYCODE, character_key

        cg = self._cg()
        normalized = text.replace("\r\n", "\n")
        ts_ns = time.monotonic_ns()
        prev_char = ""
        self._abort.clear()
        with self._lock:
            for index, char in enumerate(normalized):
                if self._abort.is_set():
                    break
                if index % 40 == 0:
                    check_cancelled()
                ts_ns += 4_000_000
                if char in ("\n", "\r"):
                    self._key(cg, 36, True, 0, timestamp_ns=ts_ns)
                    self._key(cg, 36, False, 0, timestamp_ns=ts_ns + 1_000_000)
                elif char == "\t":
                    self._key(cg, 48, True, 0, timestamp_ns=ts_ns)
                    self._key(cg, 48, False, 0, timestamp_ns=ts_ns + 1_000_000)
                elif char == " ":
                    if prev_char == " ":
                        ts_ns += 1_000_000_000
                        code, flags = UNMAPPED_KEYCODE, 0
                    else:
                        code, flags = 49, 0
                    self._key(cg, code, True, flags, " ", timestamp_ns=ts_ns)
                    self._key(cg, code, False, flags, " ", timestamp_ns=ts_ns + 1_000_000)
                else:
                    code, flags = character_key(char)
                    self._key(cg, code, True, flags, char, timestamp_ns=ts_ns)
                    self._key(cg, code, False, flags, char, timestamp_ns=ts_ns + 1_000_000)
                prev_char = char
                time.sleep(0.004)

    def paste(self, text: str) -> None:
        """``text`` through the clipboard and Command-V; the clipboard is restored unless the user changed it."""
        from .clipboard import _restore_pasteboard, _save_pasteboard
        appkit, _, _, _ = _frameworks()
        board = appkit.NSPasteboard.generalPasteboard()
        saved = _save_pasteboard(board)
        board.clearContents()
        board.setString_forType_(text, appkit.NSPasteboardTypeString)
        written = board.changeCount()
        try:
            self.press("super+v")
            time.sleep(0.6)
        finally:
            if board.changeCount() == written:
                _restore_pasteboard(board, saved)


_BACKEND: MacScreen | None = None
_BACKEND_LOCK = threading.Lock()


def backend() -> MacScreen:
    global _BACKEND
    with _BACKEND_LOCK:
        if _BACKEND is None:
            _BACKEND = MacScreen()
        return _BACKEND


__all__ = ["Display", "MacScreen", "OWN_PREFIX", "Owner", "backend", "hit_row", "scroll_ticks"]
