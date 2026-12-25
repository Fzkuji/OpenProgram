"""What the person does with the mouse and the keyboard of this Windows computer, reported while somebody asks.

Live Control stops when Escape is pressed twice, gives way when the person
takes the mouse, and accepts a confirmation only after a real click. It hears
of all three here, through the hub macOS uses (``macos/event_hub.py``): one
listener for each Worker, with every event OpenProgram sent left out.

The listener is raw input (``WM_INPUT`` with ``RIDEV_INPUTSINK``), not a
low-level hook. Windows runs a hook before it delivers an event, so a busy
Worker would hold up the person's own pointer, and Windows removes a hook that
answers late without saying so. Raw input is posted after the event: it never
delays one, and it stays registered.

An event OpenProgram sent carries its tag (``INPUT_TAG`` or the tag of Live
Control) in the extra information. Until the first tagged event arrives, an
event without a device that comes while OpenProgram is sending counts as its own
too (``send_input.last_sent``), so a session does not stop itself on a computer that
leaves the tag out.

Windows reports nothing here while a program with higher privileges has the
keyboard. OpenProgram sends nothing to such a program either.
"""
from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from typing import Callable, Iterable

from ..macos import event_hub
from ..macos.event_hub import (EventHub, EventHubError, InputEvent, KEY_DOWN, LEFT_MOUSE_DOWN, MOUSE_MOVED,
    OTHER_MOUSE_DOWN, RIGHT_MOUSE_DOWN, SCROLL_WHEEL)
from ..macos.skylight import SYNTHETIC_EVENT_USER_DATA, is_openprogram_synthetic
from . import send_input

_log = logging.getLogger(__name__)

VK_ESCAPE, VK_RETURN, VK_SPACE = 0x1B, 0x0D, 0x20
WM_INPUT, WM_APP = 0x00FF, 0x8000
_RIDEV_INPUTSINK, _RIDEV_REMOVE = 0x100, 0x1
_RID_INPUT = 0x10000003
_MOUSE, _KEYBOARD = 0, 1
_KEY_BREAK = 0x1
_ABSOLUTE = 0x1

_BUTTONS = ((0x0001, LEFT_MOUSE_DOWN), (0x0004, RIGHT_MOUSE_DOWN), (0x0010, OTHER_MOUSE_DOWN),
            (0x0040, OTHER_MOUSE_DOWN), (0x0100, OTHER_MOUSE_DOWN), (0x0400, SCROLL_WHEEL), (0x0800, SCROLL_WHEEL))

#: A mouse that lies still reports single counts now and then. A hand moves it further than this within the window.
MOVE_COUNTS = 6
MOVE_WINDOW_SECONDS = 0.25
#: How long after OpenProgram sent input an event without a device and without a tag still counts as its own.
OWN_SECONDS = 0.1

class Reader:
    """Raw input as hub events: which ones the person made, and what they did."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._tags_arrive = False
        self._moved: list[tuple[float, int]] = []
        self._absolute: tuple[int, int] | None = None

    def _tag(self, device: int, extra: int) -> int:
        """The tag the hub drops an event by; 0 for one the person made."""
        if is_openprogram_synthetic(extra):
            self._tags_arrive = True
            return extra
        if device or self._tags_arrive or self._clock() - send_input.last_sent > OWN_SECONDS:
            return 0
        return SYNTHETIC_EVENT_USER_DATA

    def mouse(self, device: int, flags: int, buttons: int, dx: int, dy: int, extra: int) -> list[tuple[int, int]]:
        """``(kind, tag)`` of what one mouse report says."""
        tag = self._tag(device, extra)
        found = [(kind, tag) for bit, kind in _BUTTONS if buttons & bit]
        if flags & _ABSOLUTE:
            before, self._absolute = self._absolute, (dx, dy)
            # A drawing tablet, a remote desktop or a virtual machine reports places, not distances.
            distance = 0 if before is None or before == (dx, dy) else MOVE_COUNTS
        else:
            distance = abs(dx) + abs(dy)
        if tag:
            # The pointer OpenProgram moved is not where the person left it.
            self._moved.clear()
        elif distance:
            now = self._clock()
            self._moved = [(at, count) for at, count in self._moved if now - at <= MOVE_WINDOW_SECONDS]
            self._moved.append((now, distance))
            if sum(count for _at, count in self._moved) >= MOVE_COUNTS:
                self._moved.clear()
                found.append((MOUSE_MOVED, 0))
        return found

    def key(self, device: int, vkey: int, flags: int, extra: int) -> list[tuple[int, int]]:
        # 0xFF is half of a key the keyboard reports in two parts.
        if flags & _KEY_BREAK or vkey == 0xFF:
            return []
        return [(KEY_DOWN, self._tag(device, extra))]


class _Listener:
    """A message-only window that raw input is posted to, on the hub's thread."""

    def __init__(self, on_event: Callable[[InputEvent, int], None]) -> None:
        from ctypes import wintypes
        from . import win32

        class DEVICE(ctypes.Structure):
            _fields_ = [("page", ctypes.c_ushort), ("usage", ctypes.c_ushort), ("flags", wintypes.DWORD),
                        ("target", wintypes.HWND)]

        class HEADER(ctypes.Structure):
            _fields_ = [("kind", wintypes.DWORD), ("size", wintypes.DWORD), ("device", ctypes.c_void_p),
                        ("wparam", wintypes.WPARAM)]

        class MOUSE(ctypes.Structure):
            _fields_ = [("flags", ctypes.c_ushort), ("pad", ctypes.c_ushort), ("buttons", ctypes.c_ushort),
                        ("data", ctypes.c_ushort), ("raw", ctypes.c_ulong), ("dx", ctypes.c_long),
                        ("dy", ctypes.c_long), ("extra", ctypes.c_ulong)]

        class KEYBOARD(ctypes.Structure):
            _fields_ = [("code", ctypes.c_ushort), ("flags", ctypes.c_ushort), ("reserved", ctypes.c_ushort),
                        ("vkey", ctypes.c_ushort), ("message", ctypes.c_uint), ("extra", ctypes.c_ulong)]

        class DATA(ctypes.Union):
            _fields_ = [("mouse", MOUSE), ("keyboard", KEYBOARD)]

        class RAWINPUT(ctypes.Structure):
            _fields_ = [("header", HEADER), ("data", DATA)]

        win32._user32()  # makes the process per-monitor DPI aware, so the pointer is read in physical pixels
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        handle, pointer = ctypes.c_void_p, ctypes.c_void_p
        for name, restype, argtypes in (
            ("CreateWindowExW", handle, [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                         ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, handle, handle,
                                         handle, pointer]),
            ("DestroyWindow", wintypes.BOOL, [handle]),
            ("RegisterRawInputDevices", wintypes.BOOL, [pointer, ctypes.c_uint, ctypes.c_uint]),
            ("GetRawInputData", ctypes.c_uint, [handle, ctypes.c_uint, pointer, pointer, ctypes.c_uint]),
            ("GetMessageW", ctypes.c_int, [pointer, handle, ctypes.c_uint, ctypes.c_uint]),
            ("DispatchMessageW", ctypes.c_ssize_t, [pointer]),
            ("PostMessageW", wintypes.BOOL, [handle, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]),
            ("GetCursorPos", wintypes.BOOL, [pointer]),
        ):
            call = getattr(user32, name)
            call.restype, call.argtypes = restype, argtypes
        self._user32, self._raw, self._device, self._header = user32, RAWINPUT, DEVICE, ctypes.sizeof(HEADER)
        self._message, self._point = wintypes.MSG, wintypes.POINT
        self._on_event, self._reader = on_event, Reader()
        self._stop = threading.Event()
        # HWND_MESSAGE: a window that is never shown and only receives messages.
        self._window = user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, ctypes.c_void_p(-3), None, None, None)
        if not self._window:
            raise EventHubError(f"no window for input reports (error {ctypes.get_last_error()})")
        if not self._register(_RIDEV_INPUTSINK, self._window):
            code = ctypes.get_last_error()
            user32.DestroyWindow(self._window)
            raise EventHubError(f"Windows did not register the input listener (error {code})")

    def _register(self, flags: int, window: int | None) -> bool:
        # Usage page 1: usage 2 is a mouse, usage 6 a keyboard.
        devices = (self._device * 2)(self._device(1, 2, flags, window), self._device(1, 6, flags, window))
        return bool(self._user32.RegisterRawInputDevices(devices, 2, ctypes.sizeof(self._device)))

    def _read(self, handle: int) -> None:
        raw = self._raw()
        size = ctypes.c_uint(ctypes.sizeof(raw))
        if self._user32.GetRawInputData(handle, _RID_INPUT, ctypes.byref(raw), ctypes.byref(size),
                                        self._header) in (0, 0xFFFFFFFF):
            return
        device, keycode = int(raw.header.device or 0), 0
        if raw.header.kind == _MOUSE:
            mouse = raw.data.mouse
            events = self._reader.mouse(device, mouse.flags, mouse.buttons, mouse.dx, mouse.dy, mouse.extra)
        elif raw.header.kind == _KEYBOARD:
            keyboard = raw.data.keyboard
            keycode = int(keyboard.vkey)
            events = self._reader.key(device, keycode, keyboard.flags, keyboard.extra)
        else:
            return
        if not events:
            return
        point = self._point()
        self._user32.GetCursorPos(ctypes.byref(point))
        for kind, tag in events:
            self._on_event(InputEvent(kind=kind, point=(float(point.x), float(point.y)), flags=0,
                                      time=time.monotonic(), keycode=keycode), tag)

    def run(self) -> None:
        message = self._message()
        while not self._stop.is_set() and self._user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            if message.message == WM_INPUT:
                try:
                    self._read(message.lParam)
                except Exception:
                    _log.debug("an input report could not be read", exc_info=True)
            self._user32.DispatchMessageW(ctypes.byref(message))

    def wake(self) -> None:
        self._stop.set()
        self._user32.PostMessageW(self._window, WM_APP, 0, 0)

    def reenable(self) -> None:
        """Nothing to do: Windows does not switch raw input off."""

    def close(self) -> None:
        self._stop.set()
        window, self._window = self._window, None
        if window:
            self._register(_RIDEV_REMOVE, None)
            self._user32.DestroyWindow(window)


class _Driver:
    def open_tap(self, kinds: frozenset[int], on_event: Callable[[InputEvent, int], None],
                 on_disabled: Callable[[int], None]) -> _Listener:
        if sys.platform != "win32":
            raise EventHubError("raw input is a part of Windows", code="unsupported_platform")
        return _Listener(on_event)


_HUB = EventHub(_Driver())


def subscribe(kinds: Iterable[int], callback: Callable[[InputEvent], None]) -> event_hub.Subscription:
    """Report what the person does with mouse and keyboard, on a thread of the hub, until the subscription closes."""
    return _HUB.subscribe(kinds, callback)


__all__ = ["MOVE_COUNTS", "Reader", "VK_ESCAPE", "VK_RETURN", "VK_SPACE", "subscribe"]
