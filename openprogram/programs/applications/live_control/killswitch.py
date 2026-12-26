"""Emergency stop (Esc x2) and physical human-takeover detection."""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from openprogram.programs.tools.computer_use.computer_use.desktop.macos import event_hub
from openprogram.programs.tools.computer_use.computer_use.desktop.macos.skylight import (
    LIVE_CONTROL_EVENT_USER_DATA,
    SYNTHETIC_EVENT_USER_DATA,
    is_openprogram_synthetic,
)

from . import host

_log = logging.getLogger(__name__)

LIVE_CONTROL_EVENT_TAG = LIVE_CONTROL_EVENT_USER_DATA
COMPUTER_USE_EVENT_TAG = SYNTHETIC_EVENT_USER_DATA
SYNTHETIC_EVENT_TAGS = frozenset({LIVE_CONTROL_EVENT_TAG, COMPUTER_USE_EVENT_TAG})

_ESC_KEYCODE = 53
# The Windows virtual key for Escape, as the code above. Any other key only says that the user is typing: its number
# means another key on macOS.
_WINDOWS_KEYCODES = {0x1B: _ESC_KEYCODE}
_OTHER_KEY = -1
_KEY_DOWN = event_hub.KEY_DOWN
# Left/Right/Other mouse down, moved, dragged, and scroll wheel (22).
_MOUSE_TYPES = frozenset({
    event_hub.LEFT_MOUSE_DOWN,
    event_hub.RIGHT_MOUSE_DOWN,
    event_hub.MOUSE_MOVED,
    event_hub.LEFT_MOUSE_DRAGGED,
    event_hub.RIGHT_MOUSE_DRAGGED,
    event_hub.SCROLL_WHEEL,
    event_hub.OTHER_MOUSE_DOWN,
    event_hub.OTHER_MOUSE_DRAGGED,
})
_MONITORED_KINDS = frozenset({_KEY_DOWN, *_MOUSE_TYPES})


class KillSwitch:
    """Thread-safe emergency stop latch shared by session, executor, and UI."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tripped = False
        self._reason = ""
        self._callbacks: list[Callable[[str], None]] = []

    @property
    def tripped(self) -> bool:
        with self._lock:
            return self._tripped

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    def on_trip(self, cb: Callable[[str], None]) -> None:
        with self._lock:
            self._callbacks.append(cb)

    def trip(self, reason: str = "killswitch") -> bool:
        with self._lock:
            if self._tripped:
                return False
            self._tripped = True
            self._reason = reason
            callbacks = list(self._callbacks)
        for cb in callbacks:
            try:
                cb(reason)
            except Exception:
                _log.debug("killswitch callback failed", exc_info=True)
        return True

    def reset(self) -> None:
        with self._lock:
            self._tripped = False
            self._reason = ""


class DoubleEscDetector:
    """Trips a KillSwitch when Escape is pressed twice within ``window_s``."""

    def __init__(
        self,
        killswitch: KillSwitch,
        *,
        window_s: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.killswitch = killswitch
        self.window_s = window_s
        self.clock = clock
        self._last_esc: float | None = None
        self._lock = threading.Lock()

    def record_escape(self) -> bool:
        now = self.clock()
        with self._lock:
            prev = self._last_esc
            self._last_esc = now
            tripped = prev is not None and (now - prev) <= self.window_s
        if tripped:
            self.killswitch.trip("double_escape")
        return tripped


class _ActiveSubscriptionProxy:
    """Adapter preserving ``monitor._thread.is_alive()`` checks for session teardown."""

    def __init__(self, subscription: event_hub.Subscription) -> None:
        self._subscription = subscription

    def is_alive(self) -> bool:
        return not self._subscription.closed


class PhysicalInputMonitor:
    """Hears Esc x2 and the user's use of the mouse and the keyboard, without holding up an event.

    macOS reports them through a listen-only CGEventTap, Windows through raw input.
    """

    def __init__(
        self,
        killswitch: KillSwitch,
        *,
        on_takeover: Callable[[str], None] | None = None,
        watch_takeover: Callable[[], bool] | None = None,
        is_synthetic: Callable[[int], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.killswitch = killswitch
        self.detector = DoubleEscDetector(killswitch, clock=clock)
        self.on_takeover = on_takeover
        self.watch_takeover = watch_takeover or (lambda: False)
        self.is_synthetic = is_synthetic or is_openprogram_synthetic
        self._clock = clock
        self._lock = threading.Lock()
        self._subscription: event_hub.Subscription | None = None
        self._last_input = float("-inf")
        self._last_act = float("-inf")
        self.last_error: str | None = None

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._subscription is not None and not self._subscription.closed

    @property
    def _thread(self) -> _ActiveSubscriptionProxy | None:
        with self._lock:
            sub = self._subscription
        if sub is None or sub.closed:
            return None
        return _ActiveSubscriptionProxy(sub)

    def handle_event(
        self,
        event_type: int,
        keycode: int | None = None,
        user_data: int = 0,
        *,
        point: tuple[float, float] = (0.0, 0.0),
        at: float | None = None,
    ) -> None:
        """Pure event classifier testable offline without CGEventTap."""
        if user_data and self.is_synthetic(user_data):
            return
        ts = self._clock() if at is None else float(at)
        self._last_input = ts
        if event_type != event_hub.MOUSE_MOVED:
            self._last_act = ts
        if event_type == _KEY_DOWN and keycode == _ESC_KEYCODE:
            if self.detector.record_escape():
                return
        if self.watch_takeover() and (event_type == _KEY_DOWN or event_type in _MOUSE_TYPES):
            if self.on_takeover is not None:
                self.on_takeover("physical_input")

    def quiet_seconds(self) -> float:
        """For how long the user has touched neither the mouse nor the keyboard; endless before the first time."""
        return self._clock() - self._last_input

    def acted_seconds(self) -> float:
        """For how long the user has pressed, typed and scrolled nothing, which could change the screen."""
        return self._clock() - self._last_act

    def _on_hub_event(self, ev: event_hub.InputEvent) -> None:
        keycode = ev.keycode if ev.kind == _KEY_DOWN else None
        if keycode is not None and host.windows():
            keycode = _WINDOWS_KEYCODES.get(keycode, _OTHER_KEY)
        self.handle_event(ev.kind, keycode=keycode, user_data=0, point=ev.point, at=ev.time)

    def start(self) -> bool:
        if host.windows():
            from openprogram.programs.tools.computer_use.computer_use.desktop.windows import input_events
            subscribe = input_events.subscribe
        elif host.system() == "darwin":
            subscribe = event_hub.subscribe
        else:
            return False
        with self._lock:
            if self._subscription is not None and not self._subscription.closed:
                return True
        try:
            subscription = subscribe(_MONITORED_KINDS, self._on_hub_event)
        except event_hub.EventHubError as exc:
            self.last_error = exc.code
            return False
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"[:200]
            return False
        with self._lock:
            self._subscription = subscription
            self.last_error = None
        return True

    def stop(self) -> None:
        with self._lock:
            sub = self._subscription
            self._subscription = None
        if sub is not None:
            try:
                sub.close()
            except Exception:
                _log.debug("event hub unsubscribe failed", exc_info=True)
