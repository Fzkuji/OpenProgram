"""What the user has in front stays in front while an agent operates something else.

Every backend delivers its own input in the background: nothing it sends
activates an application or raises a window. That covers what the backend
does. It does not cover what the operated application does by itself: one
that starts, opens a page, a document or a dialog may activate itself, and
no option of ours stops it (Chrome comes to the front whenever a tab opens
in front, however the tab was opened).

:func:`kept` is the one answer to all of those. For the length of a step it
watches which application is in front, and the moment an operated
application takes the front it gives the front back to the application the
user was in. An application the user switches to themselves is not an
operated one, so it is left alone and becomes the one the front is given back
to.

Nothing of this is drawn. The window server tells an application that it
came to the front, and the one before it that it left, with events; an
application brings its windows forward and draws its menu bar, and the other
dims its title bars, only on receiving them. An event tap holds those events
back for the few milliseconds the front is away, so neither application ever
learns of it and no window moves. Where the tap cannot be made (no
Accessibility grant), the front is read every 50 ms instead, given back, and
the windows are put back in the order they had.

Windows and Linux on X11 have no place where those events can be held, so
there the front is read (every 20 ms on Windows; on X11 the window manager
reports each change), given back, and the windows put back in order. Two
things differ on those systems, and the backends say so here: applications
are told apart by process, so a backend names the ones it operates
(:func:`note`, and :func:`starting` while one is being started); and some
input is delivered only to the front window, so a backend brings the window
forward on purpose (:func:`forward`) and the guard stands aside until it has
put things back. On Wayland an application cannot take the focus without a
token from the compositor, and nothing here runs.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator

_log = logging.getLogger(__name__)

POLL_SECONDS = 0.05
# After the front was given back unseen, how long the window order is still compared with the one before.
SETTLE_SECONDS = 0.5
SETTLE_POLL_SECONDS = 0.004
# An application that was started or told to open something may activate
# itself a moment after the step that caused it has returned; a newly launched
# Electron or Chromium application may self-activate several seconds after open -g.
LINGER_SECONDS = 0.8
LAUNCH_LINGER_SECONDS = 12.0
# A step that keeps taking the front is fought this many times, then left.
MAX_RETURNS = 6
# How many windows of the old stack are put back in order.
MAX_RESTACK = 24
RAISE_TIMEOUT = 0.25
FRONT_WINDOW_ONLY = 1  # kSetFrontProcessFrontWindowOnly

# Window-server events that tell an application its place: it lost the front,
# it gained it, and the AppKit-defined pair an application gets while it starts.
EVENT_APPKIT, EVENT_LOST, EVENT_GAINED = 13, 19, 20
APPKIT_ACTIVATED, APPKIT_DEACTIVATED = 1, 2
_FIELD_TARGET_PID, _FIELD_SUBTYPE = 40, 83
_TAP_ANNOTATED_SESSION = 2
_TAP_DISABLED = 0xFFFFFFFE  # and 0xFFFFFFFF: the system switched the tap off

# The desktop App, stable and development.
APP_BUNDLES = ("ai.openprogram.desktop", "ai.openprogram.desktop.dev")

Operated = Callable[[int], bool]
# A window on screen: its process, its window-server id and its frame (x, y, width, height).
Window = tuple[int, int, tuple[float, float, float, float]]


@dataclass
class Taken:
    """One time an operated application took the front and it was given back."""
    application: str
    seconds: float


@dataclass
class Watch:
    """What a :func:`kept` block saw; ``taken`` is filled while it runs and for a moment after."""
    taken: list[Taken] = field(default_factory=list)


class _Desktop:
    """The window server and workspace calls :func:`kept` needs; replaced in tests."""

    # How often the front is read.
    poll = POLL_SECONDS

    def front(self) -> int | None:
        raise NotImplementedError

    def name(self, pid: int) -> str:
        raise NotImplementedError

    def stack(self) -> list[Window]:
        """Ordinary on-screen windows front to back."""
        raise NotImplementedError

    def activate(self, pid: int) -> bool:
        raise NotImplementedError

    def raise_window(self, pid: int, window_id: int) -> None:
        raise NotImplementedError

    def prepare(self, pids: set[int]) -> None:
        """Have what :meth:`raise_window` needs for these applications at hand, so that raising is one call."""

    def listen(self, handler: Callable[[int, int, int], bool]) -> Callable[[], None] | None:
        """Pass each front-change event to ``handler(kind, subtype, pid)``; ``True`` from it drops the event.

        Returns what stops the listening, or ``None`` where events cannot be held back.
        """
        return None


class _MacDesktop(_Desktop):
    def __init__(self) -> None:
        import ctypes

        self._ctypes = ctypes
        self._services = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        self._elements: dict[int, list[Any]] = {}

    def front(self) -> int | None:
        # NSWorkspace keeps its answer current from the main run loop, which a
        # worker thread does not turn; the process manager is asked directly.
        ctypes = self._ctypes
        serial = (ctypes.c_uint32 * 2)()
        if self._services.GetFrontProcess(ctypes.byref(serial)) != 0:
            return None
        pid = ctypes.c_int(0)
        if self._services.GetProcessPID(ctypes.byref(serial), ctypes.byref(pid)) != 0:
            return None
        return int(pid.value) or None

    def _application(self, pid: int):
        import AppKit

        return AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)

    def name(self, pid: int) -> str:
        try:
            application = self._application(pid)
        except ImportError:
            application = None
        return str(application.localizedName() or "") if application is not None else f"pid {pid}"

    def stack(self) -> list[Window]:
        import Quartz

        rows = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID) or []
        found = []
        for row in rows:
            if row.get("kCGWindowLayer") != 0:
                continue
            bounds = row.get("kCGWindowBounds") or {}
            found.append((int(row.get("kCGWindowOwnerPID", 0)), int(row.get("kCGWindowNumber", 0)),
                          (float(bounds.get("X", 0)), float(bounds.get("Y", 0)),
                           float(bounds.get("Width", 0)), float(bounds.get("Height", 0)))))
        return found

    def activate(self, pid: int) -> bool:
        # NSRunningApplication.activate waits a second for the main run loop
        # when a worker thread calls it; the process manager answers at once.
        # Only the application's front window comes forward, as it stood.
        ctypes = self._ctypes
        serial = (ctypes.c_uint32 * 2)()
        if self._services.GetProcessForPID(ctypes.c_int(pid), ctypes.byref(serial)) != 0:
            return False
        return self._services.SetFrontProcessWithOptions(ctypes.byref(serial), ctypes.c_uint32(FRONT_WINDOW_ONLY)) == 0

    def raise_window(self, pid: int, window_id: int) -> None:
        import ApplicationServices as services

        import objc

        if not services.AXIsProcessTrusted():
            raise PermissionError("Accessibility is not granted")
        ctypes = self._ctypes
        # The windows read before, then read again for one that opened since.
        for fresh in (False, True):
            for window in self._windows(pid, fresh):
                number = ctypes.c_uint32(0)
                # The window server's id of an Accessibility window, as window managers read it.
                if self._services._AXUIElementGetWindow(ctypes.c_void_p(objc.pyobjc_id(window)),
                                                        ctypes.byref(number)) == 0 and number.value == window_id:
                    services.AXUIElementPerformAction(window, "AXRaise")
                    return

    def _windows(self, pid: int, fresh: bool) -> list[Any]:
        import ApplicationServices as services

        if fresh or pid not in self._elements:
            application = services.AXUIElementCreateApplication(pid)
            # A busy application is not waited for: the order is a courtesy.
            services.AXUIElementSetMessagingTimeout(application, RAISE_TIMEOUT)
            error, windows = services.AXUIElementCopyAttributeValue(application, "AXWindows", None)
            self._elements[pid] = list(windows or []) if error == 0 else []
        return self._elements[pid]

    def prepare(self, pids: set[int]) -> None:
        import ApplicationServices as services

        if services.AXIsProcessTrusted():
            for pid in pids:
                self._windows(pid, fresh=True)

    def listen(self, handler: Callable[[int, int, int], bool]) -> Callable[[], None] | None:
        ctypes = self._ctypes
        self._services.AXIsProcessTrusted.restype = ctypes.c_ubyte
        if not self._services.AXIsProcessTrusted():
            # Asking for a tap without the grant would put a permission prompt in front of the user.
            return None
        graphics = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        foundation = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        pointer = ctypes.c_void_p
        signature = ctypes.CFUNCTYPE(pointer, pointer, ctypes.c_uint32, pointer, pointer)
        graphics.CGEventTapCreate.restype = pointer
        graphics.CGEventTapCreate.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint64,
                                              signature, pointer]
        graphics.CGEventTapEnable.argtypes = [pointer, ctypes.c_bool]
        graphics.CGEventGetIntegerValueField.restype = ctypes.c_int64
        graphics.CGEventGetIntegerValueField.argtypes = [pointer, ctypes.c_uint32]
        foundation.CFMachPortCreateRunLoopSource.restype = pointer
        foundation.CFMachPortCreateRunLoopSource.argtypes = [pointer, pointer, ctypes.c_long]
        foundation.CFMachPortInvalidate.argtypes = [pointer]
        foundation.CFRunLoopGetCurrent.restype = pointer
        foundation.CFRunLoopAddSource.argtypes = [pointer, pointer, pointer]
        foundation.CFRunLoopRunInMode.argtypes = [pointer, ctypes.c_double, ctypes.c_bool]
        foundation.CFRunLoopStop.argtypes = [pointer]
        foundation.CFRetain.restype = pointer
        foundation.CFRetain.argtypes = [pointer]
        foundation.CFRelease.argtypes = [pointer]
        common = pointer.in_dll(foundation, "kCFRunLoopCommonModes")
        default = pointer.in_dll(foundation, "kCFRunLoopDefaultMode")
        tap: dict[str, Any] = {}
        tap_lock = threading.Lock()
        ready, stopped = threading.Event(), threading.Event()

        def received(proxy, kind, event, context):
            if kind >= _TAP_DISABLED:
                with tap_lock:
                    port = tap.get("port")
                if port:
                    graphics.CGEventTapEnable(port, True)
                return event
            try:
                subtype = graphics.CGEventGetIntegerValueField(event, _FIELD_SUBTYPE) if kind == EVENT_APPKIT else 0
                if handler(int(kind), int(subtype), int(graphics.CGEventGetIntegerValueField(event, _FIELD_TARGET_PID))):
                    return None
            except Exception:
                _log.debug("a front-change event could not be read", exc_info=True)
            return event

        callback = signature(received)

        def run() -> None:
            mask = (1 << EVENT_APPKIT) | (1 << EVENT_LOST) | (1 << EVENT_GAINED)
            port = graphics.CGEventTapCreate(_TAP_ANNOTATED_SESSION, 0, 0, mask, callback, None)
            if not port:
                ready.set()
                return
            source = foundation.CFMachPortCreateRunLoopSource(None, port, 0)
            loop = foundation.CFRunLoopGetCurrent()
            foundation.CFRetain(loop)
            try:
                foundation.CFRunLoopAddSource(loop, source, common)
                with tap_lock:
                    tap.update(port=port, loop=loop)
                ready.set()
                while not stopped.is_set():
                    foundation.CFRunLoopRunInMode(default, 0.25, False)
            finally:
                with tap_lock:
                    held_loop = tap.pop("loop", None)
                    tap.pop("port", None)
                graphics.CGEventTapEnable(port, False)
                foundation.CFMachPortInvalidate(port)
                if source:
                    foundation.CFRelease(source)
                foundation.CFRelease(port)
                if held_loop is not None:
                    foundation.CFRelease(held_loop)

        threading.Thread(target=run, name="computer-use-front-events", daemon=True).start()
        ready.wait(1.0)
        with tap_lock:
            has_loop = tap.get("loop") is not None
        if not has_loop:
            stopped.set()
            return None

        def stop() -> None:
            stopped.set()
            with tap_lock:
                loop = tap.get("loop")
                if loop is not None:
                    foundation.CFRunLoopStop(loop)

        return stop


class _WindowsDesktop(_Desktop):
    """Windows: the foreground window stands for its process, and the z-order is set directly."""

    poll = 0.02

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes, self._wintypes = ctypes, wintypes
        handle = ctypes.c_void_p
        user32 = self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._visitor = ctypes.WINFUNCTYPE(wintypes.BOOL, handle, wintypes.LPARAM)
        for function, restype, argtypes in (
                (user32.GetForegroundWindow, handle, []),
                (user32.GetWindowThreadProcessId, wintypes.DWORD, [handle, ctypes.POINTER(wintypes.DWORD)]),
                (user32.SetForegroundWindow, wintypes.BOOL, [handle]),
                (user32.BringWindowToTop, wintypes.BOOL, [handle]),
                (user32.AttachThreadInput, wintypes.BOOL, [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]),
                (user32.IsWindow, wintypes.BOOL, [handle]),
                (user32.IsWindowVisible, wintypes.BOOL, [handle]),
                (user32.IsIconic, wintypes.BOOL, [handle]),
                (user32.GetWindowRect, wintypes.BOOL, [handle, ctypes.POINTER(wintypes.RECT)]),
                (user32.GetWindowLongW, ctypes.c_long, [handle, ctypes.c_int]),
                (user32.SetWindowPos, wintypes.BOOL, [handle, handle, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                                      ctypes.c_int, ctypes.c_uint]),
                (user32.EnumWindows, wintypes.BOOL, [self._visitor, wintypes.LPARAM]),
                (kernel32.GetCurrentThreadId, wintypes.DWORD, []),
                (kernel32.OpenProcess, handle, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]),
                (kernel32.CloseHandle, wintypes.BOOL, [handle]),
                (kernel32.QueryFullProcessImageNameW, wintypes.BOOL,
                 [handle, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)])):
            function.restype, function.argtypes = restype, argtypes
        try:
            self._dwm = ctypes.WinDLL("dwmapi")
            self._dwm.DwmGetWindowAttribute.argtypes = [handle, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        except (OSError, AttributeError):
            self._dwm = None
        # The window each process last had in front: what giving the front back to it means.
        self._last: dict[int, int] = {}

    def _pid(self, window: int) -> int:
        pid = self._wintypes.DWORD(0)
        self._user32.GetWindowThreadProcessId(window, self._ctypes.byref(pid))
        return int(pid.value)

    def front(self) -> int | None:
        window = self._user32.GetForegroundWindow()
        pid = self._pid(window) if window else 0
        if not pid:
            return None
        self._last[pid] = int(window)
        return pid

    def name(self, pid: int) -> str:
        process = self._kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            return f"pid {pid}"
        try:
            buffer = self._ctypes.create_unicode_buffer(1024)
            size = self._wintypes.DWORD(len(buffer))
            if not self._kernel32.QueryFullProcessImageNameW(process, 0, buffer, self._ctypes.byref(size)):
                return f"pid {pid}"
            return re.split(r"[\\/]", buffer.value)[-1].rsplit(".", 1)[0] or f"pid {pid}"
        finally:
            self._kernel32.CloseHandle(process)

    def stack(self) -> list[Window]:
        ctypes, user32 = self._ctypes, self._user32
        found: list[Window] = []

        def visit(window, _):
            try:
                if not user32.IsWindowVisible(window) or user32.IsIconic(window):
                    return True
                if user32.GetWindowLongW(window, -20) & 0x80:  # GWL_EXSTYLE, WS_EX_TOOLWINDOW
                    return True
                if self._dwm is not None:
                    cloaked = ctypes.c_int(0)
                    self._dwm.DwmGetWindowAttribute(window, 14, ctypes.byref(cloaked), 4)  # DWMWA_CLOAKED
                    if cloaked.value:
                        return True
                rect = self._wintypes.RECT()
                if user32.GetWindowRect(window, ctypes.byref(rect)) and rect.right > rect.left and rect.bottom > rect.top:
                    found.append((self._pid(window), int(window), (float(rect.left), float(rect.top),
                                                                   float(rect.right - rect.left),
                                                                   float(rect.bottom - rect.top))))
            except Exception:
                return True  # a window that closed while it was being read
            return True

        # Top-level windows come front to back.
        user32.EnumWindows(self._visitor(visit), 0)
        return found

    def activate(self, pid: int) -> bool:
        user32 = self._user32
        window = self._last.get(pid)
        if not window or not user32.IsWindow(window):
            window = next((number for owner, number, _ in self.stack() if owner == pid), None)
        if not window:
            return False
        # Windows lets a process take the foreground only from the thread that has it: join its input queue for the call.
        front = user32.GetForegroundWindow()
        own = self._kernel32.GetCurrentThreadId()
        other = user32.GetWindowThreadProcessId(front, None) if front else 0
        attached = bool(other and other != own and user32.AttachThreadInput(own, other, True))
        try:
            user32.BringWindowToTop(window)
            user32.SetForegroundWindow(window)
        finally:
            if attached:
                user32.AttachThreadInput(own, other, False)
        return int(user32.GetForegroundWindow() or 0) == int(window)

    def raise_window(self, pid: int, window_id: int) -> None:
        # HWND_TOP with SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE: the order alone changes.
        self._user32.SetWindowPos(window_id, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)


class _X11Desktop(_Desktop):
    """Linux on X11, through the window manager's own properties (EWMH).

    ``xprop -spy`` reports the active window and the stacking order each time
    the window manager changes them, so reading the front costs nothing.
    """

    _EVERYWHERE = (0.0, 0.0, 1.0, 1.0)  # frames are not read: every window counts as overlapping

    def __init__(self) -> None:
        self._active = 0
        self._stacking: list[int] = []
        self._pids: dict[int, int] = {}
        self._last: dict[int, int] = {}
        self._spy = subprocess.Popen(["xprop", "-root", "-spy", "_NET_ACTIVE_WINDOW", "_NET_CLIENT_LIST_STACKING"],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        threading.Thread(target=self._read, name="computer-use-front-x11", daemon=True).start()

    def _read(self) -> None:
        for line in self._spy.stdout or ():
            windows = [int(number, 16) for number in re.findall(r"0x[0-9a-fA-F]+", line.split(":", 1)[-1])]
            if line.startswith("_NET_ACTIVE_WINDOW"):
                self._active = windows[0] if windows else 0
            elif line.startswith("_NET_CLIENT_LIST_STACKING"):
                self._stacking = windows

    def _run(self, *arguments: object) -> str | None:
        try:
            done = subprocess.run(["xdotool", *map(str, arguments)], capture_output=True, text=True, timeout=3)
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    def _pid(self, window: int) -> int:
        if window not in self._pids:
            answer = self._run("getwindowpid", window) or ""
            if not answer.isdigit():
                return 0
            if len(self._pids) > 512:
                self._pids.clear()
            self._pids[window] = int(answer)
        return self._pids[window]

    def front(self) -> int | None:
        window = self._active
        pid = self._pid(window) if window else 0
        if not pid:
            return None
        self._last[pid] = window
        return pid

    def name(self, pid: int) -> str:
        try:
            with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as handle:
                return handle.read().strip() or f"pid {pid}"
        except OSError:
            return f"pid {pid}"

    def stack(self) -> list[Window]:
        # The window manager lists them bottom to top.
        return [(pid, window, self._EVERYWHERE) for window in reversed(self._stacking)
                if (pid := self._pid(window))]

    def activate(self, pid: int) -> bool:
        window = self._last.get(pid) or next((number for owner, number, _ in self.stack() if owner == pid), 0)
        return bool(window) and self._run("windowactivate", window) is not None

    def raise_window(self, pid: int, window_id: int) -> None:
        self._run("windowraise", window_id)


def _x11_session() -> bool:
    if not os.environ.get("DISPLAY") or shutil.which("xprop") is None or shutil.which("xdotool") is None:
        return False
    return os.environ.get("XDG_SESSION_TYPE", "").lower() != "wayland" or bool(os.environ.get("OPENPROGRAM_ALLOW_XWAYLAND"))


_desktop: _Desktop | None = None
_desktop_tried = False


def desktop() -> _Desktop | None:
    """This platform's desktop, or ``None`` where the front is not kept."""
    global _desktop, _desktop_tried
    if _desktop is None and not _desktop_tried:
        _desktop_tried = True
        try:
            if sys.platform == "darwin":
                _desktop = _MacDesktop()
            elif sys.platform == "win32":
                _desktop = _WindowsDesktop()
            elif sys.platform.startswith("linux") and _x11_session():
                _desktop = _X11Desktop()
        except Exception:
            _log.debug("the front application cannot be read on this system", exc_info=True)
    return _desktop


# What a backend tells the guard where applications are told apart by process.
_noted: set[int] = set()
_noted_names: dict[int, set[str]] = {}
_standing = {"forward": 0, "starting": 0}
_starting_operated: list[Operated] = []
_active_keepers: list["_Keeper"] = []
_standing_lock = threading.Lock()
_bundle_names_cache: dict[str, set[str]] = {}

_BROWSER_ALIASES = {
    "chrome": "google chrome",
    "chrome-beta": "google chrome beta",
    "chrome-dev": "google chrome dev",
    "chrome-canary": "google chrome canary",
    "edge": "microsoft edge",
    "edge-beta": "microsoft edge beta",
    "edge-dev": "microsoft edge dev",
    "edge-canary": "microsoft edge canary",
    "brave": "brave browser",
    "vivaldi": "vivaldi",
    "opera": "opera",
    "arc": "arc",
    "chromium": "chromium",
    "safari": "safari",
    "firefox": "firefox",
}


def note(pid: int, *names: str) -> None:
    """A backend names a process it operates (with optional query/bundle/display names)."""
    pid_int = int(pid)
    if len(_noted) > 512:
        _noted.clear()
        _noted_names.clear()
    _noted.add(pid_int)
    cleaned = {str(n).strip().lower() for n in names if isinstance(n, str) and str(n).strip()}
    if cleaned:
        _noted_names.setdefault(pid_int, set()).update(cleaned)
    else:
        _noted_names.pop(pid_int, None)


@contextmanager
def _while(kind: str) -> Iterator[None]:
    with _standing_lock:
        _standing[kind] += 1
    try:
        yield
    finally:
        with _standing_lock:
            _standing[kind] -= 1


def forward():
    """A backend brings the operated window forward on purpose, for input the system gives only to the front window.

    The guard stands aside for the length of the block; the backend puts the
    front window and the order back itself before it leaves.
    """
    return _while("forward")


@contextmanager
def starting(operated: Operated | None = None, *, linger: float = LAUNCH_LINGER_SECONDS) -> Iterator[None]:
    """A backend is starting an application whose process it may not know yet.

    While the block runs, a process that had no window when the step began
    and comes to the front (or matches ``operated``) is treated as the one
    being started. When ``operated`` is given, protection lingers for
    ``linger`` seconds so slow-starting Electron/Chromium apps that activate
    themselves seconds after ``open -g`` still hand the front back.
    """
    def _apply_to(targets: list["_Keeper"]) -> None:
        for keeper in targets:
            keeper.linger = max(keeper.linger, float(linger))
            if operated is not None and operated not in keeper.extra_operated:
                keeper.extra_operated.append(operated)

    with _standing_lock:
        _standing["starting"] += 1
        if operated is not None:
            _starting_operated.append(operated)
        entry_keepers = list(_active_keepers)
    _apply_to(entry_keepers)
    try:
        yield
    finally:
        with _standing_lock:
            _standing["starting"] -= 1
            if operated is not None and operated in _starting_operated:
                _starting_operated.remove(operated)
            exit_keepers = list(_active_keepers)
        _apply_to(exit_keepers)
        if operated is not None and not entry_keepers and not exit_keepers and linger > 0:
            watch_for(operated, linger)


def _overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def restack(before: list[Window], operated: Operated) -> list[tuple[int, int]]:
    """The windows to raise, in order, so that ``before`` is what the user sees again.

    Activating puts the operated application's windows over the rest.
    Raising, deepest first, each window that stood above the operated
    application's lowest one rebuilds the old order above it; what was under
    it never moved. Windows that touch none of the operated application's
    look the same wherever they stand, and are left alone.
    """
    own = [index for index, (pid, _, _) in enumerate(before) if operated(pid)]
    if not own or own[-1] == 0:
        return []
    frames = [before[index][2] for index in own]
    above = [(pid, window_id) for pid, window_id, frame in before[:own[-1]]
             if operated(pid) or any(_overlap(frame, other) for other in frames)]
    return list(reversed(above))[-MAX_RESTACK:]


def disturbed(before: list[Window], after: list[Window], operated: Operated) -> bool:
    """Whether a window of the operated application now stands over one that stood over it in ``before``."""
    wanted = set(restack(before, operated))
    place = {(pid, window_id): index for index, (pid, window_id, _) in enumerate(after)}
    over: list[int] = []  # where the windows that stood over the one being looked at are now
    for pid, window_id, _ in before:
        here = place.get((pid, window_id))
        if operated(pid) and here is not None and any(here < other for other in over):
            return True
        if (pid, window_id) in wanted and here is not None:
            over.append(here)
    return False


class _Interception:
    """One event tap for all the steps that are keeping the front at the moment."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.keepers: list[_Keeper] = []
        self.stop: Callable[[], None] | None = None

    def join(self, screen: _Desktop, keeper: "_Keeper") -> bool:
        with self.lock:
            if not self.keepers:
                try:
                    self.stop = screen.listen(self.event)
                except Exception:
                    _log.debug("front-change events cannot be held back on this Mac", exc_info=True)
                    self.stop = None
                if self.stop is None:
                    return False
            self.keepers.append(keeper)
            return True

    def leave(self, keeper: "_Keeper") -> None:
        with self.lock:
            if keeper not in self.keepers:
                return
            self.keepers.remove(keeper)
            if not self.keepers and self.stop is not None:
                self.stop()
                self.stop = None

    def event(self, kind: int, subtype: int, pid: int) -> bool:
        # Called inside the tap, with the event waiting: no lock that a step could hold.
        drop = False
        for keeper in list(self.keepers):
            drop = keeper.event(kind, subtype, pid) or drop
        return drop


_interception = _Interception()


class _Keeper:
    def __init__(self, screen: _Desktop, operated: Operated, watch: Watch) -> None:
        self.screen, self.operated, self.watch = screen, operated, watch
        self.user = screen.front()
        self.order: list[Window] = self._stack()
        # The processes that had a window as the step began; one outside them is new.
        self.known = {pid for pid, _, _ in self.order} | ({self.user} if self.order and self.user else set())
        self.returns = 0
        self.linger = LINGER_SECONDS
        self.extra_operated: list[Operated] = []
        self.until: float | None = None
        self._stopped_at: float | None = None
        self.lock = threading.Lock()
        # Whether front-change events reach event() before the applications they are for.
        self.tapped = False
        self.told = threading.Lock()
        # Paired WindowServer (19/20) + AppKit (13/1, 13/2) events remaining to suppress per transition.
        self.unseen = False
        self.hidden: set[int] = set()
        self._user_lost_kinds: set[int] = set()
        self._user_gained_kinds: set[int] = set()
        self._agent_gained_kinds: dict[int, set[int]] = {}
        self._agent_lost_kinds: dict[int, set[int]] = {}
        self._pair_until = 0.0
        self.settle_until = 0.0
        self.wake = threading.Event()
        self.suspect: int | None = None

    def _clear_unseen(self) -> None:
        self.unseen = False
        self.hidden.clear()
        self._user_lost_kinds.clear()
        self._user_gained_kinds.clear()
        self._agent_gained_kinds.clear()
        self._agent_lost_kinds.clear()
        self._pair_until = 0.0

    def _stack(self) -> list[Window]:
        try:
            return self.screen.stack()
        except Exception:
            return []

    def _is_operated(self, pid: int) -> bool:
        try:
            if self.operated(pid):
                return True
        except Exception:
            _log.debug("checking operated predicate failed for pid=%s", pid, exc_info=True)
        for extra in (*self.extra_operated, *tuple(_starting_operated)):
            try:
                if extra(pid):
                    return True
            except Exception:
                continue
        return bool(_standing["starting"] and self.known and pid not in self.known)

    def event(self, kind: int, subtype: int, pid: int) -> bool:
        """One window-server event on its way to an application; ``True`` keeps it from arriving.

        The user's application is about to be told that it lost the front to
        an operated one: the front is given back here and the event dropped,
        and so are both raw WindowServer (19/20) and AppKit (13/1, 13/2)
        paired events for the operated application's gain/loss and the user's
        regain that follow. Neither application learns of it, so no window
        moves and nothing is redrawn.
        """
        gained = kind == EVENT_GAINED or (kind == EVENT_APPKIT and subtype == APPKIT_ACTIVATED)
        lost = kind == EVENT_LOST or (kind == EVENT_APPKIT and subtype == APPKIT_DEACTIVATED)
        if not gained and not lost:
            return False
        if _standing["forward"]:
            return False
        with self.told:
            if self._pair_until and time.monotonic() >= self._pair_until:
                self._clear_unseen()
            if pid == self.user:
                if lost:
                    if kind in self._user_lost_kinds:
                        now = self.screen.front()
                        if now is not None and now != self.user and not self._is_operated(now):
                            self._clear_unseen()
                            return False
                        self._user_lost_kinds.discard(kind)
                        return True
                    thief = self._give_back_unseen()
                    if not thief:
                        return False
                    self.unseen = True
                    self._pair_until = time.monotonic() + SETTLE_SECONDS
                    self._user_lost_kinds = {EVENT_LOST, EVENT_APPKIT} - {kind}
                    self._user_gained_kinds = {EVENT_GAINED, EVENT_APPKIT}
                    self._agent_gained_kinds[thief] = {EVENT_GAINED, EVENT_APPKIT}
                    self._agent_lost_kinds[thief] = {EVENT_LOST, EVENT_APPKIT}
                    self.hidden.add(thief)
                    return True
                if kind in self._user_gained_kinds:
                    self._user_gained_kinds.discard(kind)
                    self.unseen = bool(self._user_gained_kinds)
                    return True
                return False
            if gained:
                pending = self._agent_gained_kinds.get(pid)
                if (pending is None and (self.unseen or self._user_gained_kinds)
                        and self._is_operated(pid) and pid not in self._agent_lost_kinds):
                    pending = self._agent_gained_kinds.setdefault(pid, {EVENT_GAINED, EVENT_APPKIT})
                    self._agent_lost_kinds.setdefault(pid, {EVENT_LOST, EVENT_APPKIT})
                    self.hidden.add(pid)
                if pending and kind in pending:
                    pending.discard(kind)
                    return True
                return False
            pending = self._agent_lost_kinds.get(pid)
            if pending and kind in pending:
                pending.discard(kind)
                if not pending:
                    self.hidden.discard(pid)
                return True
            return False

    def _give_back_unseen(self) -> int:
        now = self.screen.front()
        if (now is None or self.user is None or now == self.user or self.returns >= MAX_RETURNS
                or not self._is_operated(now)):
            return 0
        started = time.monotonic()
        if not self.screen.activate(self.user):
            return 0
        self.returns += 1
        self.settle_until = time.monotonic() + SETTLE_SECONDS
        self.wake.set()
        name = self.screen.name(now)
        self.watch.taken.append(Taken(name, time.monotonic() - started))
        _log.info("%s took the front while an agent operated it; given back unseen", name)
        return int(now)

    def _put_back(self) -> None:
        for pid, window_id in restack(self.order, self._is_operated):
            try:
                self.screen.raise_window(pid, window_id)
            except Exception:
                # The order is a courtesy; without Accessibility the front application is still given back.
                break
        self.screen.activate(self.user)

    def check(self) -> None:
        with self.lock:
            if _standing["forward"]:
                # A backend holds the operated window in front on purpose and puts things back itself.
                self.suspect = None
                return
            now = self.screen.front()
            if now is None:
                return
            if now == self.user:
                self.suspect = None
                current = self._stack()
                if time.monotonic() < self.settle_until:
                    # Given back unseen a moment ago: an application that moved its window anyway is answered.
                    if current and disturbed(self.order, current, self._is_operated):
                        self._put_back()
                elif current:
                    self.order = current
                return
            if self.user is None or not self._is_operated(now) or self._is_operated(self.user):
                # The user moved on by themselves, or was in the operated application from the start.
                with self.told:
                    self.user, self.order = now, self._stack()
                    self._clear_unseen()
                return
            if self.returns >= MAX_RETURNS:
                return
            if self.tapped and self.suspect != now:
                # The tap answers within the same few milliseconds; this is for the time it did not.
                self.suspect = now
                return
            self.returns += 1
            started = time.monotonic()
            name = self.screen.name(now)
            if not self.screen.activate(self.user):
                self.user, self.order = now, self._stack()
                return
            self._put_back()
            self.watch.taken.append(Taken(name, time.monotonic() - started))
            _log.info("%s took the front while an agent operated it; given back to %s", name,
                      self.screen.name(self.user))

    def run(self, stop: threading.Event) -> None:
        with _standing_lock:
            if self not in _active_keepers:
                _active_keepers.append(self)
        try:
            if self.tapped:
                try:
                    self.screen.prepare({pid for pid, _ in restack(self.order, self._is_operated)})
                except Exception:
                    _log.debug("the windows to put back could not be read", exc_info=True)
            while True:
                try:
                    self.check()
                except Exception:
                    _log.debug("keeping the front application failed", exc_info=True)
                    return
                if stop.is_set():
                    if self._stopped_at is None:
                        self._stopped_at = time.monotonic()
                    deadline = self.until if self.until is not None else (self._stopped_at + self.linger)
                    if time.monotonic() >= deadline:
                        return
                # An application given the front back unseen may still move its own window: watched closely.
                self.wake.wait(SETTLE_POLL_SECONDS if time.monotonic() < self.settle_until else self.screen.poll)
                self.wake.clear()
        finally:
            with _standing_lock:
                if self in _active_keepers:
                    _active_keepers.remove(self)
            _interception.leave(self)


def _start(operated: Operated | None, watch: Watch) -> tuple[_Keeper, threading.Event, threading.Thread] | None:
    screen = desktop() if operated is not None else None
    if screen is None:
        return None
    try:
        keeper = _Keeper(screen, operated, watch)
    except Exception:
        _log.debug("the front application could not be read", exc_info=True)
        return None
    if keeper.user is None or keeper._is_operated(keeper.user):
        # Nothing to keep: the user is in the operated application.
        return None
    keeper.tapped = _interception.join(screen, keeper)
    stop = threading.Event()
    thread = threading.Thread(target=keeper.run, args=(stop,), name="computer-use-front", daemon=True)
    with _standing_lock:
        _active_keepers.append(keeper)
        if _standing["starting"]:
            keeper.linger = max(keeper.linger, LAUNCH_LINGER_SECONDS)
            for extra in _starting_operated:
                if extra not in keeper.extra_operated:
                    keeper.extra_operated.append(extra)
    try:
        thread.start()
    except BaseException:
        with _standing_lock:
            if keeper in _active_keepers:
                _active_keepers.remove(keeper)
        _interception.leave(keeper)
        raise
    return keeper, stop, thread


@contextmanager
def kept(operated: Operated | None) -> Iterator[Watch]:
    """Run a step with the user's front application and window order kept.

    ``operated(pid)`` says whether a process belongs to an application this
    step operates. The block returns as soon as the step does; the watch goes
    on for :data:`LINGER_SECONDS` on its own thread.
    """
    watch = Watch()
    started = _start(operated, watch)
    try:
        yield watch
    finally:
        if started is not None:
            started[1].set()


def watch_for(operated: Operated, seconds: float) -> threading.Thread | None:
    """Keep the front for ``seconds`` while something outside this call brings an application up.

    For an application that is being started again: nothing here waits for
    it, and it shows its window whenever it is ready.
    """
    started = _start(operated, Watch())
    if started is None:
        return None
    keeper, stop, thread = started
    keeper.until = time.monotonic() + max(0.0, seconds)
    stop.set()
    return thread


def under(path: str) -> Operated:
    """``operated`` for the application whose bundle is ``path``, read from the process table alone."""
    import ctypes

    root = str(path).rstrip("/") + "/"
    try:
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    except OSError:
        return lambda pid: False

    def operated(pid: int) -> bool:
        buffer = ctypes.create_string_buffer(4096)
        length = libproc.proc_pidpath(ctypes.c_int(pid), buffer, ctypes.c_uint32(len(buffer)))
        return length > 0 and buffer.value.decode("utf-8", "replace").startswith(root)

    return operated


def bundles(*identifiers: str) -> Operated:
    """``operated`` for applications named by bundle identifier."""
    wanted = {identifier for identifier in identifiers if identifier}

    def operated(pid: int) -> bool:
        if sys.platform != "darwin" or not wanted:
            return False
        import AppKit

        application = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        return application is not None and str(application.bundleIdentifier() or "") in wanted

    return operated


def programs(*names: str) -> Operated:
    """``operated`` for processes named by their executable, without its extension (Windows and Linux)."""
    wanted = {name.lower() for name in names if name}

    def operated(pid: int) -> bool:
        screen = desktop()
        return screen is not None and bool(wanted) and screen.name(pid).lower() in wanted

    return operated


def _macos_bundle_names(appkit, path: str) -> set[str]:
    cached = _bundle_names_cache.get(path)
    if cached is not None:
        return cached
    extra: set[str] = set()
    try:
        ns_bundle = getattr(appkit, "NSBundle", None)
        bundle = ns_bundle.bundleWithPath_(path) if ns_bundle is not None else None
        if bundle is not None:
            for key in ("CFBundleDisplayName", "CFBundleName", "CFBundleExecutable"):
                val = str(bundle.objectForInfoDictionaryKey_(key) or "").strip().lower()
                if val:
                    extra.add(val)
        ns_fm = getattr(appkit, "NSFileManager", None)
        if ns_fm is not None:
            display = str(ns_fm.defaultManager().displayNameAtPath_(path) or "").strip()
            if display.lower().endswith(".app"):
                display = display[:-4]
            if display:
                extra.add(display.lower())
    except Exception:
        _log.debug("reading bundle display names failed for %s", path, exc_info=True)
    if len(_bundle_names_cache) > 256:
        _bundle_names_cache.clear()
    _bundle_names_cache[path] = extra
    return extra


def named(query: str) -> Operated:
    """``operated`` for the application a step names: a name, a bundle identifier, a path or ``pid:<n>``."""
    wanted = str(query or "").strip().lower()
    targets = {wanted, _BROWSER_ALIASES.get(wanted, wanted)} if wanted else set()

    def operated(pid: int) -> bool:
        if not wanted:
            return False
        if wanted.startswith("pid:"):
            return wanted[4:] == str(pid)
        if pid in _noted:
            scoped = _noted_names.get(pid)
            if scoped is None or bool(targets & scoped):
                return True
        if sys.platform != "darwin":
            return False
        import AppKit

        application = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if application is None:
            return False
        names = {str(application.bundleIdentifier() or "").lower(), str(application.localizedName() or "").lower()}
        url = application.bundleURL()
        if url is not None:
            path = str(url.path())
            names.update({path.lower(), path.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()})
            names.update(_macos_bundle_names(AppKit, path))
        return bool(targets & names)

    return operated


def main(argv: list[str] | None = None) -> int:
    """``front.py <application bundle path> <seconds>``: keep the front while that application comes up.

    The scripts that reinstall the App run this file by itself with the
    system Python, so it needs nothing outside the standard library; the
    window order is put back only where the frameworks for it load.
    """
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 2:
        sys.stderr.write(f"{main.__doc__}\n")
        return 2
    thread = watch_for(under(arguments[0]), float(arguments[1]))
    if thread is not None:
        thread.join()
    return 0


__all__ = ["APP_BUNDLES", "LAUNCH_LINGER_SECONDS", "Taken", "Watch", "bundles", "desktop", "disturbed", "forward",
           "kept", "named", "note", "programs", "restack", "starting", "under", "watch_for"]

if __name__ == "__main__":
    raise SystemExit(main())
