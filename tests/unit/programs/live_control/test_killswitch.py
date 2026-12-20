"""Unit tests for DoubleEscDetector and PhysicalInputMonitor takeover."""
from __future__ import annotations

from openprogram.programs.applications.live_control.killswitch import (
    DoubleEscDetector,
    KillSwitch,
    PhysicalInputMonitor,
)


def test_double_escape_within_window_trips_killswitch():
    now = [10.0]
    ks = KillSwitch()
    detector = DoubleEscDetector(ks, window_s=1.0, clock=lambda: now[0])

    assert detector.record_escape() is False
    assert not ks.tripped

    now[0] = 12.0  # outside 1s window
    assert detector.record_escape() is False
    assert not ks.tripped

    now[0] = 12.6  # inside 1s window
    assert detector.record_escape() is True
    assert ks.tripped and ks.reason == "double_escape"


def test_physical_input_monitor_pauses_drive_and_ignores_synthetic():
    ks = KillSwitch()
    takeovers: list[str] = []
    drive_active = [True]
    monitor = PhysicalInputMonitor(
        ks,
        on_takeover=takeovers.append,
        watch_takeover=lambda: drive_active[0],
        is_synthetic=lambda tag: tag == 999,
    )

    # Synthetic events are ignored
    monitor.handle_event(10, keycode=53, user_data=999)
    assert not takeovers and not ks.tripped

    # Physical mouse move in drive mode triggers takeover
    monitor.handle_event(5)
    assert takeovers == ["physical_input"]

    # Esc twice trips killswitch regardless of drive_active
    drive_active[0] = False
    monitor.handle_event(10, keycode=53)
    monitor.handle_event(10, keycode=53)
    assert ks.tripped and ks.reason == "double_escape"


def test_synthetic_escape_and_scroll_wheel_takeover():
    from openprogram.programs.applications.live_control import killswitch as ks_mod

    ks = KillSwitch()
    takeovers: list[str] = []
    monitor = PhysicalInputMonitor(
        ks,
        on_takeover=takeovers.append,
        watch_takeover=lambda: True,
    )
    # Two synthetic Esc presses tagged with LIVE_CONTROL_EVENT_TAG or 0x4F504355 never self-trip
    monitor.handle_event(10, keycode=53, user_data=ks_mod.LIVE_CONTROL_EVENT_TAG)
    monitor.handle_event(10, keycode=53, user_data=0x4F504355)
    assert not ks.tripped
    assert not takeovers

    # ScrollWheel (22), RightMouseDragged (7), OtherMouseDown (25), OtherMouseDragged (27) trigger takeover
    for etype in (22, 7, 25, 27):
        takeovers.clear()
        monitor.handle_event(etype, user_data=0)
        assert takeovers == ["physical_input"], f"expected takeover for event_type={etype}"


def test_physical_input_monitor_uses_shared_event_hub_for_esc_x2_and_takeover(monkeypatch):
    import sys
    import time

    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import event_hub
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.skylight import (
        LIVE_CONTROL_EVENT_USER_DATA,
        SYNTHETIC_EVENT_USER_DATA,
    )

    monkeypatch.setattr(sys, "platform", "darwin")
    active: list[tuple[frozenset[int], object]] = []
    closed = []

    class FakeSub:
        def __init__(self, kinds, cb):
            self.kinds = kinds
            self.cb = cb
            self.closed = False

        def close(self):
            self.closed = True
            closed.append(self)

    def fake_subscribe(kinds, cb):
        sub = FakeSub(kinds, cb)
        active.append((kinds, sub))
        return sub

    monkeypatch.setattr(event_hub, "subscribe", fake_subscribe)

    ks = KillSwitch()
    takeovers: list[str] = []
    monitor = PhysicalInputMonitor(ks, on_takeover=takeovers.append, watch_takeover=lambda: True)

    assert monitor.start() is True
    assert monitor.last_error is None
    assert len(active) == 1
    kinds, sub = active[0]
    assert event_hub.KEY_DOWN in kinds
    assert event_hub.SCROLL_WHEEL in kinds

    # Hub delivers non-synthetic mouse move -> triggers takeover.
    sub.cb(event_hub.InputEvent(kind=event_hub.MOUSE_MOVED, point=(10.0, 20.0), flags=0, time=1.0))
    assert takeovers == ["physical_input"]

    # Double Esc trips killswitch well under 100 ms.
    t0 = time.monotonic()
    sub.cb(event_hub.InputEvent(kind=event_hub.KEY_DOWN, point=(10.0, 20.0), flags=0, time=1.1, keycode=53))
    sub.cb(event_hub.InputEvent(kind=event_hub.KEY_DOWN, point=(10.0, 20.0), flags=0, time=1.2, keycode=53))
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert ks.tripped and ks.reason == "double_escape"
    assert elapsed_ms < 100.0

    # Direct synthetic filter still rejects both OpenProgram tags.
    assert monitor.is_synthetic(SYNTHETIC_EVENT_USER_DATA) is True
    assert monitor.is_synthetic(LIVE_CONTROL_EVENT_USER_DATA) is True

    monitor.stop()
    assert len(closed) == 1 and closed[0].closed is True


def test_physical_input_monitor_reports_event_hub_error(monkeypatch):
    import sys

    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import event_hub

    monkeypatch.setattr(sys, "platform", "darwin")

    def fail_subscribe(_kinds, _cb):
        raise event_hub.EventHubError("accessibility_denied", code="accessibility_denied")

    monkeypatch.setattr(event_hub, "subscribe", fail_subscribe)

    monitor = PhysicalInputMonitor(KillSwitch())
    assert monitor.start() is False
    assert monitor.last_error == "accessibility_denied"

