"""Shared listen-only macOS CGEventTap hub for Live Control and workflow recording.

Both Live Control (Esc x2 emergency stop, physical takeover) and workflow recording
run inside the Worker process. Sharing one listen-only CGEventTap avoids duplicate
event taps and guarantees that synthetic events emitted by OpenProgram itself
(``kCGEventSourceUserData`` matching ``is_openprogram_synthetic``) are never delivered
to any subscriber.

``locked_use/shield.py`` (independent process) and ``host/_platform/front.py``
(intercepting tap) intentionally keep their own taps and are not merged here.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import sys
import threading
import time
from typing import Callable, Iterable, Protocol

from .skylight import FIELD_EVENT_SOURCE_USER_DATA, is_openprogram_synthetic

_log = logging.getLogger(__name__)

# Quartz CGEventType integer values so this module imports cleanly off macOS.
LEFT_MOUSE_DOWN = 1
RIGHT_MOUSE_DOWN = 3
MOUSE_MOVED = 5
LEFT_MOUSE_DRAGGED = 6
RIGHT_MOUSE_DRAGGED = 7
KEY_DOWN = 10
SCROLL_WHEEL = 22
OTHER_MOUSE_DOWN = 25
OTHER_MOUSE_DRAGGED = 27

TAP_DISABLED_BY_TIMEOUT = 0xFFFFFFFE
TAP_DISABLED_BY_USER_INPUT = 0xFFFFFFFF
TAP_DISABLED_KINDS = frozenset({TAP_DISABLED_BY_TIMEOUT, TAP_DISABLED_BY_USER_INPUT})

_MOUSE_DOWN_KINDS = frozenset({LEFT_MOUSE_DOWN, RIGHT_MOUSE_DOWN, OTHER_MOUSE_DOWN})
_CLICK_STATE = 1       # kCGMouseEventClickState
_KEYCODE = 9           # kCGKeyboardEventKeycode
_SCROLL_Y = 11         # kCGScrollWheelEventDeltaAxis1
_SCROLL_X = 12         # kCGScrollWheelEventDeltaAxis2


@dataclass(frozen=True)
class InputEvent:
    """One non-synthetic physical input event copied from the listen-only tap."""

    kind: int
    point: tuple[float, float]
    flags: int
    time: float
    keycode: int = 0
    text: str = ""
    clicks: int = 0
    dx: int = 0
    dy: int = 0


class EventHubError(RuntimeError):
    """Raised when the shared input tap cannot be started."""

    def __init__(self, message: str, *, code: str = "tap_unavailable") -> None:
        super().__init__(message)
        self.code = code


class _TapHandle(Protocol):
    """One active tap generation owned exclusively by the hub's listener thread."""

    def run(self) -> None: ...
    def wake(self) -> None: ...
    def reenable(self) -> None: ...
    def close(self) -> None: ...


class _TapDriver(Protocol):
    """Factory that creates a listen-only tap for ``kinds`` on the hub thread."""

    def open_tap(
        self,
        kinds: frozenset[int],
        on_event: Callable[[InputEvent, int], None],
        on_disabled: Callable[[int], None],
    ) -> _TapHandle: ...


class _MacTapHandle:
    """CoreGraphics listen-only CGEventTap running on the hub thread's CFRunLoop."""

    def __init__(self, cg, tap, loop, source) -> None:
        self._cg = cg
        self._tap = tap
        self._loop = loop
        self._source = source
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._closed = False

    def run(self) -> None:
        while not self._stop.is_set():
            self._cg.CFRunLoopRunInMode(self._cg.kCFRunLoopDefaultMode, 0.25, False)

    def wake(self) -> None:
        self._stop.set()
        with self._lock:
            loop = self._loop
        if loop is not None:
            try:
                self._cg.CFRunLoopStop(loop)
            except Exception:
                _log.debug("CFRunLoopStop failed while waking event hub", exc_info=True)

    def reenable(self) -> None:
        with self._lock:
            tap = None if self._closed else self._tap
        if tap is not None:
            try:
                self._cg.CGEventTapEnable(tap, True)
            except Exception:
                _log.debug("CGEventTapEnable failed while re-enabling event hub", exc_info=True)

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            if self._closed:
                return
            self._closed = True
            tap = self._tap
            loop = self._loop
            source = self._source
            self._tap = None
            self._loop = None
            self._source = None
        if tap is not None:
            try:
                self._cg.CGEventTapEnable(tap, False)
                self._cg.CFMachPortInvalidate(tap)
            except Exception:
                _log.debug("CGEventTap cleanup failed", exc_info=True)
        if loop is not None and source is not None:
            try:
                self._cg.CFRunLoopRemoveSource(loop, source, self._cg.kCFRunLoopCommonModes)
            except Exception:
                _log.debug("CFRunLoopRemoveSource failed", exc_info=True)
        if loop is not None:
            try:
                self._cg.CFRunLoopStop(loop)
            except Exception:
                _log.debug("CFRunLoopStop failed during close", exc_info=True)


class _MacTapDriver:
    """Creates real macOS listen-only CGEventTaps on the caller's thread."""

    def open_tap(
        self,
        kinds: frozenset[int],
        on_event: Callable[[InputEvent, int], None],
        on_disabled: Callable[[int], None],
    ) -> _MacTapHandle:
        if sys.platform != "darwin":
            raise EventHubError("event hub requires macOS", code="unsupported_platform")
        from .frameworks import _Frameworks

        _, ax, cg, _ = _Frameworks.get()
        if not ax.AXIsProcessTrusted():
            raise EventHubError("accessibility_denied", code="accessibility_denied")

        mask = 0
        for kind in kinds:
            mask |= 1 << int(kind)

        def callback(_proxy, kind, event, _refcon):
            try:
                etype = int(kind)
                if etype in TAP_DISABLED_KINDS:
                    on_disabled(etype)
                    return event
                user_data = int(cg.CGEventGetIntegerValueField(event, FIELD_EVENT_SOURCE_USER_DATA))
                if is_openprogram_synthetic(user_data):
                    return event
                pt = cg.CGEventGetLocation(event)
                flags = int(cg.CGEventGetFlags(event))
                keycode = 0
                text = ""
                clicks = 0
                dx = 0
                dy = 0
                if etype in _MOUSE_DOWN_KINDS:
                    clicks = int(cg.CGEventGetIntegerValueField(event, _CLICK_STATE))
                elif etype == KEY_DOWN:
                    keycode = int(cg.CGEventGetIntegerValueField(event, _KEYCODE))
                    _, chars = cg.CGEventKeyboardGetUnicodeString(event, 8, None, None)
                    text = chars or ""
                elif etype == SCROLL_WHEEL:
                    dy = int(cg.CGEventGetIntegerValueField(event, _SCROLL_Y))
                    dx = int(cg.CGEventGetIntegerValueField(event, _SCROLL_X))
                copied = InputEvent(
                    kind=etype,
                    point=(float(pt.x), float(pt.y)),
                    flags=flags,
                    time=time.monotonic(),
                    keycode=keycode,
                    text=text,
                    clicks=clicks,
                    dx=dx,
                    dy=dy,
                )
                on_event(copied, user_data)
            except Exception:
                _log.debug("event hub callback failed", exc_info=True)
            return event

        tap = cg.CGEventTapCreate(
            cg.kCGSessionEventTap,
            cg.kCGHeadInsertEventTap,
            cg.kCGEventTapOptionListenOnly,
            mask,
            callback,
            None,
        )
        if tap is None:
            raise EventHubError("tap_unavailable", code="tap_unavailable")
        source = cg.CFMachPortCreateRunLoopSource(None, tap, 0)
        loop = cg.CFRunLoopGetCurrent()
        cg.CFRunLoopAddSource(loop, source, cg.kCFRunLoopCommonModes)
        cg.CGEventTapEnable(tap, True)
        return _MacTapHandle(cg, tap, loop, source)


@dataclass
class _Subscriber:
    sub_id: int
    kinds: frozenset[int]
    callback: Callable[[InputEvent], None]


class Subscription:
    """Handle returned by :func:`subscribe`; call :meth:`close` to unsubscribe."""

    def __init__(self, hub: "EventHub", sub_id: int, kinds: frozenset[int]) -> None:
        self._hub = hub
        self._sub_id = sub_id
        self.kinds = kinds
        self._closed = False
        self._lock = threading.Lock()

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._hub._unsubscribe(self._sub_id)

    def __enter__(self) -> "Subscription":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


class EventHub:
    """Single-thread listen-only input tap multiplexer with synthetic-event filtering."""

    def __init__(self, driver: _TapDriver | None = None) -> None:
        self._driver: _TapDriver = driver or _MacTapDriver()
        self._op_lock = threading.RLock()
        self._lock = threading.Lock()
        self._subscribers: dict[int, _Subscriber] = {}
        self._next_id = 1
        self._desired_kinds: frozenset[int] = frozenset()
        self._active_kinds: frozenset[int] = frozenset()
        self._thread: threading.Thread | None = None
        self._current_tap: _TapHandle | None = None
        self._waiters: list[tuple[threading.Event, list[BaseException]]] = []

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def _union_kinds_locked(self) -> frozenset[int]:
        union: set[int] = set()
        for sub in self._subscribers.values():
            union.update(sub.kinds)
        return frozenset(union)

    def subscribe(
        self,
        kinds: Iterable[int],
        callback: Callable[[InputEvent], None],
    ) -> Subscription:
        wanted = frozenset(int(k) for k in kinds)
        if not wanted:
            raise ValueError("subscribe() requires at least one event kind")

        with self._op_lock:
            wait_event: threading.Event | None = None
            error_box: list[BaseException] = []

            with self._lock:
                sub_id = self._next_id
                self._next_id += 1
                self._subscribers[sub_id] = _Subscriber(sub_id=sub_id, kinds=wanted, callback=callback)
                needed = self._union_kinds_locked()
                self._desired_kinds = needed

                if self._thread is None or not self._thread.is_alive():
                    wait_event = threading.Event()
                    error_box = []
                    self._waiters.append((wait_event, error_box))
                    thread = threading.Thread(
                        target=self._run_loop,
                        name="computer-use-event-hub",
                        daemon=True,
                    )
                    self._thread = thread
                    thread.start()
                elif needed != self._active_kinds:
                    wait_event = threading.Event()
                    error_box = []
                    self._waiters.append((wait_event, error_box))
                    tap = self._current_tap
                    if tap is not None:
                        tap.wake()

            if wait_event is not None and threading.current_thread() is not self._thread:
                completed = wait_event.wait(timeout=5.0)
                if error_box or not completed:
                    self._unsubscribe(sub_id)
                    if error_box:
                        exc = error_box[0]
                        if isinstance(exc, EventHubError):
                            raise exc
                        raise EventHubError(f"{type(exc).__name__}: {exc}", code="hub_error") from exc
                    raise EventHubError("event hub timed out starting listener", code="tap_timeout")

            return Subscription(self, sub_id, wanted)

    def _unsubscribe(self, sub_id: int) -> None:
        on_hub_thread = threading.current_thread() is self._thread
        if on_hub_thread:
            with self._lock:
                if sub_id not in self._subscribers:
                    return
                del self._subscribers[sub_id]
                needed = self._union_kinds_locked()
                self._desired_kinds = needed
                tap = self._current_tap
                if tap is not None and (not needed or needed != self._active_kinds):
                    tap.wake()
            return

        with self._op_lock:
            thread_to_join: threading.Thread | None = None
            wait_event: threading.Event | None = None

            with self._lock:
                if sub_id not in self._subscribers:
                    return
                del self._subscribers[sub_id]
                needed = self._union_kinds_locked()
                self._desired_kinds = needed
                tap = self._current_tap

                if not needed:
                    thread_to_join = self._thread
                    if tap is not None:
                        tap.wake()
                elif needed != self._active_kinds and self._thread is not None and self._thread.is_alive():
                    wait_event = threading.Event()
                    self._waiters.append((wait_event, []))
                    if tap is not None:
                        tap.wake()

            if thread_to_join is not None:
                thread_to_join.join(timeout=3.0)
                with self._lock:
                    if self._thread is thread_to_join and not self._subscribers:
                        self._thread = None
                        self._active_kinds = frozenset()
            elif wait_event is not None:
                wait_event.wait(timeout=5.0)

    def _dispatch_raw(self, event: InputEvent, user_data: int = 0) -> None:
        if user_data and is_openprogram_synthetic(user_data):
            return
        with self._lock:
            targets = [sub.callback for sub in self._subscribers.values() if event.kind in sub.kinds]
        for callback in targets:
            try:
                callback(event)
            except Exception:
                _log.debug("event hub subscriber callback failed", exc_info=True)

    def _signal_waiters(self, error: BaseException | None = None) -> None:
        with self._lock:
            waiters = self._waiters
            self._waiters = []
        for done, err_box in waiters:
            if error is not None:
                err_box.append(error)
            done.set()

    @staticmethod
    def _make_disabled_handler(tap_holder: list[_TapHandle | None]) -> Callable[[int], None]:
        disabled_logged = False

        def on_disabled(kind: int) -> None:
            nonlocal disabled_logged
            handle = tap_holder[0]
            if handle is not None:
                handle.reenable()
            if not disabled_logged:
                disabled_logged = True
                _log.warning("CGEventTap was disabled by macOS (0x%X); re-enabled", kind)

        return on_disabled

    def _run_loop(self) -> None:
        try:
            while True:
                with self._lock:
                    kinds = self._desired_kinds
                if not kinds:
                    self._signal_waiters()
                    break

                tap_holder: list[_TapHandle | None] = [None]
                on_disabled = self._make_disabled_handler(tap_holder)

                try:
                    tap = self._driver.open_tap(kinds, self._dispatch_raw, on_disabled)
                except Exception as exc:
                    with self._lock:
                        self._active_kinds = frozenset()
                        self._current_tap = None
                    self._signal_waiters(exc)
                    break

                tap_holder[0] = tap
                with self._lock:
                    self._current_tap = tap
                    self._active_kinds = kinds
                    stale = self._desired_kinds != kinds
                if not stale:
                    self._signal_waiters()

                try:
                    if not stale:
                        tap.run()
                except Exception:
                    _log.debug("event hub tap run loop exited with error", exc_info=True)
                finally:
                    with self._lock:
                        if self._current_tap is tap:
                            self._current_tap = None
                    try:
                        tap.close()
                    except Exception:
                        _log.debug("event hub tap close failed", exc_info=True)
        finally:
            self._signal_waiters()
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None
                self._active_kinds = frozenset()
                self._current_tap = None


_DEFAULT_HUB = EventHub()


def subscribe(
    kinds: Iterable[int],
    callback: Callable[[InputEvent], None],
) -> Subscription:
    """Subscribe to physical macOS input events via the shared listen-only tap.

    Events tagged by OpenProgram (``is_openprogram_synthetic``) are never delivered.
    """
    return _DEFAULT_HUB.subscribe(kinds, callback)


__all__ = [
    "EventHub",
    "EventHubError",
    "InputEvent",
    "KEY_DOWN",
    "LEFT_MOUSE_DOWN",
    "LEFT_MOUSE_DRAGGED",
    "MOUSE_MOVED",
    "OTHER_MOUSE_DOWN",
    "OTHER_MOUSE_DRAGGED",
    "RIGHT_MOUSE_DOWN",
    "RIGHT_MOUSE_DRAGGED",
    "SCROLL_WHEEL",
    "Subscription",
    "TAP_DISABLED_BY_TIMEOUT",
    "TAP_DISABLED_BY_USER_INPUT",
    "TAP_DISABLED_KINDS",
    "subscribe",
]
