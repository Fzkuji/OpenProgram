"""Input to one window at points of the screen, for Live Control, which works from a picture of a whole display.

``computer_use`` names a window it has read and points of that window's
screenshot. Live Control has a window under a point of the screen and no
such state, so these methods make one for the window and use the same
actions: posted messages where the window takes them, real input with the
window brought forward for the step where it does not
(:meth:`PointInput.needs_front` tells which before anything is sent).
"""
from __future__ import annotations

from typing import Any

from ..cross_platform.base import ComputerUseError
from . import win32
from .win32 import WindowState, _class, _is_edit, _pid, _rect, _text

_ES_PASSWORD = 0x20


class PointInput:
    """Clicks, drags, scrolls, text and keys for a window handle."""

    def _at_window(self, hwnd: int) -> WindowState:
        x, y, width, height = _rect(hwnd)
        if width <= 0 or height <= 0:
            raise ComputerUseError("the window has closed")
        return WindowState(pid=_pid(hwnd), window_title=_text(hwnd), window_id=hwnd, origin=(x, y),
                           size=(width, height), scale=1.0, has_screenshot=True)

    @staticmethod
    def _inside(state: WindowState, point: tuple[float, float]) -> dict[str, float]:
        return {"x": float(point[0]) - state.origin[0], "y": float(point[1]) - state.origin[1]}

    def needs_front(self, hwnd: int, verb: str, chord: str = "") -> bool:
        """Whether a step reaches this window only as real input, for which the window comes forward."""
        if verb in ("move", "scroll"):
            return False
        # A shortcut is read from the keyboard's state, which posted messages do not change.
        if verb == "press" and "+" in chord.strip("+"):
            return True
        return self._foreground_only(WindowState(pid=0, window_title="", window_id=hwnd))

    def focus_is_password(self, hwnd: int) -> bool:
        """Whether the control that has the keyboard inside this window is the system's password field."""
        focused = self._focus_hwnd(WindowState(pid=0, window_title="", window_id=hwnd))
        return _is_edit(focused) and bool(win32._user32().GetWindowLongW(focused, -16) & _ES_PASSWORD)

    def move_point(self, hwnd: int, point: tuple[float, float]) -> None:
        """Send a mouse-moved message to the child under the given screen point."""
        state = self._at_window(hwnd)
        self._do_hover(None, state, {**self._inside(state, point), "seconds": 0.05})

    def click_point(self, hwnd: int, point: tuple[float, float], button: str = "left", count: int = 1,
                    modifiers: str = "") -> None:
        state = self._at_window(hwnd)
        self._do_click(None, state, {**self._inside(state, point), "mouse_button": button, "click_count": count,
                                     "modifiers": modifiers})

    def press_element(self, element: Any) -> bool:
        """Press a control through UI Automation, without the pointer and without bringing its window forward."""
        win32._uia()
        return bool(element is not None and self._press(element))

    def drag_points(self, hwnd: int, start: tuple[float, float], end: tuple[float, float]) -> None:
        state = self._at_window(hwnd)
        to = self._inside(state, end)
        self._do_drag(None, state, {**self._inside(state, start), "to_x": to["x"], "to_y": to["y"]})

    def scroll_point(self, hwnd: int, point: tuple[float, float], direction: str, pixels: float) -> None:
        state = self._at_window(hwnd)
        self._do_scroll(None, state, {**self._inside(state, point), "direction": direction, "pixels": pixels})

    def type_into(self, hwnd: int, text: str) -> None:
        self._do_type_text(None, self._at_window(hwnd), {"text": text})

    def press_in(self, hwnd: int, chord: str) -> None:
        self._do_press_key(None, self._at_window(hwnd), {"key": chord})


__all__ = ["PointInput"]
