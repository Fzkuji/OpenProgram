"""The whole X11 screen of this Linux computer, operated with the real pointer and keyboard.

The ``window`` driver (:mod:`.computer`) reads one window and operates on its
elements through AT-SPI. This module is the ``screen`` route: it reads whole
X11 displays through GDK and sends real pointer and key input through
``xdotool`` (XTEST), using AT-SPI for focused password-field detection and
layout-independent text insertion.

Only native X11 sessions are supported. Under pure Wayland or XWayland
(``WAYLAND_DISPLAY`` set, with or without ``DISPLAY``), native Wayland windows
cannot be read or operated, so :meth:`LinuxScreen.support` reports the driver
unavailable and instructs the user to select an X11 session at login.

It holds no policy. The provider (``providers/screen/local.py``) asks it what
is under a point and what has keyboard focus, decides, and only then asks it
to send. Screenshots black out every window the provider hides, and fail
closed if the windows on screen cannot be listed.

The X11, GDK, AT-SPI, and D-Bus calls sit behind :class:`System`, so the
driver's own logic runs with a fake system on any host.
"""
from __future__ import annotations

from dataclasses import dataclass
import ctypes
import ctypes.util
import logging
import math
import os
import platform
import shutil
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping
import zlib

from ..cross_platform import keys as keymap
from ..cross_platform.base import BadArgument, ComputerUseError, check_cancelled
from .x11 import (
    NOTCHES_PER_PAGE,
    OWN_APPS,
    PIXELS_PER_NOTCH,
    _BUTTONS,
    _MODIFIERS,
    _SECURE,
)
from . import x11

_log = logging.getLogger(__name__)

SYSTEM = "Linux"
SELECT_ALL = "ctrl+a"
SUBMIT = "Return"
MAX_DRAG_STEPS = 48
_WHEEL_BUTTONS = {"up": 4, "down": 5, "left": 6, "right": 7}
_FOCUS_ACTIVE_BUDGET = 400
_FOCUS_FALLBACK_BUDGET = 150
_FOCUS_MAX_CHILDREN = 100
_IS_VIEWABLE = 2
_XLIB_LOCK = threading.Lock()
_XLIB: Any = None


class _XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int), ("y", ctypes.c_int), ("width", ctypes.c_int), ("height", ctypes.c_int),
        ("border_width", ctypes.c_int), ("depth", ctypes.c_int), ("visual", ctypes.c_void_p),
        ("root", ctypes.c_ulong), ("class", ctypes.c_int), ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int), ("backing_store", ctypes.c_int), ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong), ("save_under", ctypes.c_int), ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int), ("map_state", ctypes.c_int), ("all_event_masks", ctypes.c_long),
        ("your_event_mask", ctypes.c_long), ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int), ("screen", ctypes.c_void_p),
    ]


def _xlib() -> Any:
    """Load libX11 once on Linux when DISPLAY is set, with a non-fatal X error handler."""
    global _XLIB
    if sys.platform != "linux" or not os.environ.get("DISPLAY"):
        return None
    with _XLIB_LOCK:
        if _XLIB is None:
            name = ctypes.util.find_library("X11")
            if not name:
                return None
            try:
                lib = ctypes.cdll.LoadLibrary(name)
            except OSError:
                _log.debug("libX11 load failed", exc_info=True)
                return None
            lib.XOpenDisplay.restype = ctypes.c_void_p
            lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
            lib.XCloseDisplay.restype = ctypes.c_int
            lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
            lib.XDefaultRootWindow.restype = ctypes.c_ulong
            lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            lib.XInternAtom.restype = ctypes.c_ulong
            lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
            lib.XGetWindowProperty.restype = ctypes.c_int
            lib.XGetWindowProperty.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long, ctypes.c_long, ctypes.c_int,
                ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_void_p),
            ]
            lib.XFree.restype = ctypes.c_int
            lib.XFree.argtypes = [ctypes.c_void_p]
            lib.XGetWindowAttributes.restype = ctypes.c_int
            lib.XGetWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_XWindowAttributes)]
            lib.XTranslateCoordinates.restype = ctypes.c_int
            lib.XTranslateCoordinates.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_ulong),
            ]
            # A window closing between enumeration and property read must not terminate the process.
            handler = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(lambda _d, _e: 0)
            lib.XSetErrorHandler.argtypes = [ctypes.c_void_p]
            lib.XSetErrorHandler(ctypes.cast(handler, ctypes.c_void_p))
            lib._keep_handler = handler
            _XLIB = lib
        return _XLIB


def _xlib_property(lib, display, window: int, name: bytes, count: int = 4096) -> tuple[bool, int, Any, int]:
    atom = lib.XInternAtom(display, name, 0)
    if not atom:
        return False, 0, None, 0
    actual, fmt = ctypes.c_ulong(), ctypes.c_int()
    items, after, data = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_void_p()
    status = lib.XGetWindowProperty(
        display, window, atom, 0, count, 0, 0,  # AnyPropertyType
        ctypes.byref(actual), ctypes.byref(fmt),
        ctypes.byref(items), ctypes.byref(after), ctypes.byref(data),
    )
    if status != 0 or not actual.value:
        if data.value:
            lib.XFree(data)
        return False, 0, None, 0
    return True, int(items.value), data, int(fmt.value)


def _xlib_cardinals(lib, display, window: int, name: bytes) -> tuple[bool, list[int]]:
    present, count, data, fmt = _xlib_property(lib, display, window, name)
    if not present:
        return False, []
    if not data or not data.value or count <= 0:
        if data and data.value:
            lib.XFree(data)
        return True, []
    try:
        # Format-32 X11 properties are returned as C unsigned long arrays (LP64 ABI).
        values = ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong if fmt == 32 else ctypes.c_uint8))
        return True, [int(values[i]) for i in range(count)]
    finally:
        lib.XFree(data)


def _xlib_classes(lib, display, window: int) -> tuple[str, ...]:
    present, count, data, _ = _xlib_property(lib, display, window, b"WM_CLASS", 1024)
    if not present or not data or not data.value or count <= 0:
        if data and data.value:
            lib.XFree(data)
        return ()
    try:
        raw = ctypes.string_at(data, count)
        return tuple(part.decode("utf-8", "replace").lower() for part in raw.split(b"\x00") if part)
    finally:
        lib.XFree(data)


def _xlib_read_window(lib, display, root: int, xid: int) -> XTopWindow | None:
    attrs = _XWindowAttributes()
    if not lib.XGetWindowAttributes(display, xid, ctypes.byref(attrs)):
        return None
    if attrs.map_state != _IS_VIEWABLE or attrs.width <= 0 or attrs.height <= 0:
        return None
    x, y, child = ctypes.c_int(), ctypes.c_int(), ctypes.c_ulong()
    if not lib.XTranslateCoordinates(display, xid, root, 0, 0, ctypes.byref(x), ctypes.byref(y), ctypes.byref(child)):
        return None
    _, extents = _xlib_cardinals(lib, display, xid, b"_NET_FRAME_EXTENTS")
    left, right, top, bottom = (extents + [0, 0, 0, 0])[:4]
    width = int(attrs.width) + left + right
    height = int(attrs.height) + top + bottom
    if width <= 0 or height <= 0:
        return None
    _, pids = _xlib_cardinals(lib, display, xid, b"_NET_WM_PID")
    pid = pids[0] if pids else 0
    classes = _xlib_classes(lib, display, xid)
    return XTopWindow(int(xid), int(pid), (int(x.value) - left, int(y.value) - top, width, height), classes)


def _xlib_windows() -> list[XTopWindow] | None:
    """List visible top-level X11 windows bottom-to-top in-process via Xlib; None if unavailable."""
    lib = _xlib()
    if lib is None:
        return None
    with _XLIB_LOCK:
        try:
            display = lib.XOpenDisplay(None)
            if not display:
                return None
            try:
                root = lib.XDefaultRootWindow(display)
                present, stacking = _xlib_cardinals(lib, display, root, b"_NET_CLIENT_LIST_STACKING")
                if not present:
                    return None
                found: list[XTopWindow] = []
                for xid in stacking:
                    win = _xlib_read_window(lib, display, root, int(xid))
                    if win is not None:
                        found.append(win)
                return found
            finally:
                lib.XCloseDisplay(display)
        except Exception:  # noqa: BLE001 - fall back to xdotool/xprop on unexpected Xlib errors
            _log.debug("Xlib window enumeration failed; falling back to xdotool/xprop", exc_info=True)
            return None


def _xlib_inspect_ids(ids: list[str]) -> list[XTopWindow] | None:
    """Read geometry, PID, and WM_CLASS for explicit XIDs in-process via Xlib; None if unavailable."""
    lib = _xlib()
    if lib is None:
        return None
    with _XLIB_LOCK:
        try:
            display = lib.XOpenDisplay(None)
            if not display:
                return None
            try:
                root = lib.XDefaultRootWindow(display)
                found: list[XTopWindow] = []
                for raw_id in ids:
                    win = _xlib_read_window(lib, display, root, int(raw_id))
                    if win is not None:
                        found.append(win)
                return found
            finally:
                lib.XCloseDisplay(display)
        except Exception:  # noqa: BLE001 - fall back to xdotool/xprop on unexpected Xlib errors
            _log.debug("Xlib window inspection failed; falling back to xdotool/xprop", exc_info=True)
            return None


def _xlib_active_window() -> tuple[bool, tuple[int, int, tuple[str, ...]] | None]:
    """Read ``_NET_ACTIVE_WINDOW`` in-process via Xlib; returns ``(handled, result)``."""
    lib = _xlib()
    if lib is None:
        return False, None
    with _XLIB_LOCK:
        try:
            display = lib.XOpenDisplay(None)
            if not display:
                return False, None
            try:
                root = lib.XDefaultRootWindow(display)
                present, active = _xlib_cardinals(lib, display, root, b"_NET_ACTIVE_WINDOW")
                if not present:
                    return False, None
                if not active or active[0] == 0:
                    return True, None
                xid = int(active[0])
                _, pids = _xlib_cardinals(lib, display, xid, b"_NET_WM_PID")
                pid = pids[0] if pids else 0
                classes = _xlib_classes(lib, display, xid)
                return True, (xid, int(pid), classes)
            finally:
                lib.XCloseDisplay(display)
        except Exception:  # noqa: BLE001 - fall back to xdotool/xprop on unexpected Xlib errors
            _log.debug("Xlib active_window query failed; falling back to xdotool/xprop", exc_info=True)
            return False, None

_WAYLAND_ONLY_REASON = (
    "Whole-screen control on Linux requires an X11 session (Wayland is active). "
    "Select an X11 (Xorg) session at the login screen."
)
_XWAYLAND_REASON = (
    "Whole-screen control on Linux does not support XWayland because native Wayland windows "
    "cannot be read or operated. Select an X11 (Xorg) session at the login screen."
)
_NO_DISPLAY_REASON = "Whole-screen control on Linux requires an X11 session (DISPLAY is not set)."
_NO_XDOTOOL_REASON = (
    "xdotool is not installed. Install it with your package manager (for example: sudo apt install xdotool)."
)
_NO_GDK_REASON = "GDK / GTK 3 bindings are not available; install python3-gi and gir1.2-gtk-3.0."


@dataclass(frozen=True)
class Display:
    """One X11 monitor: its id, top left and size in root pixels."""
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
    """The application a point or keyboard focus belongs to."""
    pid: int
    bundle: str = ""
    name: str = ""

    @property
    def own(self) -> bool:
        """OpenProgram itself: the desktop App, worker runtime, or this process."""
        key = self.bundle.lower()
        return key in OWN_APPS or key.startswith("openprogram") or self.pid == os.getpid()

    @property
    def label(self) -> str:
        return self.name or self.bundle or f"process {self.pid}"


@dataclass(frozen=True)
class XTopWindow:
    """One visible top-level X11 window, bottom-to-top stacking order."""
    xid: int
    pid: int
    rect: tuple[int, int, int, int]   # x, y, width, height in root pixels
    classes: tuple[str, ...] = ()


def support_for(
    system: str,
    env: Mapping[str, str],
    *,
    has_xdotool: bool = True,
    has_gdk: bool = True,
) -> dict[str, Any]:
    """Whether the X11 whole-screen driver can run in this session."""
    if system != "Linux":
        return {"available": False, "reason": "the Linux screen driver runs on Linux only"}
    has_wayland = bool(str(env.get("WAYLAND_DISPLAY") or "").strip())
    has_display = bool(str(env.get("DISPLAY") or "").strip())
    if has_wayland and not has_display:
        return {"available": False, "reason": _WAYLAND_ONLY_REASON}
    if has_wayland and has_display:
        return {"available": False, "reason": _XWAYLAND_REASON}
    if str(env.get("XDG_SESSION_TYPE") or "").strip().lower() == "wayland":
        return {"available": False, "reason": _WAYLAND_ONLY_REASON}
    if not has_display:
        return {"available": False, "reason": _NO_DISPLAY_REASON}
    if not has_xdotool:
        return {"available": False, "reason": _NO_XDOTOOL_REASON}
    if not has_gdk:
        return {"available": False, "reason": _NO_GDK_REASON}
    return {"available": True, "reason": ""}


def wheel_notches(direction: str, pages: float, pixels: float, scale: float = 1.0) -> tuple[int, int]:
    """``(notches, x11_button)`` of a wheel scroll.

    ``pixels`` are pixels of the screenshot; ``scale`` is screenshot pixels per
    root pixel, so the on-screen distance is ``pixels / scale``.
    """
    if direction not in _WHEEL_BUTTONS:
        raise BadArgument(f"unknown scroll direction {direction!r}")
    if pixels:
        ratio = float(scale) if scale and float(scale) > 0 else 1.0
        notches = max(1, int(math.ceil(float(pixels) / ratio / PIXELS_PER_NOTCH)))
    else:
        notches = max(1, int(round(float(pages) * NOTCHES_PER_PAGE)))
    return notches, _WHEEL_BUTTONS[direction]


def parse_chord(key: str) -> str:
    """Convert an OpenProgram key chord spelling to an ``xdotool`` chord."""
    try:
        keymap.parse_chord(key)
    except keymap.KeyNameError as exc:
        if "modifier" in str(exc) or "malformed" in str(exc) or "non-empty" in str(exc):
            raise BadArgument(str(exc)) from exc
    raw = str(key or "").strip()
    if not raw:
        raise BadArgument("key is required")
    parts = raw.split("+")
    if raw == "+" or raw.endswith("++"):
        parts = raw[:-1].split("+")[:-1] + ["plus"]
    mods: list[str] = []
    for name in parts[:-1]:
        mapped = _MODIFIERS.get(name.strip().lower())
        if mapped is None:
            raise BadArgument(f"unknown modifier {name!r} in {key!r}")
        if mapped not in mods:
            mods.append(mapped)
    last = parts[-1].strip()
    mapped_last = {
        "enter": "Return",
        "return": "Return",
        "esc": "Escape",
        "escape": "Escape",
        "tab": "Tab",
        "backspace": "BackSpace",
        "delete": "Delete",
        "forwarddelete": "Delete",
        "pageup": "Prior",
        "pagedown": "Next",
        "page_up": "Prior",
        "page_down": "Next",
        "space": "space",
        " ": "space",
    }.get(last.lower(), _MODIFIERS.get(last.lower(), last))
    if not mapped_last:
        raise BadArgument(f"malformed key chord {key!r}")
    return "+".join([*mods, mapped_last])


def _modifier_names(modifiers: str) -> list[str]:
    names: list[str] = []
    for raw in str(modifiers or "").replace(",", "+").split("+"):
        part = raw.strip().lower()
        if not part:
            continue
        mapped = _MODIFIERS.get(part)
        if mapped is None:
            raise BadArgument(f"unknown modifier {raw.strip()!r}")
        if mapped not in names:
            names.append(mapped)
    return names


def png_encode_rgb(width: int, height: int, rgb: bytes) -> bytes:
    """Encode packed 24-bit RGB rows into a PNG without external imaging libraries."""
    stride = width * 3
    if len(rgb) < height * stride:
        raise ComputerUseError("the screen could not be encoded")
    raw = bytearray()
    for row in range(height):
        raw.append(0)
        start = row * stride
        raw += rgb[start:start + stride]

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + chunk(b"IEND", b"")
    )


class Image:
    """An RGB screenshot buffer that can black out hidden window rectangles before PNG encoding."""

    def __init__(self, width: int, height: int, rgb: bytes) -> None:
        if width <= 0 or height <= 0 or len(rgb) < width * height * 3:
            raise ComputerUseError("the screen could not be read")
        self.width, self.height = width, height
        self.pixels = bytearray(rgb[:width * height * 3])

    def blank(self, x: int, y: int, width: int, height: int) -> None:
        left, top = max(0, x), max(0, y)
        right, bottom = min(self.width, x + width), min(self.height, y + height)
        if right <= left or bottom <= top:
            return
        stride = self.width * 3
        row = bytes((right - left) * 3)
        for line in range(top, bottom):
            start = line * stride + left * 3
            self.pixels[start:start + len(row)] = row

    def png(self) -> bytes:
        return png_encode_rgb(self.width, self.height, bytes(self.pixels))


def _geometry(xid: str) -> tuple[int, int, int, int] | None:
    """``(x, y, width, height)`` of an X11 window from ``xdotool getwindowgeometry --shell``."""
    raw = x11._x("getwindowgeometry", "--shell", xid, check=False)
    values: dict[str, int] = {}
    for line in raw.splitlines():
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key in ("X", "Y", "WIDTH", "HEIGHT"):
            try:
                values[key] = int(val.strip())
            except ValueError:
                return None
    if not all(k in values for k in ("X", "Y", "WIDTH", "HEIGHT")):
        return None
    if values["WIDTH"] <= 0 or values["HEIGHT"] <= 0:
        return None
    return values["X"], values["Y"], values["WIDTH"], values["HEIGHT"]


def _pixbuf_to_rgb(pixbuf) -> bytes:
    """Extract tightly packed 24-bit RGB bytes from a ``GdkPixbuf.Pixbuf``."""
    width = int(pixbuf.get_width())
    height = int(pixbuf.get_height())
    channels = int(pixbuf.get_n_channels())
    rowstride = int(pixbuf.get_rowstride())
    data = bytes(pixbuf.get_pixels())
    out = bytearray(width * height * 3)
    for row in range(height):
        src_start = row * rowstride
        dst_start = row * width * 3
        if channels == 3:
            out[dst_start:dst_start + width * 3] = data[src_start:src_start + width * 3]
        else:
            line = data[src_start:src_start + width * channels]
            out[dst_start:dst_start + width * 3:3] = line[0::channels]
            out[dst_start + 1:dst_start + width * 3:3] = line[1::channels]
            out[dst_start + 2:dst_start + width * 3:3] = line[2::channels]
    return bytes(out)


class System:
    """The X11, GDK, AT-SPI, clipboard, and D-Bus calls; tests replace it with a fake."""

    def version(self) -> str:
        return platform.release()

    def monitors(self) -> list[tuple[int, tuple[int, int, int, int], bool]]:
        """``(monitor_id, (x, y, width, height), primary)`` in X11 root pixels."""
        Gdk, _ = x11._gdk()
        display = Gdk.Display.get_default()
        if display is None:
            raise ComputerUseError("no X11 display is open")
        found: list[tuple[int, tuple[int, int, int, int], bool]] = []
        count = int(display.get_n_monitors()) if hasattr(display, "get_n_monitors") else 0
        for idx in range(count):
            monitor = display.get_monitor(idx)
            if monitor is None:
                continue
            geo = monitor.get_geometry()
            scale = max(1, int(monitor.get_scale_factor())) if hasattr(monitor, "get_scale_factor") else 1
            width, height = int(geo.width) * scale, int(geo.height) * scale
            if width <= 0 or height <= 0:
                continue
            primary = bool(monitor.is_primary()) if hasattr(monitor, "is_primary") else (idx == 0)
            found.append((idx + 1, (int(geo.x) * scale, int(geo.y) * scale, width, height), primary))
        if not found:
            screen = display.get_default_screen()
            if screen is not None:
                width, height = int(screen.get_width()), int(screen.get_height())
                if width > 0 and height > 0:
                    found.append((1, (0, 0, width, height), True))
        return found

    def windows(self) -> list[XTopWindow]:
        """Visible top-level X11 windows in bottom-to-top stacking order."""
        fast = _xlib_windows()
        if fast is not None:
            return fast
        ids = x11._stacking()
        if not ids:
            raw = x11._x("search", "--onlyvisible", "--name", "", check=False)
            ids = [line.strip() for line in raw.splitlines() if line.strip().isdigit()]
        if ids:
            inspected = _xlib_inspect_ids(ids)
            if inspected is not None:
                return inspected
        found: list[XTopWindow] = []
        for raw_id in ids:
            rect = _geometry(raw_id)
            if rect is None:
                continue
            pid_raw = x11._x("getwindowpid", raw_id, check=False)
            pid = int(pid_raw) if pid_raw.isdigit() else 0
            classes = tuple(x11._window_classes(raw_id))
            found.append(XTopWindow(int(raw_id), pid, rect, classes))
        return found

    def active_window(self) -> tuple[int, int, tuple[str, ...]] | None:
        """``(xid, pid, classes)`` of the active X11 window, or None."""
        handled, result = _xlib_active_window()
        if handled:
            return result
        raw = x11._x("getactivewindow", check=False)
        if not raw or not raw.isdigit():
            return None
        pid_raw = x11._x("getwindowpid", raw, check=False)
        pid = int(pid_raw) if pid_raw.isdigit() else 0
        return int(raw), pid, tuple(x11._window_classes(raw))

    def proc_name(self, pid: int) -> str:
        return x11._proc_name(pid) or x11._proc_exe(pid)

    def pointer(self) -> tuple[int, int]:
        raw = x11._x("getmouselocation", "--shell")
        vals = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
        if "X" not in vals or "Y" not in vals:
            raise ComputerUseError("the pointer location could not be read")
        return int(vals["X"]), int(vals["Y"])

    def grab(self, left: int, top: int, width: int, height: int, out_width: int, out_height: int) -> Image:
        """Capture a region of the X11 root window via GDK and scale to ``out_width`` x ``out_height``."""
        Gdk, _ = x11._gdk()
        root = Gdk.get_default_root_window()
        if root is None:
            raise ComputerUseError("the X11 root window is unavailable")
        scale_factor = max(1, int(root.get_scale_factor())) if hasattr(root, "get_scale_factor") else 1
        gx = int(left // scale_factor)
        gy = int(top // scale_factor)
        gw = max(1, int(math.ceil(width / scale_factor)))
        gh = max(1, int(math.ceil(height / scale_factor)))
        pixbuf = Gdk.pixbuf_get_from_window(root, gx, gy, gw, gh)
        if pixbuf is None:
            raise ComputerUseError("GDK could not capture the X11 screen")
        if int(pixbuf.get_width()) != out_width or int(pixbuf.get_height()) != out_height:
            from gi.repository import GdkPixbuf
            pixbuf = pixbuf.scale_simple(out_width, out_height, GdkPixbuf.InterpType.BILINEAR)
            if pixbuf is None:
                raise ComputerUseError("the screenshot could not be scaled")
        return Image(out_width, out_height, _pixbuf_to_rgb(pixbuf))

    @staticmethod
    def _walk_focused(roots: list[Any], Atspi: Any, budget: int) -> tuple[Any | None, int]:
        """Depth-first search for a FOCUSED AT-SPI node across ``roots`` within a shared ``budget``."""
        seen = 0
        focused_state = Atspi.StateType.FOCUSED
        active_state = getattr(Atspi.StateType, "ACTIVE", None)
        for root in roots:
            if seen >= budget:
                break
            stack: list[tuple[Any, bool]] = [(root, True)]
            while stack and seen < budget:
                current, is_root = stack.pop()
                seen += 1
                try:
                    states = current.get_state_set()
                    if states is not None and states.contains(focused_state):
                        return current, seen
                    count = min(int(current.get_child_count()), _FOCUS_MAX_CHILDREN)
                    if is_root and active_state is not None and count > 1:
                        inactive_children: list[Any] = []
                        active_children: list[Any] = []
                        for c_idx in range(count):
                            if seen >= budget:
                                break
                            child = current.get_child_at_index(c_idx)
                            if child is None:
                                continue
                            seen += 1
                            c_states = child.get_state_set()
                            if c_states is not None and c_states.contains(focused_state):
                                return child, seen
                            if c_states is not None and c_states.contains(active_state):
                                active_children.append(child)
                            else:
                                inactive_children.append(child)
                        # LIFO: push inactive first so ACTIVE windows are searched first.
                        for child in reversed(inactive_children):
                            stack.append((child, False))
                        for child in reversed(active_children):
                            stack.append((child, False))
                    else:
                        for c_idx in range(count - 1, -1, -1):
                            child = current.get_child_at_index(c_idx)
                            if child is not None:
                                stack.append((child, False))
                except Exception:  # noqa: BLE001
                    _log.debug("AT-SPI walk step failed", exc_info=True)
        return None, seen

    def _focused_accessible(self):
        try:
            Atspi = x11._atspi()
            desktop = Atspi.get_desktop(0)
        except Exception:  # noqa: BLE001 - AT-SPI may be unavailable on minimal X11 sessions
            _log.debug("AT-SPI desktop unavailable", exc_info=True)
            return None
        if desktop is None:
            return None
        active = self.active_window()
        active_pid = active[1] if active else 0
        try:
            app_count = int(desktop.get_child_count())
        except Exception:  # noqa: BLE001
            _log.debug("AT-SPI child count failed", exc_info=True)
            return None
        active_apps: list[Any] = []
        fallback_apps: list[Any] = []
        for idx in range(app_count):
            try:
                app = desktop.get_child_at_index(idx)
                if app is None:
                    continue
                if active_pid and int(app.get_process_id()) == active_pid:
                    active_apps.append(app)
                else:
                    fallback_apps.append(app)
            except Exception:  # noqa: BLE001
                _log.debug("AT-SPI app inspection failed", exc_info=True)

        # Phase 1: check the active application first; stop immediately if focused node is found.
        if active_apps:
            found, _ = self._walk_focused(active_apps, Atspi, _FOCUS_ACTIVE_BUDGET)
            if found is not None:
                return found

        # Phase 2: tightly bounded fallback across background/multi-process apps.
        # Scan top-level windows for ACTIVE state first within the shared budget so a multi-process
        # active window is found without wasting budget on deep inactive trees.
        remaining = _FOCUS_FALLBACK_BUDGET
        focused_state = Atspi.StateType.FOCUSED
        active_state = getattr(Atspi.StateType, "ACTIVE", None)
        active_windows: list[Any] = []
        inactive_windows: list[Any] = []
        if active_state is not None:
            for app in fallback_apps:
                if remaining <= 0:
                    break
                try:
                    w_count = min(int(app.get_child_count()), _FOCUS_MAX_CHILDREN)
                except Exception:  # noqa: BLE001
                    _log.debug("AT-SPI fallback app window count failed", exc_info=True)
                    continue
                for w_idx in range(w_count):
                    if remaining <= 0:
                        break
                    try:
                        win = app.get_child_at_index(w_idx)
                        if win is None:
                            continue
                        remaining -= 1
                        w_states = win.get_state_set()
                        if w_states is not None and w_states.contains(focused_state):
                            return win
                        if w_states is not None and w_states.contains(active_state):
                            active_windows.append(win)
                        else:
                            inactive_windows.append(win)
                    except Exception:  # noqa: BLE001
                        _log.debug("AT-SPI fallback window inspection failed", exc_info=True)
            if active_windows and remaining > 0:
                found, used = self._walk_focused(active_windows, Atspi, remaining)
                remaining -= used
                if found is not None:
                    return found
            if inactive_windows and remaining > 0:
                found, _ = self._walk_focused(inactive_windows, Atspi, remaining)
                if found is not None:
                    return found
        elif fallback_apps:
            found, _ = self._walk_focused(fallback_apps, Atspi, remaining)
            if found is not None:
                return found
        return None

    def focus_is_password(self) -> bool:
        """Whether the focused AT-SPI element has the ``password text`` role."""
        acc = self._focused_accessible()
        if acc is None:
            return False
        try:
            return str(acc.get_role_name() or "").lower() == _SECURE
        except Exception:  # noqa: BLE001
            _log.debug("AT-SPI role read failed", exc_info=True)
            return False

    def insert_text(self, text: str) -> bool:
        """Insert ``text`` into the focused AT-SPI editable element (layout-independent)."""
        acc = self._focused_accessible()
        if acc is None:
            return False
        try:
            Atspi = x11._atspi()
            ifaces = set(acc.get_interfaces() or ())
            states = acc.get_state_set()
            if "EditableText" not in ifaces or states is None or not states.contains(Atspi.StateType.EDITABLE):
                return False
            if "\n" in text and not states.contains(Atspi.StateType.MULTI_LINE):
                return False
            caret = int(Atspi.Text.get_caret_offset(acc))
            if caret < 0:
                caret = int(Atspi.Text.get_character_count(acc))
            if int(Atspi.Text.get_n_selections(acc)) > 0:
                sel = Atspi.Text.get_selection(acc, 0)
                if sel is not None and sel.end_offset > sel.start_offset:
                    Atspi.EditableText.delete_text(acc, sel.start_offset, sel.end_offset)
                    caret = int(sel.start_offset)
            if not Atspi.EditableText.insert_text(acc, caret, text, len(text.encode("utf-8"))):
                return False
            Atspi.Text.set_caret_offset(acc, caret + len(text))
            return True
        except Exception:  # noqa: BLE001 - fall back to xdotool / clipboard
            _log.debug("AT-SPI insert_text failed", exc_info=True)
            return False

    def login1_locked(self) -> bool | None:
        """Read ``LockedHint`` from ``org.freedesktop.login1``; None if unreachable."""
        try:
            Gio = x11._gio()
            from gi.repository import GLib
            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            session_id = os.environ.get("XDG_SESSION_ID", "").strip()
            if session_id:
                res = bus.call_sync(
                    "org.freedesktop.login1",
                    "/org/freedesktop/login1",
                    "org.freedesktop.login1.Manager",
                    "GetSession",
                    GLib.Variant("(s)", (session_id,)),
                    None,
                    Gio.DBusCallFlags.NONE,
                    1000,
                    None,
                )
            else:
                res = bus.call_sync(
                    "org.freedesktop.login1",
                    "/org/freedesktop/login1",
                    "org.freedesktop.login1.Manager",
                    "GetSessionByPID",
                    GLib.Variant("(u)", (os.getpid(),)),
                    None,
                    Gio.DBusCallFlags.NONE,
                    1000,
                    None,
                )
            path = str(res.unpack()[0])
            prop = bus.call_sync(
                "org.freedesktop.login1",
                path,
                "org.freedesktop.DBus.Properties",
                "Get",
                GLib.Variant("(ss)", ("org.freedesktop.login1.Session", "LockedHint")),
                None,
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            return bool(prop.unpack()[0])
        except Exception:  # noqa: BLE001 - D-Bus / logind may not run (e.g. Xvfb containers)
            _log.debug("login1 LockedHint query unavailable", exc_info=True)
            return None

    def screensaver_active(self) -> bool | None:
        """Read ``GetActive`` from ``org.freedesktop.ScreenSaver``; None if unreachable."""
        try:
            Gio = x11._gio()
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            res = bus.call_sync(
                "org.freedesktop.ScreenSaver",
                "/org/freedesktop/ScreenSaver",
                "org.freedesktop.ScreenSaver",
                "GetActive",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            return bool(res.unpack()[0])
        except Exception:  # noqa: BLE001 - no screensaver daemon
            _log.debug("ScreenSaver GetActive query unavailable", exc_info=True)
            return None

    def xdotool(self, *args: Any, check: bool = True, timeout: float = 5.0) -> str:
        return x11._x(*args, check=check, timeout=timeout)

    def has_clipboard(self) -> bool:
        return bool(shutil.which("xclip") or shutil.which("xsel"))

    def clipboard_text(self) -> str | None:
        cmd = (
            ["xclip", "-selection", "clipboard", "-o"]
            if shutil.which("xclip")
            else (["xsel", "--clipboard", "--output"] if shutil.which("xsel") else None)
        )
        if cmd is None:
            return None
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
            return done.stdout if done.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            return None

    def set_clipboard(self, text: str) -> bool:
        cmd = (
            ["xclip", "-selection", "clipboard", "-i"]
            if shutil.which("xclip")
            else (["xsel", "--clipboard", "--input"] if shutil.which("xsel") else None)
        )
        if cmd is None:
            return False
        try:
            done = subprocess.run(cmd, input=text, capture_output=True, text=True, timeout=3)
            return done.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False


def is_screen_locked(login1_locked: bool | None, screensaver_active: Callable[[], bool | None]) -> bool:
    """Resolve lock state: ``login1`` first, ``ScreenSaver`` fallback, unlocked if neither responds."""
    if login1_locked is not None:
        return bool(login1_locked)
    saver = screensaver_active()
    return bool(saver) if saver is not None else False


class LinuxScreen:
    """This Linux computer's X11 displays, read whole, and its real pointer and keyboard."""

    system = SYSTEM
    select_all = SELECT_ALL
    submit = SUBMIT
    _takes_scroll_scale = True

    def __init__(self, system: Any = None) -> None:
        self._system = system if system is not None else System()
        self._lock = threading.Lock()

    # -- what it can do now ---------------------------------------------------

    @staticmethod
    def support() -> dict[str, Any]:
        if platform.system() != "Linux":
            return support_for(platform.system(), os.environ, has_xdotool=False, has_gdk=False)
        env_check = support_for("Linux", os.environ, has_xdotool=True, has_gdk=True)
        if not env_check["available"]:
            return env_check
        has_xdotool = shutil.which("xdotool") is not None
        if not has_xdotool:
            return support_for("Linux", os.environ, has_xdotool=False, has_gdk=True)
        has_gdk = True
        try:
            x11._gdk()
        except Exception:  # noqa: BLE001 - missing GI / Gdk 3.0 bindings
            _log.debug("GDK 3.0 unavailable for LinuxScreen", exc_info=True)
            has_gdk = False
        return support_for("Linux", os.environ, has_xdotool=True, has_gdk=has_gdk)

    def grants(self) -> dict[str, bool]:
        """X11 sessions require no separate OS grants."""
        return {"screen_recording": True, "accessibility": True}

    def locked(self) -> bool:
        return is_screen_locked(self._system.login1_locked(), self._system.screensaver_active)

    def version(self) -> str:
        return str(self._system.version() or "")

    # -- reading --------------------------------------------------------------

    def displays(self) -> list[Display]:
        found = []
        for mon_id, (x, y, width, height), primary in self._system.monitors():
            if width <= 0 or height <= 0:
                continue
            found.append(Display(int(mon_id), (float(x), float(y)), (float(width), float(height)), 1.0, bool(primary)))
        if not found:
            raise ComputerUseError("this computer reports no X11 monitor")
        return sorted(found, key=lambda display: not display.main)

    def _owner_from_window(self, pid: int, classes: tuple[str, ...]) -> Owner:
        bundle = next((c for c in classes if c), "") or (self._system.proc_name(pid) if pid else "")
        name = (self._system.proc_name(pid) if pid else "") or bundle
        return Owner(pid, bundle, name)

    def capture(
        self,
        display: Display,
        scale: float,
        *,
        region: tuple[float, float, float, float] | None = None,
        hidden: Callable[[Owner], bool] = lambda owner: False,
    ) -> bytes:
        """PNG of ``display`` (or ``region``) at ``scale``, blacking out windows ``hidden`` names."""
        try:
            windows = list(self._system.windows())
        except Exception as exc:  # noqa: BLE001 - fail closed if windows cannot be listed
            raise ComputerUseError(
                f"the X11 windows on screen could not be listed, so no screenshot was taken ({exc})"
            ) from None
        rx, ry, rw, rh = region if region else (0.0, 0.0, *display.size)
        left, top = int(round(display.origin[0] + rx)), int(round(display.origin[1] + ry))
        width, height = max(1, int(round(rw))), max(1, int(round(rh)))
        out_width, out_height = max(1, int(round(rw * scale))), max(1, int(round(rh * scale)))
        image = self._system.grab(left, top, width, height, out_width, out_height)
        sx, sy = out_width / width, out_height / height
        for win in windows:
            owner = self._owner_from_window(win.pid, win.classes)
            if not hidden(owner):
                continue
            wx, wy, ww, wh = win.rect
            x0, y0 = math.floor((wx - left) * sx), math.floor((wy - top) * sy)
            x1, y1 = math.ceil((wx + ww - left) * sx), math.ceil((wy + wh - top) * sy)
            image.blank(x0, y0, x1 - x0, y1 - y0)
        return image.png()

    def front(self) -> Owner | None:
        active = self._system.active_window()
        if active is None:
            return None
        _xid, pid, classes = active
        return self._owner_from_window(pid, classes)

    def owner_at(self, point: tuple[float, float]) -> Owner | None:
        px, py = float(point[0]), float(point[1])
        # Stacking order is bottom-to-top, so scan reversed (front-to-back).
        for win in reversed(self._system.windows()):
            wx, wy, ww, wh = win.rect
            if wx <= px < wx + ww and wy <= py < wy + wh:
                return self._owner_from_window(win.pid, win.classes)
        return None

    def pointer(self) -> tuple[float, float]:
        x, y = self._system.pointer()
        return float(x), float(y)

    def secure_input(self) -> bool:
        return False

    def focus_is_password(self) -> bool:
        return bool(self._system.focus_is_password())

    # -- sending --------------------------------------------------------------

    def move(self, point: tuple[float, float]) -> None:
        with self._lock:
            self._system.xdotool("mousemove", "--sync", int(round(point[0])), int(round(point[1])))
        time.sleep(0.02)

    def click(
        self,
        point: tuple[float, float],
        button: str,
        count: int,
        modifiers: str = "",
        hold: float = 0.0,
    ) -> None:
        mods = _modifier_names(modifiers)
        btn = _BUTTONS[button]
        with self._lock:
            self._system.xdotool("mousemove", "--sync", int(round(point[0])), int(round(point[1])))
            held: list[str] = []
            try:
                for mod in mods:
                    self._system.xdotool("keydown", mod)
                    held.append(mod)
                if hold > 0:
                    for idx in range(count):
                        self._system.xdotool("mousedown", btn)
                        time.sleep(hold)
                        self._system.xdotool("mouseup", btn)
                        if idx + 1 < count:
                            time.sleep(0.06)
                else:
                    self._system.xdotool("click", "--repeat", count, "--delay", 60, btn)
            finally:
                for mod in reversed(held):
                    self._system.xdotool("keyup", mod, check=False)

    def drag(self, start: tuple[float, float], end: tuple[float, float], seconds: float) -> None:
        distance = math.hypot(end[0] - start[0], end[1] - start[1])
        steps = max(2, min(MAX_DRAG_STEPS, int(distance / 12) + 1))
        with self._lock:
            self._system.xdotool("mousemove", "--sync", int(round(start[0])), int(round(start[1])))
            self._system.xdotool("mousedown", 1)
            try:
                time.sleep(0.06)
                for step in range(1, steps + 1):
                    t = step / steps
                    x = int(round(start[0] + (end[0] - start[0]) * t))
                    y = int(round(start[1] + (end[1] - start[1]) * t))
                    self._system.xdotool("mousemove", x, y)
                    time.sleep(max(0.012, seconds / steps))
            finally:
                self._system.xdotool("mouseup", 1, check=False)

    def scroll(
        self,
        point: tuple[float, float] | None,
        direction: str,
        pages: float,
        pixels: float,
        *,
        scale: float | None = None,
    ) -> None:
        notches, wheel = wheel_notches(direction, pages, pixels, scale or 1.0)
        with self._lock:
            if point is not None:
                self._system.xdotool("mousemove", "--sync", int(round(point[0])), int(round(point[1])))
                time.sleep(0.02)
            for _ in range(notches):
                check_cancelled()
                self._system.xdotool("click", wheel)
                time.sleep(0.02)

    def press(self, chord: str, hold: float = 0.0) -> None:
        mapped = parse_chord(chord)
        with self._lock:
            if hold > 0:
                self._system.xdotool("keydown", mapped)
                try:
                    time.sleep(min(hold, 10.0))
                finally:
                    self._system.xdotool("keyup", mapped, check=False)
            else:
                self._system.xdotool("key", "--clearmodifiers", mapped)

    def type(self, text: str) -> None:
        """Insert text into the focused field without depending on keyboard layout for non-ASCII/CJK text."""
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if self._system.insert_text(normalized):
            return
        # Non-ASCII / CJK input must not depend on the active X11 keyboard layout.
        if not normalized.isascii() and self._system.has_clipboard():
            self.paste(normalized)
            return
        lines = normalized.split("\n")
        with self._lock:
            for idx, line in enumerate(lines):
                check_cancelled()
                segments = line.split("\t")
                for seg_idx, segment in enumerate(segments):
                    if segment:
                        self._system.xdotool("type", "--clearmodifiers", "--delay", 8, "--", segment, timeout=60)
                    if seg_idx + 1 < len(segments):
                        self._system.xdotool("key", "Tab")
                if idx + 1 < len(lines):
                    self._system.xdotool("key", "Return")

    def paste(self, text: str) -> None:
        """Paste ``text`` via the X11 clipboard and Ctrl+V, restoring the clipboard if unchanged."""
        if not self._system.has_clipboard():
            if self._system.insert_text(text):
                return
            raise ComputerUseError(
                "Clipboard paste on Linux requires xclip or xsel (for example: sudo apt install xclip)."
            )
        saved = self._system.clipboard_text()
        if not self._system.set_clipboard(text):
            raise ComputerUseError("the X11 clipboard could not be written")
        try:
            self.press("ctrl+v")
            time.sleep(0.3)
        finally:
            if saved is not None and self._system.clipboard_text() == text:
                self._system.set_clipboard(saved)


_BACKEND: LinuxScreen | None = None
_BACKEND_LOCK = threading.Lock()


def backend() -> LinuxScreen:
    global _BACKEND
    with _BACKEND_LOCK:
        if _BACKEND is None:
            _BACKEND = LinuxScreen()
        return _BACKEND


__all__ = [
    "Display",
    "Image",
    "LinuxScreen",
    "Owner",
    "System",
    "XTopWindow",
    "backend",
    "is_screen_locked",
    "parse_chord",
    "png_encode_rgb",
    "support_for",
    "wheel_notches",
]
