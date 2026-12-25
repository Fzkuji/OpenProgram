"""When the user has selected text with the mouse in another program: what the App's toolbar for it waits for.

The left mouse button and the pointer are read a few times a second, and only
while the App asks (:func:`watch`). No event is intercepted, so the mouse
is never slowed down, and nothing is read from a program until the button was
released after a drag or a double click. Then :func:`.dictation.target` reads
the selection, as it does for the dictation box; no key is sent and the
clipboard is not touched. A drag that selects nothing, as of a scroll bar or
of a window, leaves the selection as it was: it does not count again
(:func:`_made_by_the_mouse`).

Under Wayland one program can read neither the pointer nor another program's
selection, so :func:`support` reports it as not available there.
"""
from __future__ import annotations

import ctypes
import platform
from pathlib import PurePosixPath
from typing import Any, Callable, Iterable, NamedTuple

from . import dictation

#: How far the pointer moves with the button down before the release can end a selection.
DRAG_DISTANCE = 6
#: The longest time and the greatest distance between the clicks of a double click.
DOUBLE_CLICK_SECONDS = 0.5
DOUBLE_CLICK_DISTANCE = 6
#: How near the mouse was to a selection it made, and to the place where it made the same one before.
NEAR_SELECTION = 24


class Pointer(NamedTuple):
    down: bool
    x: int
    y: int


class Gestures:
    """Tells from readings of the pointer when text can have been selected."""

    def __init__(self) -> None:
        self.start: tuple[int, int] = (0, 0)
        self.end: tuple[int, int] = (0, 0)
        self._down = False
        self._clicked: tuple[float, int, int] | None = None

    def feed(self, pointer: Pointer, now: float) -> str:
        """``"press"``, ``"selected"`` (a drag or a double click ended) or ``""``."""
        if pointer.down == self._down:
            return ""
        self._down = pointer.down
        place = (pointer.x, pointer.y)
        if pointer.down:
            self.start = place
            return "press"
        self.end = place
        if _far(self.start, place, DRAG_DISTANCE):
            self._clicked = None
            return "selected"
        before, self._clicked = self._clicked, (now, *place)
        if before and now - before[0] <= DOUBLE_CLICK_SECONDS and not _far(before[1:], place, DOUBLE_CLICK_DISTANCE):
            return "selected"
        return ""


def _far(one: tuple[int, ...], other: tuple[int, ...], distance: int) -> bool:
    return abs(one[0] - other[0]) > distance or abs(one[1] - other[1]) > distance


def _windows_pointer() -> Callable[[], Pointer]:
    from .windows import win32
    user32 = win32._user32()
    # The state is that of the physical button, which a left-handed setting swaps.
    button = 0x02 if ctypes.windll.user32.GetSystemMetrics(23) else 0x01

    def read() -> Pointer:
        point = (ctypes.c_long * 2)()
        user32.GetCursorPos(ctypes.byref(point))
        return Pointer(bool(user32.GetAsyncKeyState(button) & 0x8000), int(point[0]), int(point[1]))

    return read


def _mac_pointer() -> Callable[[], Pointer]:
    from .macos import screen
    _, _, cg, _ = screen._frameworks()

    def read() -> Pointer:
        place = cg.CGEventGetLocation(cg.CGEventCreate(None))
        # The state of the whole login session, and its left button.
        return Pointer(bool(cg.CGEventSourceButtonState(0, 0)), int(place.x), int(place.y))

    return read


class _X11Pointer:
    """The pointer of the X server (``XQueryPointer``), on a connection of its own."""

    def __init__(self) -> None:
        from .linux import screen
        self._lib = screen._xlib()
        self._display = self._lib.XOpenDisplay(None) if self._lib is not None else None
        if self._display:
            self._lib.XQueryPointer.argtypes = [ctypes.c_void_p, ctypes.c_ulong, *([ctypes.c_void_p] * 7)]
            self._root = self._lib.XDefaultRootWindow(self._display)

    def __bool__(self) -> bool:
        return bool(self._display)

    def __call__(self) -> Pointer:
        windows = (ctypes.c_ulong * 2)()
        places = (ctypes.c_int * 4)()
        mask = ctypes.c_uint()
        self._lib.XQueryPointer(
            self._display, self._root, ctypes.byref(windows, 0), ctypes.byref(windows, ctypes.sizeof(ctypes.c_ulong)),
            *(ctypes.byref(places, i * ctypes.sizeof(ctypes.c_int)) for i in range(4)), ctypes.byref(mask))
        return Pointer(bool(mask.value & 0x100), int(places[0]), int(places[1]))  # Button1Mask

    def __del__(self) -> None:
        if getattr(self, "_display", None):
            self._lib.XCloseDisplay(self._display)
            self._display = None


def reader() -> Callable[[], Pointer] | None:
    """A reading of the left mouse button and the pointer; ``None`` where they cannot be read."""
    if dictation._system() is None:
        return None
    system = platform.system()
    if system == "Windows":
        return _windows_pointer()
    if system == "Darwin":
        return _mac_pointer()
    return _X11Pointer() or None


def support() -> dict[str, Any]:
    """``{available, reason}``: whether selections can be read here, and else why not (``wayland``, ``no-access``, ``unsupported``)."""
    if dictation._system() is None:
        return {"available": False, "reason": "wayland" if platform.system() == "Linux" else "unsupported"}
    if platform.system() == "Darwin":
        from .macos import dictation as mac
        if mac._access() is None:
            return {"available": False, "reason": "no-access"}
    return {"available": True, "reason": ""}


def front() -> tuple[int, str]:
    """The process id and the name of the program in front; ``(0, "")`` when there is none."""
    if platform.system() == "Windows":
        from .windows import front_window, win32
        hwnd = int(win32._user32().GetForegroundWindow() or 0)
        if not hwnd or win32._class(hwnd) in front_window._SHELL_CLASSES:
            return 0, ""
        return win32._window_pid(hwnd), front_window.app_name(hwnd)
    if platform.system() == "Darwin":
        from .macos import screen
    else:
        from .linux import screen
    owner = screen.backend().front()
    return (owner.pid, owner.label) if owner else (0, "")


def avoided(app: str, excluded: Iterable[str]) -> bool:
    """Whether the program's name is on the user's list or has a listed name as whole words in it: "Word" is
    "Microsoft Word", "Keeper" is "Keeper Password Manager". The letter case does not count."""
    name = f" {' '.join(app.casefold().split())} "
    return any(f" {' '.join(entry.casefold().split())} " in name for entry in excluded if entry.strip())


def _names(pid: int, app: str) -> list[str]:
    """The names a listed program can have. macOS gives an application's name in the user's language, "密码" for
    Passwords; its folder has the English one."""
    if platform.system() != "Darwin":
        return [app]
    from .macos import screen
    return [app, PurePosixPath(screen.bundle_path(pid)).stem]


def selected(exclude_pid: int = 0, excluded: Iterable[str] = ()) -> dict[str, Any] | None:
    """What is selected in the program in front, as :func:`.dictation.target` says it, with where the button
    went down (``start``) and up (``end``) in the system's own pixels.

    ``None`` without a selection, for a password field, and for the App itself
    and the programs in ``excluded``, whose selection is not read at all.
    ``None`` also when the mouse did not make this selection.
    """
    global _last
    pid, app = front()
    if not app or pid == exclude_pid or any(avoided(name, excluded) for name in _names(pid, app)):
        return None
    found = dictation.target()
    if not found or not str(found.get("selection") or "").strip():
        return None
    now = _Made(int(found["window"]), str(found["selection"]), _gestures.start, _gestures.end)
    before, _last = _last, now
    if before and before[:2] == now[:2] and not _made_by_the_mouse(now, before):
        _last = before
        return None
    return {**found, "start": list(now.start), "end": list(now.end)}


class _Made(NamedTuple):
    window: int
    selection: str
    start: tuple[int, int]
    end: tuple[int, int]


def _made_by_the_mouse(now: _Made, before: _Made) -> bool:
    """Whether the drag or double click selected the same text again, rather than leaving it selected.

    It then began or ended beside the text. Where the program does not say
    where that is, it did so at the place where the text was selected before.
    """
    if boxes := dictation.selection_boxes():
        return any(x - NEAR_SELECTION <= place[0] <= x + width + NEAR_SELECTION
                   and y - NEAR_SELECTION <= place[1] <= y + height + NEAR_SELECTION
                   for x, y, width, height in boxes for place in (now.start, now.end))
    return any(not _far(one, other, NEAR_SELECTION)
               for one in (now.start, now.end) for other in (before.start, before.end))


def current(exclude_pid: int = 0) -> dict[str, Any]:
    """``{target, reason}`` for the toolbar's shortcut: what is selected in the program in front, whatever list it
    is on, since the user asks for it there. Without a selection ``target`` is ``None`` and ``reason`` is one of
    those of :func:`support`, ``too-long``, or ``""`` when nothing is selected."""
    if not (can := support())["available"]:
        return {"target": None, "reason": can["reason"]}
    pid, app = front()
    found = dictation.target() if app and pid != exclude_pid else None
    if found and str(found.get("selection") or "").strip():
        return {"target": found, "reason": ""}
    return {"target": None, "reason": "too-long" if found and found.get("selection_too_long") else ""}


def front_pid() -> int:
    """The process id of the program in front; 0 when there is none."""
    if platform.system() == "Windows":
        from .windows import win32
        hwnd = int(win32._user32().GetForegroundWindow() or 0)
        return win32._window_pid(hwnd) if hwnd else 0
    return front()[0]


#: One App asks at a time. The state outlives a request, since a double click can span two.
_gestures = Gestures()
#: The selection the App was told of last.
_last: _Made | None = None


def watch() -> Callable[[float], str] | None:
    """A call that takes one reading and answers as :meth:`Gestures.feed`; ``None`` where nothing can be read."""
    read = reader()
    return (lambda now: _gestures.feed(read(), now)) if read is not None else None


__all__ = ["Gestures", "Pointer", "avoided", "current", "front", "front_pid", "reader", "selected", "support", "watch"]
