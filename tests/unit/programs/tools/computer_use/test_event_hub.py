"""Unit tests for the shared macOS listen-only CGEventTap hub (Work Order C4)."""
from __future__ import annotations

import logging
import threading
from typing import Callable

import pytest

from openprogram.programs.tools.computer_use.computer_use.desktop.macos import event_hub
from openprogram.programs.tools.computer_use.computer_use.desktop.macos.skylight import (
    LIVE_CONTROL_EVENT_USER_DATA,
    SYNTHETIC_EVENT_USER_DATA,
)


class _FakeTapHandle:
    """In-memory tap source driven by unit tests without macOS Quartz."""

    def __init__(
        self,
        kinds: frozenset[int],
        on_event: Callable[[event_hub.InputEvent, int], None],
        on_disabled: Callable[[int], None],
    ) -> None:
        self.kinds = kinds
        self.on_event = on_event
        self.on_disabled = on_disabled
        self.stop_event = threading.Event()
        self.reenabled_count = 0
        self.closed = False
        self.thread_id: int | None = threading.get_ident()

    def run(self) -> None:
        self.stop_event.wait(timeout=5.0)

    def wake(self) -> None:
        self.stop_event.set()

    def reenable(self) -> None:
        self.reenabled_count += 1

    def close(self) -> None:
        self.closed = True
        self.stop_event.set()

    def emit(self, ev: event_hub.InputEvent, *, user_data: int = 0) -> None:
        self.on_event(ev, user_data)

    def trigger_disabled(self, kind: int) -> None:
        self.on_disabled(kind)


class _FakeTapDriver:
    def __init__(self, *, fail_code: str | None = None) -> None:
        self.fail_code = fail_code
        self.taps: list[_FakeTapHandle] = []
        self._lock = threading.Lock()

    def open_tap(
        self,
        kinds: frozenset[int],
        on_event: Callable[[event_hub.InputEvent, int], None],
        on_disabled: Callable[[int], None],
    ) -> _FakeTapHandle:
        if self.fail_code is not None:
            raise event_hub.EventHubError(self.fail_code, code=self.fail_code)
        handle = _FakeTapHandle(kinds, on_event, on_disabled)
        with self._lock:
            self.taps.append(handle)
        return handle

    @property
    def current(self) -> _FakeTapHandle:
        with self._lock:
            return self.taps[-1]


def test_single_tap_fans_out_to_multiple_subscribers_and_filters_synthetic():
    driver = _FakeTapDriver()
    hub = event_hub.EventHub(driver=driver)
    got_a: list[event_hub.InputEvent] = []
    got_b: list[event_hub.InputEvent] = []

    sub_a = hub.subscribe(frozenset({event_hub.LEFT_MOUSE_DOWN, event_hub.KEY_DOWN}), got_a.append)
    sub_b = hub.subscribe(frozenset({event_hub.LEFT_MOUSE_DOWN, event_hub.SCROLL_WHEEL}), got_b.append)
    try:
        # Mask grew from {1, 10} -> {1, 10, 22}, rebuilding on the SAME single thread.
        assert len(driver.taps) == 2
        assert driver.taps[0].closed is True
        assert driver.taps[1].kinds == frozenset({
            event_hub.LEFT_MOUSE_DOWN,
            event_hub.KEY_DOWN,
            event_hub.SCROLL_WHEEL,
        })
        assert driver.taps[0].thread_id == driver.taps[1].thread_id

        click = event_hub.InputEvent(
            kind=event_hub.LEFT_MOUSE_DOWN,
            point=(120.0, 240.0),
            flags=0,
            time=1.0,
            clicks=1,
        )
        key = event_hub.InputEvent(
            kind=event_hub.KEY_DOWN,
            point=(120.0, 240.0),
            flags=0,
            time=1.1,
            keycode=53,
        )
        scroll = event_hub.InputEvent(
            kind=event_hub.SCROLL_WHEEL,
            point=(120.0, 240.0),
            flags=0,
            time=1.2,
            dy=-3,
        )

        # Synthetic OpenProgram events (OPCU and OPLC) are dropped for ALL subscribers.
        driver.current.emit(click, user_data=SYNTHETIC_EVENT_USER_DATA)
        driver.current.emit(key, user_data=LIVE_CONTROL_EVENT_USER_DATA)
        driver.current.emit(scroll, user_data=SYNTHETIC_EVENT_USER_DATA)
        assert got_a == []
        assert got_b == []

        # Real user events are fanned out only to matching subscribers.
        driver.current.emit(click, user_data=0)
        driver.current.emit(key, user_data=0)
        driver.current.emit(scroll, user_data=0)
        assert got_a == [click, key]
        assert got_b == [click, scroll]
    finally:
        sub_a.close()
        sub_b.close()

    assert driver.current.closed is True
    assert hub.is_running is False


def test_closing_one_subscriber_keeps_other_running_and_rebuilds_mask():
    driver = _FakeTapDriver()
    hub = event_hub.EventHub(driver=driver)
    got_a: list[event_hub.InputEvent] = []
    got_b: list[event_hub.InputEvent] = []

    sub_a = hub.subscribe(frozenset({event_hub.KEY_DOWN}), got_a.append)
    sub_b = hub.subscribe(frozenset({event_hub.KEY_DOWN, event_hub.SCROLL_WHEEL}), got_b.append)
    try:
        first_tid = driver.taps[0].thread_id
        sub_b.close()

        # Hub stays alive on the same thread, narrowed back to {KEY_DOWN}.
        assert hub.is_running is True
        assert driver.current.kinds == frozenset({event_hub.KEY_DOWN})
        assert driver.current.thread_id == first_tid

        ev = event_hub.InputEvent(kind=event_hub.KEY_DOWN, point=(0.0, 0.0), flags=0, time=2.0, keycode=36)
        driver.current.emit(ev, user_data=0)
        assert got_a == [ev]
        assert got_b == []
    finally:
        sub_a.close()

    # Closing last subscriber stops the listener thread cleanly.
    assert hub.is_running is False
    assert driver.current.closed is True


def test_subscriber_exception_does_not_affect_other_subscribers():
    driver = _FakeTapDriver()
    hub = event_hub.EventHub(driver=driver)
    received: list[event_hub.InputEvent] = []

    def bad_cb(_ev: event_hub.InputEvent) -> None:
        raise RuntimeError("subscriber blew up")

    sub_bad = hub.subscribe(frozenset({event_hub.KEY_DOWN}), bad_cb)
    sub_good = hub.subscribe(frozenset({event_hub.KEY_DOWN}), received.append)
    try:
        ev = event_hub.InputEvent(kind=event_hub.KEY_DOWN, point=(1.0, 2.0), flags=0, time=3.0, keycode=53)
        driver.current.emit(ev, user_data=0)
        assert received == [ev]
    finally:
        sub_bad.close()
        sub_good.close()


def test_tap_disabled_reenables_and_logs_once(caplog: pytest.LogCaptureFixture):
    driver = _FakeTapDriver()
    hub = event_hub.EventHub(driver=driver)
    got: list[event_hub.InputEvent] = []

    with caplog.at_level(logging.WARNING, logger=event_hub.__name__):
        sub = hub.subscribe(frozenset({event_hub.KEY_DOWN}), got.append)
        try:
            driver.current.trigger_disabled(event_hub.TAP_DISABLED_BY_TIMEOUT)
            driver.current.trigger_disabled(event_hub.TAP_DISABLED_BY_USER_INPUT)
            assert driver.current.reenabled_count == 2
        finally:
            sub.close()

    disabled_warnings = [rec for rec in caplog.records if "disabled" in rec.getMessage().lower()]
    assert len(disabled_warnings) == 1


def test_startup_failure_cleans_up_without_leaving_running_thread():
    driver = _FakeTapDriver(fail_code="accessibility_denied")
    hub = event_hub.EventHub(driver=driver)

    with pytest.raises(event_hub.EventHubError) as exc_info:
        hub.subscribe(frozenset({event_hub.KEY_DOWN}), lambda _ev: None)

    assert exc_info.value.code == "accessibility_denied"
    assert hub.is_running is False


def test_mac_tap_driver_copies_fields_filters_synthetic_and_handles_disabled(monkeypatch):
    import sys
    from types import SimpleNamespace

    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.skylight import (
        FIELD_EVENT_SOURCE_USER_DATA,
    )

    monkeypatch.setattr(sys, "platform", "darwin")

    captured: dict[str, object] = {}
    enabled_calls: list[tuple[object, bool]] = []
    invalidated: list[object] = []

    fake_cg = SimpleNamespace(
        kCGSessionEventTap=1,
        kCGHeadInsertEventTap=0,
        kCGEventTapOptionListenOnly=1,
        kCFRunLoopCommonModes="common",
        kCFRunLoopDefaultMode="default",
        CGEventTapCreate=lambda _loc, _place, _opts, mask, cb, _ref: (
            captured.update(mask=mask, cb=cb) or "fake-tap"
        ),
        CFMachPortCreateRunLoopSource=lambda _a, _tap, _o: "fake-source",
        CFRunLoopGetCurrent=lambda: "fake-loop",
        CFRunLoopAddSource=lambda _loop, _src, _mode: None,
        CFRunLoopRemoveSource=lambda _loop, _src, _mode: None,
        CFRunLoopStop=lambda _loop: None,
        CGEventTapEnable=lambda tap, on: enabled_calls.append((tap, bool(on))),
        CFMachPortInvalidate=lambda tap: invalidated.append(tap),
        CGEventGetIntegerValueField=lambda ev, field: ev.get(field, 0),
        CGEventGetLocation=lambda ev: SimpleNamespace(x=ev.get("x", 0.0), y=ev.get("y", 0.0)),
        CGEventGetFlags=lambda ev: ev.get("flags", 0),
        CGEventKeyboardGetUnicodeString=lambda ev, _n, _a, _b: (len(ev.get("text", "")), ev.get("text", "")),
    )
    fake_ax = SimpleNamespace(AXIsProcessTrusted=lambda: True)
    monkeypatch.setattr(frameworks._Frameworks, "get", classmethod(lambda cls: (None, fake_ax, fake_cg, None)))

    received: list[tuple[event_hub.InputEvent, int]] = []
    disabled: list[int] = []
    driver = event_hub._MacTapDriver()
    handle = driver.open_tap(
        frozenset({event_hub.LEFT_MOUSE_DOWN, event_hub.KEY_DOWN, event_hub.SCROLL_WHEEL}),
        lambda ev, tag: received.append((ev, tag)),
        disabled.append,
    )
    try:
        cb = captured["cb"]
        assert callable(cb)
        # Disabled events route to on_disabled.
        cb(None, event_hub.TAP_DISABLED_BY_TIMEOUT, {}, None)
        assert disabled == [event_hub.TAP_DISABLED_BY_TIMEOUT]

        # Synthetic events are dropped inside the C callback before InputEvent creation.
        cb(None, event_hub.KEY_DOWN, {FIELD_EVENT_SOURCE_USER_DATA: SYNTHETIC_EVENT_USER_DATA, 9: 53}, None)
        cb(None, event_hub.LEFT_MOUSE_DOWN, {FIELD_EVENT_SOURCE_USER_DATA: LIVE_CONTROL_EVENT_USER_DATA, 1: 1}, None)
        assert received == []

        # Real click, key, and scroll events are copied accurately.
        cb(None, event_hub.LEFT_MOUSE_DOWN, {"x": 12.5, "y": 34.5, "flags": 256, 1: 2}, None)
        cb(None, event_hub.KEY_DOWN, {"x": 1.0, "y": 2.0, "flags": 0, 9: 53, "text": "\x1b"}, None)
        cb(None, event_hub.SCROLL_WHEEL, {"x": 5.0, "y": 6.0, "flags": 0, 11: -3, 12: 1}, None)

        assert len(received) == 3
        click_ev, _ = received[0]
        assert click_ev.kind == event_hub.LEFT_MOUSE_DOWN
        assert click_ev.point == (12.5, 34.5)
        assert click_ev.clicks == 2
        key_ev, _ = received[1]
        assert key_ev.keycode == 53 and key_ev.text == "\x1b"
        scroll_ev, _ = received[2]
        assert scroll_ev.dy == -3 and scroll_ev.dx == 1
    finally:
        handle.close()

    assert ("fake-tap", True) in enabled_calls
    assert ("fake-tap", False) in enabled_calls
    assert invalidated == ["fake-tap"]

