"""The real pointer and keyboard of a Windows computer, with keys that stay down and input that stops at once.

:class:`~.windows.screen.WindowsScreen` sends one complete step for
``computer_use``. Live Control also holds a key or a button across steps,
and a step that is under way has to end when the user takes over. Each step
therefore begins with the token of the moment it was decided in; after
:meth:`HeldScreen.release_all` every event that would press something under
an older token is refused, while the ones that let go still pass.
"""
from __future__ import annotations

from contextlib import contextmanager
import threading
from typing import Any, Iterator

from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import (
    BadArgument,
    ComputerUseError,
)
from openprogram.programs.tools.computer_use.computer_use.desktop.windows.screen import (
    BUTTON_FLAGS,
    System,
    WindowsScreen,
)

from .killswitch import LIVE_CONTROL_EVENT_TAG

_UP = sum(up for _down, up in BUTTON_FLAGS.values())


class InputEnded(ComputerUseError):
    """The user took over, paused or stopped before the step had finished."""


def _lets_go(event: tuple) -> bool:
    return bool(event[1] & _UP) if event[0] == "mouse" else bool(event[2])


class _Tokens:
    """A :class:`System` that refuses what an ended step would still press."""

    def __init__(self, system: Any) -> None:
        self._inner = system
        self._thread = threading.local()
        self.token = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @contextmanager
    def step(self, token: int) -> Iterator[None]:
        before, self._thread.token = getattr(self._thread, "token", None), token
        try:
            yield
        finally:
            self._thread.token = before

    def send(self, events: list[tuple]) -> None:
        token = getattr(self._thread, "token", None)
        if token is not None and token != self.token and not all(map(_lets_go, events)):
            raise InputEnded("stopped")
        self._inner.send(events)


class HeldScreen(WindowsScreen):
    """The whole screen's input, tagged as Live Control's, with held keys and buttons."""

    def __init__(self, system: Any = None) -> None:
        super().__init__(_Tokens(system if system is not None else System(input_tag=LIVE_CONTROL_EVENT_TAG)))
        self._held_lock = threading.Lock()
        self._held: dict[str, int] = {}
        self._button = ""

    def token(self) -> int:
        return self._system.token

    def step(self, token: int):
        """Send input in this block only while nothing has ended the step since ``token`` was read."""
        return self._system.step(token)

    @property
    def held_button(self) -> str:
        return self._button

    def hold(self, key: str) -> None:
        from openprogram.programs.tools.computer_use.computer_use.desktop.windows.win32 import VK_MODIFIERS
        vk = VK_MODIFIERS.get(str(key).strip().lower())
        if vk is None:
            raise BadArgument(f"unsupported modifier key for hold: {key!r}")
        self._check_front()
        with self._held_lock:
            self._system.send([("key", vk, False)])
            self._held[str(key)] = vk

    def release(self, key: str) -> None:
        with self._held_lock:
            vk = self._held.pop(str(key), None)
            if vk is not None:
                self._system.send([("key", vk, True)])

    def mouse_down(self, point: tuple[float, float], button: str = "left") -> None:
        self._check_point(point)
        with self._held_lock:
            self._system.send([self._move_event(point)])
            self._system.send([("mouse", BUTTON_FLAGS[button][0], 0, 0, 0)])
            self._button = button

    def mouse_up(self, point: tuple[float, float] | None = None) -> None:
        with self._held_lock:
            button, self._button = self._button, ""
            if not button:
                return
            try:
                if point is not None:
                    self._system.send([self._move_event(point)])
            finally:
                self._system.send([("mouse", BUTTON_FLAGS[button][1], 0, 0, 0)])

    def release_all(self) -> None:
        """End the step under way and let go of everything it or an earlier one holds down."""
        self._system.token += 1
        with self._held_lock:
            button, self._button = self._button, ""
            keys = list(reversed(self._held.values()))
            self._held.clear()
            if button:
                self._system.send([("mouse", BUTTON_FLAGS[button][1], 0, 0, 0)])
            for vk in keys:
                self._system.send([("key", vk, True)])


__all__ = ["HeldScreen", "InputEnded"]
