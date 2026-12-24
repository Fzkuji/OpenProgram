"""The whole virtual desktop of this Windows computer, operated with the real pointer and keyboard.

The ``window`` driver (:mod:`.computer`) reads one window and posts its
input to that window, so the user keeps the pointer and the front window.
This module is the ``screen`` route: it reads whole displays with GDI and
sends input with ``SendInput``, the call the hardware's own events share.
The real pointer moves, a click goes to whatever lies under it, keys go to
the foreground window, and system shortcuts work.

It holds no policy. The provider (``providers/screen/local.py``) asks it
what is under a point and what has keyboard focus, decides, and only then
asks it to send. It keeps two rules of its own because only it can see
them: input aimed at a window that runs with higher privileges than this
process is refused before anything is sent (Windows would drop it without
an error), and a screenshot never shows the applications the provider
names: their windows are painted black, and a screenshot is not taken
when the windows on screen cannot be listed.

Every coordinate is a physical pixel of the virtual desktop: ``win32``
makes the process per-monitor DPI aware, so a display at 150% reports its
real pixels, and a display left of or above the primary one has negative
coordinates. Every event carries ``INPUT_TAG`` in ``dwExtraInfo``.

The Win32 calls sit behind :class:`System`, so the driver's own logic runs
with a fake system on any host.
"""
from __future__ import annotations

from dataclasses import dataclass
import ctypes
import logging
import math
import os
from pathlib import PureWindowsPath
import platform
import re
import sys
import threading
import time
from typing import Any, Callable, Iterable

from ..cross_platform.base import BadArgument, ComputerUseError, NotDispatched, check_cancelled
from ..cross_platform.protected_bundles import WINDOWS_CREDENTIAL_PROGRAMS
from .send_input import INPUT_TAG

_log = logging.getLogger(__name__)

SYSTEM = "Windows"
# Keys that select everything in the focused field, and that submit it.
SELECT_ALL = "ctrl+a"
SUBMIT = "Return"
# Windows 10 version 2004: the first build with WDA_EXCLUDEFROMCAPTURE.
MIN_BUILD = 19041
# OpenProgram's executables (the App, the worker's runtime) start with this name.
OWN_PREFIX = "openprogram"
MAX_DRAG_STEPS = 48
WHEEL_DELTA = 120
NOTCHES_PER_PAGE = 5
PIXELS_PER_NOTCH = 40
WDA_EXCLUDEFROMCAPTURE = 0x11

# SendInput mouse flags.
MOUSE_MOVE, MOUSE_ABSOLUTE, MOUSE_VIRTUALDESK = 0x0001, 0x8000, 0x4000
MOUSE_WHEEL, MOUSE_HWHEEL = 0x0800, 0x1000
BUTTON_FLAGS = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}
VK_RETURN, VK_TAB, VK_CONTROL = 0x0D, 0x09, 0x11

_UAC = ("The screen is held by Windows: a User Account Control prompt is on the secure desktop, where no "
        "application can read or operate. Ask the user to answer it.")


@dataclass(frozen=True)
class Display:
    """One monitor: its id, its top left and size in physical pixels of the virtual desktop."""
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
    """The application a point or the keyboard focus belongs to: its process, its executable name, its name and
    application id in the Start menu, and the DLL whose window it shows when it is rundll32."""
    pid: int
    bundle: str = ""
    name: str = ""
    app_id: str = ""
    dll: str = ""

    @property
    def own(self) -> bool:
        """OpenProgram itself: the App, the worker's runtime, or this process."""
        return self.bundle.lower().startswith(OWN_PREFIX) or self.pid == os.getpid()

    @property
    def credential(self) -> bool:
        """A Windows sign-in or credential window, refused in every permission mode."""
        return bool({self.bundle.lower(), self.name.lower(), self.dll.lower()} & WINDOWS_CREDENTIAL_PROGRAMS)

    @property
    def label(self) -> str:
        return self.name or self.bundle or f"process {self.pid}"


@dataclass(frozen=True)
class TopWindow:
    """A visible top-level window, as the screenshot sees it."""
    hwnd: int
    pid: int
    rect: tuple[int, int, int, int]   # left, top, width, height
    click_through: bool = False       # WS_EX_TRANSPARENT: an overlay that takes no input
    cloaked: bool = False             # DWM keeps it off screen
    excluded: bool = False            # WDA_EXCLUDEFROMCAPTURE: no capture shows it, what lies beneath shows instead


def support_for(system: str, build: int, uia: dict[str, Any] | None = None) -> dict[str, Any]:
    """Whether the whole screen can run, from the platform, the Windows build and UI Automation's answer."""
    if system != "win32":
        return {"available": False, "reason": "the Windows screen driver runs on Windows only"}
    if build < MIN_BUILD:
        return {"available": False, "reason": f"the whole screen needs Windows 10 version 2004 (build {MIN_BUILD}) "
                                              f"or later; this computer runs build {build}"}
    if uia is not None and not uia.get("available", False):
        return {"available": False, "reason": str(uia.get("reason") or "UI Automation is not available")}
    return {"available": True, "reason": ""}


def normalized(point: tuple[float, float], desk: tuple[int, int, int, int]) -> tuple[int, int]:
    """A point of the virtual desktop in SendInput's 0..65535 units across the whole virtual desktop."""
    left, top, width, height = desk
    nx = (float(point[0]) - left) * 65535.0 / max(1, width - 1)
    ny = (float(point[1]) - top) * 65535.0 / max(1, height - 1)
    return int(round(min(65535.0, max(0.0, nx)))), int(round(min(65535.0, max(0.0, ny))))


def wheel_notches(direction: str, pages: float, pixels: float, scale: float = 1.0) -> tuple[int, int, bool]:
    """``(notches, delta, horizontal)`` of a wheel scroll; a positive delta moves up or to the right.

    ``pixels`` are pixels of the screenshot; ``scale`` is screenshot pixels per
    physical pixel, so the distance on screen is ``pixels / scale``.
    """
    if pixels:
        ratio = float(scale) if scale and float(scale) > 0 else 1.0
        notches = max(1, int(math.ceil(float(pixels) / ratio / PIXELS_PER_NOTCH)))
    else:
        notches = max(1, int(round(float(pages) * NOTCHES_PER_PAGE)))
    delta = WHEEL_DELTA if direction in ("up", "right") else -WHEEL_DELTA
    return notches, delta, direction in ("left", "right")


def _modifier_keys(modifiers: str) -> list[int]:
    from .win32 import VK_MODIFIERS
    names = [part.strip().lower() for part in str(modifiers or "").replace(",", "+").split("+") if part.strip()]
    unknown = [name for name in names if name not in VK_MODIFIERS]
    if unknown:
        raise BadArgument(f"unknown modifier {unknown[0]!r}")
    keys: list[int] = []
    for name in names:
        if VK_MODIFIERS[name] not in keys:
            keys.append(VK_MODIFIERS[name])
    return keys


def _monitor_number(device: str, fallback: int) -> int:
    found = re.search(r"(\d+)\s*$", str(device or ""))
    return int(found.group(1)) if found else fallback


class Image:
    """A screenshot's top-down BGRA pixels, which can have rectangles blacked out before it is encoded."""

    def __init__(self, width: int, height: int, bgra: bytes) -> None:
        if len(bgra) < width * height * 4:
            raise ComputerUseError("the screen could not be read")
        self.width, self.height = width, height
        self.pixels = bytearray(bgra[:width * height * 4])

    def blank(self, x: int, y: int, width: int, height: int) -> None:
        left, top = max(0, x), max(0, y)
        right, bottom = min(self.width, x + width), min(self.height, y + height)
        if right <= left or bottom <= top:
            return
        stride, row = self.width * 4, bytes((right - left) * 4)
        for line in range(top, bottom):
            start = line * stride + left * 4
            self.pixels[start:start + len(row)] = row

    def png(self) -> bytes:
        from .formats import png_encode
        return png_encode(self.width, self.height, bytes(self.pixels))

    def jpeg(self, quality: int = 80) -> bytes:
        import io
        from PIL import Image as Pillow
        out = io.BytesIO()
        Pillow.frombuffer("RGB", (self.width, self.height), bytes(self.pixels), "raw", "BGRX", 0, 1).save(
            out, "JPEG", quality=quality)
        return out.getvalue()


class System:
    """The Win32 calls the driver makes; tests replace it with a fake.

    ``input_tag`` is what every event sent through it carries in ``dwExtraInfo``.
    """

    def __init__(self, input_tag: int = INPUT_TAG) -> None:
        self.input_tag = int(input_tag)
        self._dlls: dict[str, Any] = {}
        self._dll_lock = threading.Lock()
        self._automation: Any = None
        self._automation_lock = threading.Lock()

    # Separate library objects, so the argument types set here never change another module's calls.
    def _dll(self, name: str):
        with self._dll_lock:
            if not self._dlls:
                from ctypes import wintypes
                from . import win32
                win32._user32()  # makes the process per-monitor DPI aware
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
                handle, pointer = ctypes.c_void_p, ctypes.c_void_p
                for dll, function, restype, argtypes in (
                    (user32, "GetSystemMetrics", ctypes.c_int, [ctypes.c_int]),
                    (user32, "EnumDisplayMonitors", wintypes.BOOL, [handle, pointer, pointer, wintypes.LPARAM]),
                    (user32, "GetMonitorInfoW", wintypes.BOOL, [handle, pointer]),
                    (user32, "WindowFromPoint", handle, [wintypes.POINT]),
                    (user32, "GetAncestor", handle, [handle, ctypes.c_uint]),
                    (user32, "GetForegroundWindow", handle, []),
                    (user32, "GetCursorPos", wintypes.BOOL, [pointer]),
                    (user32, "SendInput", ctypes.c_uint, [ctypes.c_uint, pointer, ctypes.c_int]),
                    (user32, "VkKeyScanW", ctypes.c_short, [ctypes.c_wchar]),
                    (user32, "EnumWindows", wintypes.BOOL, [pointer, wintypes.LPARAM]),
                    (user32, "IsWindowVisible", wintypes.BOOL, [handle]),
                    (user32, "IsIconic", wintypes.BOOL, [handle]),
                    (user32, "GetWindowLongW", ctypes.c_long, [handle, ctypes.c_int]),
                    (user32, "GetWindowRect", wintypes.BOOL, [handle, pointer]),
                    (user32, "SetWindowDisplayAffinity", wintypes.BOOL, [handle, wintypes.DWORD]),
                    (user32, "GetWindowDisplayAffinity", wintypes.BOOL, [handle, pointer]),
                    (user32, "GetDC", handle, [handle]),
                    (user32, "ReleaseDC", ctypes.c_int, [handle, handle]),
                    (gdi32, "CreateCompatibleDC", handle, [handle]),
                    (gdi32, "CreateCompatibleBitmap", handle, [handle, ctypes.c_int, ctypes.c_int]),
                    (gdi32, "SelectObject", handle, [handle, handle]),
                    (gdi32, "DeleteObject", wintypes.BOOL, [handle]),
                    (gdi32, "DeleteDC", wintypes.BOOL, [handle]),
                    (gdi32, "SetStretchBltMode", ctypes.c_int, [handle, ctypes.c_int]),
                    (gdi32, "BitBlt", wintypes.BOOL, [handle, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                                      ctypes.c_int, handle, ctypes.c_int, ctypes.c_int,
                                                      wintypes.DWORD]),
                    (gdi32, "StretchBlt", wintypes.BOOL, [handle, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                                          ctypes.c_int, handle, ctypes.c_int, ctypes.c_int,
                                                          ctypes.c_int, ctypes.c_int, wintypes.DWORD]),
                    (gdi32, "GetDIBits", ctypes.c_int, [handle, handle, ctypes.c_uint, ctypes.c_uint, pointer,
                                                        pointer, ctypes.c_uint]),
                    (kernel32, "CloseHandle", wintypes.BOOL, [handle]),
                    (kernel32, "CreateToolhelp32Snapshot", handle, [wintypes.DWORD, wintypes.DWORD]),
                    (kernel32, "Process32FirstW", wintypes.BOOL, [handle, pointer]),
                    (kernel32, "Process32NextW", wintypes.BOOL, [handle, pointer]),
                    (dwmapi, "DwmGetWindowAttribute", ctypes.c_long, [handle, wintypes.DWORD, pointer,
                                                                      wintypes.DWORD]),
                ):
                    proc = getattr(dll, function)
                    proc.restype, proc.argtypes = restype, argtypes
                self._dlls.update(user32=user32, gdi32=gdi32, kernel32=kernel32, dwmapi=dwmapi)
            return self._dlls[name]

    # -- the computer -----------------------------------------------------------

    def build(self) -> int:
        return int(sys.getwindowsversion().build) if sys.platform == "win32" else 0

    def version(self) -> str:
        return platform.version()

    def uia_support(self) -> dict[str, Any]:
        from . import win32
        return win32.support()

    def desktop_available(self) -> bool:
        """Whether this session has the input desktop (the check the system-access report makes)."""
        from openprogram.host import system_access
        return system_access._windows_desktop_status()[0] != "unavailable"

    def uac_prompt(self) -> bool:
        """Whether the User Account Control prompt (consent.exe) is running."""
        from ctypes import wintypes

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]

        kernel32 = self._dll("kernel32")
        snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
        if not snapshot or snapshot == ctypes.c_void_p(-1).value:
            return False
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            more = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
            while more:
                if entry.szExeFile.lower() == "consent.exe":
                    return True
                more = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
            return False
        finally:
            kernel32.CloseHandle(snapshot)

    def virtual_screen(self) -> tuple[int, int, int, int]:
        user32 = self._dll("user32")
        return (int(user32.GetSystemMetrics(76)), int(user32.GetSystemMetrics(77)),
                int(user32.GetSystemMetrics(78)), int(user32.GetSystemMetrics(79)))

    def monitors(self) -> list[tuple[str, tuple[int, int, int, int], bool]]:
        """``(device name, (left, top, width, height), primary)`` of each monitor, in physical pixels."""
        from ctypes import wintypes
        user32 = self._dll("user32")

        class MONITORINFOEXW(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                        ("dwFlags", wintypes.DWORD), ("szDevice", ctypes.c_wchar * 32)]

        found: list[tuple[str, tuple[int, int, int, int], bool]] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.LPARAM)
        def visit(monitor, _dc, _rect, _data):
            info = MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(info)
            if user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                rect = info.rcMonitor
                found.append((info.szDevice, (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top),
                              bool(info.dwFlags & 0x1)))
            return True

        if not user32.EnumDisplayMonitors(None, None, visit, 0):
            raise ComputerUseError("the monitors could not be listed")
        return found

    def cursor(self) -> tuple[int, int]:
        from ctypes import wintypes
        point = wintypes.POINT()
        self._dll("user32").GetCursorPos(ctypes.byref(point))
        return point.x, point.y

    def root_at(self, point: tuple[float, float]) -> int:
        """The top-level window that takes a click at ``point``; click-through overlays are passed over."""
        from ctypes import wintypes
        user32 = self._dll("user32")
        hwnd = user32.WindowFromPoint(wintypes.POINT(int(round(point[0])), int(round(point[1]))))
        return int(user32.GetAncestor(hwnd, 2) or 0) if hwnd else 0  # GA_ROOT

    def described(self, hwnd: int) -> tuple[str, str, bool]:
        """``(window class, title, tool window)`` of a top-level window; a dialog has its owner's title without one."""
        from . import win32
        user32 = win32._user32()
        title = win32._text(hwnd) or win32._text(user32.GetWindow(hwnd, 4) or 0)  # GW_OWNER
        return win32._class(hwnd), title, bool(user32.GetWindowLongW(hwnd, -20) & 0x80)  # WS_EX_TOOLWINDOW

    def bring_forward(self, hwnd: int) -> None:
        from openprogram.host._platform import front
        from .send_input import _Forward
        with front.forward():
            _Forward.restore(hwnd)

    def foreground(self) -> int:
        return int(self._dll("user32").GetForegroundWindow() or 0)

    def window_pid(self, hwnd: int) -> int:
        from . import win32
        return int(win32._window_pid(hwnd))

    def exe(self, pid: int) -> str:
        from . import win32
        return win32._exe(pid)

    def start_menu_app(self, pid: int, exe: str) -> tuple[str, str]:
        """The name and application id a process has in the Start menu; its program's name and "" without one."""
        from . import start_menu, win32
        row = start_menu.entry_of(start_menu.entries(), pid, exe) or {}
        return row.get("name") or win32._program(pid, exe), row.get("app_id", "")

    def integrity(self, pid: int) -> int | None:
        """The mandatory integrity level of a process (0x2000 medium, 0x3000 high); None when it cannot be read."""
        from .delivery import integrity
        return integrity(pid)

    def windows(self) -> list[TopWindow]:
        """The visible top-level windows, front to back."""
        from ctypes import wintypes
        user32, dwmapi = self._dll("user32"), self._dll("dwmapi")
        found: list[TopWindow] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.c_void_p, wintypes.LPARAM)
        def visit(hwnd, _data):
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return True
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)) or rect.right <= rect.left or rect.bottom <= rect.top:
                return True
            cloaked = wintypes.DWORD()
            dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))  # DWMWA_CLOAKED
            style = int(user32.GetWindowLongW(hwnd, -20))  # GWL_EXSTYLE
            affinity = wintypes.DWORD()
            user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(affinity))
            found.append(TopWindow(int(hwnd), self.window_pid(int(hwnd)),
                                   (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top),
                                   bool(style & 0x20), bool(cloaked.value),
                                   affinity.value == WDA_EXCLUDEFROMCAPTURE))
            return True

        if not user32.EnumWindows(visit, 0):
            raise ComputerUseError("the windows on screen could not be listed")
        return found

    def exclude_from_capture(self, hwnd: int) -> bool:
        """Keep one of this process's windows out of every capture (WDA_EXCLUDEFROMCAPTURE)."""
        return bool(self._dll("user32").SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))

    def grab(self, left: int, top: int, width: int, height: int, out_width: int, out_height: int) -> Image:
        """A region of the virtual desktop, scaled to ``out_width`` x ``out_height``, layered windows included."""
        from ctypes import wintypes
        user32, gdi32 = self._dll("user32"), self._dll("gdi32")

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                        ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                        ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                        ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                        ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

        screen = user32.GetDC(None)
        if not screen:
            raise ComputerUseError("the screen could not be read")
        out_dc = gdi32.CreateCompatibleDC(screen)
        bitmap = gdi32.CreateCompatibleBitmap(screen, out_width, out_height)
        previous = gdi32.SelectObject(out_dc, bitmap)
        try:
            # SRCCOPY | CAPTUREBLT: layered windows are part of the picture.
            if out_width == width and out_height == height:
                ok = gdi32.BitBlt(out_dc, 0, 0, width, height, screen, left, top, 0x40CC0020)
            else:
                gdi32.SetStretchBltMode(out_dc, 4)  # HALFTONE
                ok = gdi32.StretchBlt(out_dc, 0, 0, out_width, out_height, screen, left, top, width, height,
                                      0x40CC0020)
            if not ok:
                raise ComputerUseError("the screen could not be read")
            gdi32.SelectObject(out_dc, previous)  # GetDIBits reads a bitmap no DC holds
            header = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), out_width, -out_height, 1, 32, 0, 0, 0, 0, 0, 0)
            pixels = ctypes.create_string_buffer(out_width * out_height * 4)
            if not gdi32.GetDIBits(screen, bitmap, 0, out_height, pixels, ctypes.byref(header), 0):
                raise ComputerUseError("the screen could not be read")
            return Image(out_width, out_height, pixels.raw)
        finally:
            gdi32.DeleteObject(bitmap)
            gdi32.DeleteDC(out_dc)
            user32.ReleaseDC(None, screen)

    def _get_automation(self):
        with self._automation_lock:
            if self._automation is None:
                from .automation import Automation
                self._automation = Automation()
            return self._automation

    def _reset_automation(self, failed: Any) -> None:
        with self._automation_lock:
            if self._automation is failed:
                self._automation = None

    def focus_is_password(self) -> bool:
        """Whether the element with keyboard focus is a password field (UI Automation's CurrentIsPassword)."""
        for attempt in range(2):
            reader = self._get_automation()
            try:
                element = reader._focused(None)
                return bool(element is not None and reader._safe(lambda el=element: el.CurrentIsPassword, False))
            except Exception:  # noqa: BLE001 - COM / UIA error: reset cached instance and retry once
                _log.debug("UI Automation focus_is_password failed on attempt %d", attempt + 1, exc_info=True)
                self._reset_automation(reader)
        return False

    def vk_scan(self, char: str) -> int:
        return int(self._dll("user32").VkKeyScanW(char))

    def send(self, events: list[tuple]) -> None:
        """Send events in one ``SendInput`` call, each tagged with ``input_tag``.

        ``("mouse", flags, dx, dy, data)`` and ``("key", vk, up)`` or ``("unicode", unit, up)``.
        """
        from . import send_input
        from .send_input import _INPUT
        from .win32 import _EXTENDED_VKS
        send_input.last_sent = time.monotonic()
        inputs = []
        for event in events:
            if event[0] == "mouse":
                item = _INPUT(type=0)
                _, flags, dx, dy, data = event
                item.mi.dx, item.mi.dy, item.mi.mouseData, item.mi.dwFlags = dx, dy, data & 0xFFFFFFFF, flags
                item.mi.dwExtraInfo = self.input_tag
            else:
                item = _INPUT(type=1)
                kind, code, up = event
                if kind == "unicode":
                    item.ki.wScan, item.ki.dwFlags = code, 0x4 | (0x2 if up else 0)  # KEYEVENTF_UNICODE
                else:
                    item.ki.wVk = code
                    item.ki.dwFlags = (0x2 if up else 0) | (0x1 if code in _EXTENDED_VKS else 0)
                item.ki.dwExtraInfo = self.input_tag
            inputs.append(item)
        if not inputs:
            return
        array = (_INPUT * len(inputs))(*inputs)
        from ..cross_platform import held_input
        from .delivery import check_accepted
        user32 = self._dll("user32")
        with held_input.sending((change for item in inputs for change in send_input.held_changes(item)), through=user32):
            sent = int(user32.SendInput(len(inputs), array, ctypes.sizeof(_INPUT)))
            send_input.last_sent = time.monotonic()
            check_accepted(sent, len(inputs))

    def clipboard_text(self) -> str | None:
        from .clipboard import _clipboard_text
        return _clipboard_text()

    def set_clipboard(self, text: str) -> None:
        from .clipboard import _set_clipboard
        _set_clipboard(text, None)


class WindowsScreen:
    """This computer's monitors, read whole, and its real pointer and keyboard."""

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
        if sys.platform != "win32":
            return support_for(sys.platform, 0)
        system = System()
        state = support_for(sys.platform, system.build())
        if not state["available"]:
            return state
        return support_for(sys.platform, system.build(), system.uia_support())

    def grants(self) -> dict[str, bool]:
        """Windows has no separate Screen Recording or Accessibility OS grants to request."""
        return {"screen_recording": True, "accessibility": True}

    def locked(self) -> bool:
        """Whether the screen is locked: the input desktop is gone and no UAC prompt holds it."""
        return not self._system.desktop_available() and not self._system.uac_prompt()

    def busy(self) -> str:
        """Why the system holds the screen while it is not locked (a UAC prompt), or ""."""
        if not self._system.desktop_available() and self._system.uac_prompt():
            return _UAC
        return ""

    def version(self) -> str:
        return self._system.version()

    # -- reading --------------------------------------------------------------

    def displays(self) -> list[Display]:
        """The monitors in physical pixels, the primary one first."""
        found = []
        for number, (device, (left, top, width, height), primary) in enumerate(self._system.monitors(), 1):
            if width <= 0 or height <= 0:
                continue
            found.append(Display(_monitor_number(device, number), (float(left), float(top)),
                                 (float(width), float(height)), 1.0, bool(primary)))
        if not found:
            raise ComputerUseError("this computer reports no monitor")
        return sorted(found, key=lambda display: not display.main)

    def _owner(self, pid: int, known: dict[int, Owner] | None = None) -> Owner:
        if known is not None and pid in known:
            return known[pid]
        from . import win32
        exe = self._system.exe(pid) or ""
        stem = PureWindowsPath(exe).stem
        name, app_id = self._system.start_menu_app(pid, exe)
        dll = win32._program(pid, exe) if stem.lower() == "rundll32" else ""
        owner = Owner(pid, stem, name or stem, app_id, dll)
        if known is not None:
            known[pid] = owner
        return owner

    def _exclude_own(self, windows: Iterable[TopWindow]) -> set[int]:
        own = os.getpid()
        excluded: set[int] = set()
        for window in windows:
            if window.pid == own:
                try:
                    if self._system.exclude_from_capture(window.hwnd):
                        excluded.add(window.hwnd)
                except Exception:  # noqa: BLE001 - the window is painted black below in any case
                    _log.debug("SetWindowDisplayAffinity failed for hwnd %s", window.hwnd, exc_info=True)
        return excluded

    def capture(self, display: Display, scale: float, *, region: tuple[float, float, float, float] | None = None,
                hidden: Callable[[Owner], bool] = lambda owner: False) -> bytes:
        """PNG of ``display`` (or of ``region``, display-relative pixels) at ``scale`` screenshot pixels per pixel.

        The windows of the applications ``hidden`` names are painted black.
        When the windows on screen cannot be listed, no screenshot is taken.
        """
        return self.picture(display, scale, region=region, hidden=hidden).png()

    def picture(self, display: Display, scale: float, *, region: tuple[float, float, float, float] | None = None,
                hidden: Callable[[Owner], bool] = lambda owner: False, overlays: bool = False) -> Image:
        """The pixels :meth:`capture` encodes, with the hidden applications already painted black.

        ``overlays`` leaves OpenProgram's own click-through windows as they
        are. They cover a whole display with a border and hints, so painting
        one black, where Windows did not take it out of the capture, would
        leave nothing to see.
        """
        try:
            windows = list(self._system.windows())
        except Exception as exc:  # noqa: BLE001 - without the list, nothing can be left out
            raise ComputerUseError(f"the windows on screen could not be listed, so no screenshot was taken ({exc})"
                                   ) from None
        excluded = self._exclude_own(windows)
        rx, ry, rw, rh = region if region else (0.0, 0.0, *display.size)
        left, top = int(round(display.origin[0] + rx)), int(round(display.origin[1] + ry))
        width, height = max(1, int(round(rw))), max(1, int(round(rh)))
        out_width, out_height = max(1, int(round(rw * scale))), max(1, int(round(rh * scale)))
        image = self._system.grab(left, top, width, height, out_width, out_height)
        sx, sy = out_width / width, out_height / height
        owners: dict[int, Owner] = {}
        for window in windows:
            # A window no capture shows left nothing to paint over: what lies beneath it is in the picture.
            if window.cloaked or window.excluded or not hidden(self._owner(window.pid, owners)):
                continue
            # Only skip painting an own click-through overlay when Windows already excluded it from capture.
            if window.click_through and (window.hwnd in excluded
                                         or overlays and self._owner(window.pid, owners).own):
                continue
            wx, wy, ww, wh = window.rect
            # Rounded outwards: a hidden window is never left with an uncovered edge.
            x0, y0 = math.floor((wx - left) * sx), math.floor((wy - top) * sy)
            x1, y1 = math.ceil((wx + ww - left) * sx), math.ceil((wy + wh - top) * sy)
            image.blank(x0, y0, x1 - x0, y1 - y0)
        return image

    def front_window(self) -> int:
        """The window that has the keyboard; 0 while none does."""
        return self._system.foreground()

    def window_at(self, point: tuple[float, float]) -> int:
        """The top-level window that takes a click at ``point``; 0 for none."""
        return self._system.root_at(point)

    def owner_of(self, hwnd: int) -> Owner:
        return self._owner(self._system.window_pid(hwnd))

    def shown_windows(self) -> list[TopWindow]:
        """The windows on screen that take input, front to back."""
        return [window for window in self._system.windows() if not window.cloaked and not window.click_through]

    def described(self, hwnd: int) -> tuple[str, str, bool]:
        """``(window class, title, tool window)`` of a window."""
        return self._system.described(hwnd)

    def bring_forward(self, hwnd: int) -> None:
        """Give a window the keyboard."""
        self._system.bring_forward(hwnd)

    def elevated(self, owner: Owner) -> bool:
        """Whether an application runs with higher privileges than OpenProgram, so Windows drops input to it."""
        try:
            self._check_privilege(owner.pid, owner.label)
        except NotDispatched:
            return True
        return False

    def front(self) -> Owner | None:
        """The application whose window has the keyboard."""
        hwnd = self._system.foreground()
        return self._owner(self._system.window_pid(hwnd)) if hwnd else None

    def owner_at(self, point: tuple[float, float]) -> Owner | None:
        """The application whose window takes a click at ``point``."""
        hwnd = self._system.root_at(point)
        return self._owner(self._system.window_pid(hwnd)) if hwnd else None

    def secure_input(self) -> bool:
        """Windows has no secure keyboard entry; a password field is found through UI Automation instead."""
        return False

    def focus_is_password(self) -> bool:
        return bool(self._system.focus_is_password())

    def pointer(self) -> tuple[float, float]:
        x, y = self._system.cursor()
        return float(x), float(y)

    # -- before sending -------------------------------------------------------

    def _check_privilege(self, pid: int, label: str) -> None:
        """Refuse input to a process with higher integrity than this one: Windows would drop it silently."""
        from .delivery import refuse_higher_privilege
        refuse_higher_privilege(pid, label, self._system.integrity)

    def _check_point(self, point: tuple[float, float]) -> None:
        hwnd = self._system.root_at(point)
        if hwnd:
            owner = self._owner(self._system.window_pid(hwnd))
            self._check_privilege(owner.pid, owner.label)

    def _check_front(self) -> None:
        owner = self.front()
        if owner is not None:
            self._check_privilege(owner.pid, owner.label)

    # -- sending --------------------------------------------------------------

    def _move_event(self, point: tuple[float, float]) -> tuple:
        dx, dy = normalized(point, self._system.virtual_screen())
        return ("mouse", MOUSE_MOVE | MOUSE_ABSOLUTE | MOUSE_VIRTUALDESK, dx, dy, 0)

    def move(self, point: tuple[float, float]) -> None:
        self._check_point(point)
        with self._lock:
            self._system.send([self._move_event(point)])
        time.sleep(0.02)

    def click(self, point: tuple[float, float], button: str, count: int, modifiers: str = "",
              hold: float = 0.0) -> None:
        keys = _modifier_keys(modifiers)
        down, up = BUTTON_FLAGS[button]
        self._check_point(point)
        with self._lock:
            self._system.send([self._move_event(point)])
            time.sleep(0.03)
            held: list[int] = []
            try:
                for key in keys:
                    self._system.send([("key", key, False)])
                    held.append(key)
                for click in range(1, count + 1):
                    self._system.send([("mouse", down, 0, 0, 0)])
                    time.sleep(max(0.03, hold))
                    self._system.send([("mouse", up, 0, 0, 0)])
                    if click < count:
                        time.sleep(0.06)
            finally:
                for key in reversed(held):
                    self._system.send([("key", key, True)])

    def drag(self, start: tuple[float, float], end: tuple[float, float], seconds: float) -> None:
        self._check_point(start)
        self._check_point(end)
        down, up = BUTTON_FLAGS["left"]
        distance = math.hypot(end[0] - start[0], end[1] - start[1])
        steps = max(2, min(MAX_DRAG_STEPS, int(distance / 12) + 1))
        with self._lock:
            self._system.send([self._move_event(start)])
            time.sleep(0.03)
            self._system.send([("mouse", down, 0, 0, 0)])
            try:
                time.sleep(0.12)
                for step in range(1, steps + 1):
                    t = step / steps
                    self._system.send([self._move_event((start[0] + (end[0] - start[0]) * t,
                                                         start[1] + (end[1] - start[1]) * t))])
                    time.sleep(max(0.012, seconds / steps))
                time.sleep(0.08)
            finally:
                # The button never stays down, also when the drag was cancelled halfway.
                self._system.send([("mouse", up, 0, 0, 0)])

    def scroll(self, point: tuple[float, float] | None, direction: str, pages: float, pixels: float,
               *, scale: float | None = None) -> None:
        """Wheel notches where the pointer is, after moving it to ``point``: the wheel goes to the window under it."""
        notches, delta, horizontal = wheel_notches(direction, pages, pixels, scale or 1.0)
        self._check_point(point if point is not None else self.pointer())
        flag = MOUSE_HWHEEL if horizontal else MOUSE_WHEEL
        with self._lock:
            if point is not None:
                self._system.send([self._move_event(point)])
                time.sleep(0.03)
            for _ in range(notches):
                check_cancelled()
                self._system.send([("mouse", flag, 0, 0, delta)])
                time.sleep(0.03)

    def _chord(self, chord: str) -> tuple[list[int], int]:
        from .formats import key_chord
        mods, vk, char = key_chord(chord)
        if not vk and char:
            scanned = self._system.vk_scan(char)
            if scanned == -1:
                raise BadArgument(f"{char!r} has no key on this keyboard layout; type it with type_text")
            vk = scanned & 0xFF
            mods = mods + [mod for bit, mod in ((0x100, 0x10), (0x200, 0x11), (0x400, 0x12))
                           if scanned & bit and mod not in mods]
        return mods, vk

    def press(self, chord: str, hold: float = 0.0) -> None:
        """A key chord in our spelling (``ctrl+shift+z``) to the foreground window."""
        mods, vk = self._chord(chord)
        self._check_front()
        mods = [mod for mod in mods if mod != vk]
        with self._lock:
            held: list[int] = []
            try:
                for mod in mods:
                    self._system.send([("key", mod, False)])
                    held.append(mod)
                self._system.send([("key", vk, False)])
                time.sleep(max(0.012, min(hold, 10.0)))
                self._system.send([("key", vk, True)])
            finally:
                for mod in reversed(held):
                    self._system.send([("key", mod, True)])

    def type(self, text: str) -> None:
        """Characters to the foreground window as typed, whatever the keyboard layout; a newline as Return."""
        self._check_front()
        normalized_text = text.replace("\r\n", "\n").replace("\r", "\n")
        units = normalized_text.encode("utf-16-le")
        with self._lock:
            for index in range(0, len(units), 2):
                if index % 80 == 0:
                    check_cancelled()
                unit = units[index] | (units[index + 1] << 8)
                if unit == 0x0A:
                    self._system.send([("key", VK_RETURN, False), ("key", VK_RETURN, True)])
                elif unit == 0x09:
                    self._system.send([("key", VK_TAB, False), ("key", VK_TAB, True)])
                else:
                    self._system.send([("unicode", unit, False), ("unicode", unit, True)])
                time.sleep(0.004)

    def paste(self, text: str) -> None:
        """``text`` through the clipboard and Ctrl+V; the clipboard is restored unless the user changed it."""
        self._check_front()
        saved = self._system.clipboard_text()
        self._system.set_clipboard(text)
        try:
            self.press("ctrl+v")
            time.sleep(0.6)
        finally:
            if saved is not None and self._system.clipboard_text() == text:
                self._system.set_clipboard(saved)


_BACKEND: WindowsScreen | None = None
_BACKEND_LOCK = threading.Lock()


def backend() -> WindowsScreen:
    global _BACKEND
    with _BACKEND_LOCK:
        if _BACKEND is None:
            _BACKEND = WindowsScreen()
        return _BACKEND


__all__ = ["Display", "INPUT_TAG", "Image", "Owner", "System", "TopWindow", "WindowsScreen", "backend",
           "normalized", "support_for", "wheel_notches"]
