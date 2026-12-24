"""Text spoken or rewritten with the App's dictation box, written at the cursor of the X11 window in front.

The focused element is read through AT-SPI. The text goes into it through
its editable text interface where it has one, else as keys or a paste from
the whole-screen driver (:mod:`.screen`). After a paste the element is
read again: one that says it is unchanged took nothing, and the answer
says so.

A terminal takes typed characters only: its paste key is not Ctrl+V, and
a line break would run a command, so text with line breaks is left to the
App, which copies it. Under Wayland one program cannot write into another
(``x11.support`` says so) and this module is not used.
"""
from __future__ import annotations

import ctypes
import time
from typing import Any, Callable

from ..cross_platform.base import ComputerUseError
from . import screen, x11

MAX_SELECTION_CHARS = 20_000
MAX_TEXT_CHARS = 100_000
#: How long the keys of the shortcut may stay down: typed text would combine with them.
RELEASE_SECONDS = 3.0

_MODIFIER_NAMES = ("Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R", "Super_L", "Super_R", "Meta_L")
#: Electron's key names as X11 spells them.
_NAMED_KEYS = {"space": "space", "tab": "Tab", "enter": "Return", "return": "Return", "backspace": "BackSpace",
               "delete": "Delete", "insert": "Insert", "escape": "Escape", "esc": "Escape", "home": "Home",
               "end": "End", "pageup": "Prior", "pagedown": "Next", "left": "Left", "up": "Up", "right": "Right",
               "down": "Down", "plus": "plus", **{f"f{number}": f"F{number}" for number in range(1, 25)}}


def _system() -> screen.System:
    return screen.backend()._system


class _Keys:
    """Which keys are held down, asked of the X server (``XQueryKeymap``)."""

    def __init__(self) -> None:
        self._lib = screen._xlib()
        self._display = self._lib.XOpenDisplay(None) if self._lib is not None else None
        if self._display:
            self._lib.XStringToKeysym.restype, self._lib.XStringToKeysym.argtypes = ctypes.c_ulong, [ctypes.c_char_p]
            self._lib.XKeysymToKeycode.restype = ctypes.c_ubyte
            self._lib.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            self._lib.XQueryKeymap.argtypes = [ctypes.c_void_p, ctypes.c_char * 32]

    def codes(self, names) -> list[int]:
        if not self._display:
            return []
        symbols = (self._lib.XStringToKeysym(name.encode()) for name in names)
        return [code for symbol in symbols if symbol and (code := self._lib.XKeysymToKeycode(self._display, symbol))]

    def down(self, codes: list[int]) -> bool:
        if not self._display:
            return False
        state = (ctypes.c_char * 32)()
        self._lib.XQueryKeymap(self._display, state)
        held = bytes(state)
        return any(held[code // 8] & (1 << (code % 8)) for code in codes)

    def __del__(self) -> None:
        if getattr(self, "_display", None):
            self._lib.XCloseDisplay(self._display)
            self._display = None


def key_state(key: str) -> Callable[[], bool] | None:
    """A reading of whether ``key``, the last part of an Electron accelerator, is held down; None for another key."""
    name = key.strip().lower()
    # A letter, a digit or an ASCII punctuation mark has its character code as its X11 key symbol.
    symbol = _NAMED_KEYS.get(name)
    keys = _Keys()
    if symbol is None and len(name) == 1 and name.isascii() and keys._display:
        code = int(keys._lib.XKeysymToKeycode(keys._display, ord(name)))
        codes = [code] if code else []
    else:
        codes = keys.codes([symbol]) if symbol else []
    return (lambda: keys.down(codes)) if codes else None


def _keys_released(seconds: float) -> bool:
    keys = _Keys()
    codes = keys.codes(_MODIFIER_NAMES)
    until = time.monotonic() + seconds
    while keys.down(codes):
        if time.monotonic() >= until:
            return False
        time.sleep(0.03)
    return True


def _role(element) -> str:
    try:
        return str(element.get_role_name() or "").lower()
    except Exception:  # noqa: BLE001 - an element that went away has no role
        return ""


def _refusal(element) -> str:
    """Why nothing may be typed into ``element``; "" when it may."""
    if element is None:
        return "unreadable"
    role = _role(element)
    if role == x11._SECURE:
        return "password"
    if role == "terminal":
        return ""
    try:
        return "" if element.get_state_set().contains(x11._atspi().StateType.EDITABLE) else "not-text"
    except Exception:  # noqa: BLE001 - an element that went away takes no text
        return "unreadable"


def _selected(element) -> str:
    try:
        text = x11._atspi().Text
        if int(text.get_n_selections(element)) < 1:
            return ""
        chosen = text.get_selection(element, 0)
        return str(text.get_text(element, chosen.start_offset, chosen.end_offset) or "")
    except Exception:  # noqa: BLE001 - an element without the text interface has no selection to report
        return ""


def selection_boxes() -> list[tuple[float, ...]]:
    """Where the selection is on the screen, as one ``(x, y, width, height)``; empty when the program does not say."""
    element = _system()._focused_accessible()
    if element is None:
        return []
    atspi = x11._atspi()
    if int(atspi.Text.get_n_selections(element)) < 1:
        return []
    chosen = atspi.Text.get_selection(element, 0)
    box = atspi.Text.get_range_extents(element, chosen.start_offset, chosen.end_offset, atspi.CoordType.SCREEN)
    return [(box.x, box.y, box.width, box.height)]


def _content(element) -> tuple[int, int] | None:
    """The length and the caret, which tell a changed field from an unchanged one; ``None`` when it has none."""
    try:
        text = x11._atspi().Text
        return int(text.get_character_count(element)), int(text.get_caret_offset(element))
    except Exception:  # noqa: BLE001 - as above
        return None


def target() -> dict[str, Any]:
    """``{window, app, selection, selection_too_long, refused}`` of the window in front."""
    active = _system().active_window()
    if not active or not active[0]:
        return {"window": 0, "app": "", "selection": "", "selection_too_long": False, "refused": "no-window"}
    owner = screen.backend()._owner_from_window(active[1], active[2])
    element = _system()._focused_accessible()
    refused = _refusal(element)
    selected = "" if refused == "password" or element is None else _selected(element)
    too_long = len(selected) > MAX_SELECTION_CHARS
    return {"window": int(active[0]), "app": owner.label, "selection": "" if too_long else selected,
            "selection_too_long": too_long, "refused": refused}


def insert(text: str, *, window: int = 0, selection: str = "", paste: bool = False) -> dict[str, Any]:
    """Write ``text`` at the cursor: ``{inserted, reason}``. ``window`` and ``selection`` are those of :func:`target`."""
    from openprogram.host._platform import front

    text = text.replace("\r\n", "\n").replace("\r", "\n")

    def refused(reason: str) -> dict[str, Any]:
        return {"inserted": False, "reason": reason}

    if not text or len(text) > MAX_TEXT_CHARS:
        return refused("length")
    if not _keys_released(RELEASE_SECONDS):
        return refused("keys-held")
    system = _system()

    def in_front() -> int:
        active = system.active_window()
        return int(active[0]) if active else 0

    with front.forward():
        if window and in_front() != window:
            x11._x("windowactivate", "--sync", window, check=False, timeout=3)
        found = in_front()
        if not found or (window and found != window):
            return refused("no-window")
        element = system._focused_accessible()
        if reason := _refusal(element):
            return refused(reason)
        if selection and _selected(element) != selection:
            return refused("selection-changed")
        try:
            if _role(element) == "terminal":
                if paste or "\n" in text:
                    return refused("not-pasted")
                system.xdotool("type", "--clearmodifiers", "--delay", 8, "--", text, timeout=60)
            elif not system.insert_text(text):
                if not paste and "\n" not in text and text.isascii():
                    system.xdotool("type", "--clearmodifiers", "--delay", 8, "--", text, timeout=60)
                else:
                    before = _content(element)
                    screen.backend().paste(text)
                    if before is not None and _content(element) == before:
                        return refused("not-pasted")
        except ComputerUseError:
            return refused("blocked")
    return {"inserted": True, "reason": ""}


__all__ = ["insert", "key_state", "selection_boxes", "target"]
