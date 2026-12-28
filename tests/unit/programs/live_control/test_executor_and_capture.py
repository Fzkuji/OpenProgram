"""Unit tests for LiveExecutor (background, drive, synthetic tags, hold/release), capture, and support()."""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest

from openprogram.programs.applications.live_control import macos_capture
from openprogram.programs.applications.live_control.commands import Command, parse_line
from openprogram.programs.applications.live_control.executor import ExecResult, LiveExecutor
from openprogram.programs.applications.live_control.frames import Frame, FrameRing
from openprogram.programs.applications.live_control.service import LiveControlService


@pytest.fixture(autouse=True)
def _isolate_locks(monkeypatch, tmp_path):
    from openprogram.programs.tools.computer_use.computer_use.routing import locks

    monkeypatch.setattr(locks, "_root", lambda: tmp_path / "locks")


def test_support_checks_specs_without_touching_frameworks_or_tcc(monkeypatch):
    def forbidden_get():
        raise AssertionError("support() must not call _Frameworks.get() or touch NSApplication/TCC")

    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks as mac_fw

    monkeypatch.setattr(mac_fw._Frameworks, "get", staticmethod(forbidden_get))
    sup = LiveControlService.support()
    assert isinstance(sup, dict)
    assert "available" in sup and "reason" in sup
    assert "capability" not in sup


def test_background_executor_window_state_multi_window_focus_and_protections(monkeypatch):
    from openprogram.host._platform import front
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import ComputerUseError
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import (
        computer as comp_mod,
        frameworks as fw_mod,
        screen as screen_mod,
        skylight as sky_mod,
    )

    focused_calls: list[tuple[int, int]] = []
    clicked_states: list[tuple[object, tuple[float, float], int]] = []
    moves = []
    dragged_calls: list[tuple[tuple[float, float], tuple[float, float]]] = []
    posted_chords: list[tuple[int, object]] = []
    secure_field = [False]
    ordinary_role = ["AXTextField"]
    other_window = [False]
    change_focus = [False]
    focused = ["normal_el"]
    inserted = []
    target_bundle = ["com.apple.Safari"]

    fake_sky = SimpleNamespace(
        available=True, next_group=lambda: 9,
        focus_without_raise=lambda pid, wid: focused_calls.append((pid, wid)) or True,
    )
    monkeypatch.setattr(sky_mod, "skylight", lambda: fake_sky)

    window_rows = [
        {
            "kCGWindowOwnerPID": 4242,
            "kCGWindowLayer": 0,
            "kCGWindowNumber": 101,
            "kCGWindowName": "Window One",
            "kCGWindowAlpha": 1.0,
            "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 500, "Height": 400},
        },
        {
            "kCGWindowOwnerPID": 4242,
            "kCGWindowLayer": 0,
            "kCGWindowNumber": 202,
            "kCGWindowName": "Window Two",
            "kCGWindowAlpha": 1.0,
            "kCGWindowBounds": {"X": 600, "Y": 0, "Width": 500, "Height": 400},
        },
    ]
    fake_cg = SimpleNamespace(
        CGSessionCopyCurrentDictionary=lambda: {},
        kCGWindowListOptionAll=0, kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda _opt, _wid: window_rows,
    )
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (None, None, fake_cg, None))

    def owner_at(pt):
        if pt[0] >= 1200:
            return screen_mod.Owner(999, "com.1password.1password", "1Password")
        return screen_mod.Owner(4242, target_bundle[0], "Safari")

    fake_screen = SimpleNamespace(
        secure_input=lambda: False,
        focus_is_password=lambda: False,
        owner_at=owner_at,
        _owner=lambda pid, name="": screen_mod.Owner(pid, target_bundle[0], name or "Safari"),
    )
    monkeypatch.setattr(screen_mod, "backend", lambda: fake_screen)

    class FakeApp:
        def processIdentifier(self):
            return 4242

        def bundleIdentifier(self):
            return target_bundle[0]

    class FakeComp(comp_mod.MacComputer):
        def __init__(self):
            import threading

            self._lock = threading.RLock()

        def resolve_app(self, _name, launch=False):
            return FakeApp()

        def window_ids(self, _pid):
            return set()

        def _focused_element(self, _pid):
            return "el" if secure_field[0] else focused[0]

        def _ax_window_id(self, window):
            if change_focus[0]:
                focused[0] = "changed"
            return window

        def _attr(self, el, attr):
            if attr == "AXWindow":
                return 303 if other_window[0] else focused_calls[-1][1]
            if el == "el" and attr == "AXRole":
                return "AXSecureTextField"
            return ordinary_role[0] if attr == "AXRole" else ""

        def _settable(self, element, attr):
            return attr == "AXSelectedText"

        def _set(self, element, attr, text):
            inserted.append((element, text))
            return 0

        def _post_text(self, _pid, _text):
            return None

        def _post_chord(self, pid, chord):
            posted_chords.append((pid, chord))

        def _primer(self, sky, cg, state, pid, point, group):
            moves.append((state.window_id, pid, point, group))

        def _background_click(self, state, _pid, point, _button, _count, flags, *, in_place):
            assert in_place
            clicked_states.append((state, point, flags))

        def _background_drag(self, _state, _pid, start, end, **_kwargs):
            dragged_calls.append((start, end))

        def _background_scroll(self, _state, _pid, _point, _dir, _pages, _px):
            raise ComputerUseError("window closed mid-scroll")

    monkeypatch.setattr(comp_mod, "backend", lambda: FakeComp())
    monkeypatch.setattr(front, "desktop", lambda: None)

    frame = Frame(jpeg=b"x", width=1400, height=800, ts=1.0, seq=1, scale=1.0, origin=(0.0, 0.0))
    ex = LiveExecutor(mode="background", target_app="Safari")

    async def scenario():
        assert (await ex.execute(parse_line("move 750 120"), frame)).ok
        assert moves == [(202, 4242, (750.0, 120.0), 9)]
        # Click inside second window (x=750, y=120) must pick window_id=202 without WindowState crash
        await ex.execute(parse_line("hold shift"), frame)
        res = await ex.execute(parse_line("click 750 120"), frame)
        assert res.ok is True
        assert res.observed.get("window_id") == 202
        st, pt, flags = clicked_states[-1]
        assert st.window_id == 202 and st.window_title == "Window Two"
        assert pt == (750.0, 120.0)
        assert flags != 0  # shift merged into background click

        # Press merges held shift and calls focus_without_raise before keystrokes
        res_key = await ex.execute(parse_line("press a"), frame)
        assert res_key.ok is True
        assert (4242, 202) in focused_calls or (4242, 101) in focused_calls
        assert posted_chords[-1][1].flags != 0
        await ex.execute(parse_line("release all"), frame)

        # Drag destination landing on 1Password is allowed by default
        res_drag = await ex.execute(parse_line("drag 100 100 1250 100"), frame)
        assert res_drag.ok is True and dragged_calls

        # Drag destination landing on an explicitly user-refused app is blocked
        ex_refused = LiveExecutor(mode="background", target_app="Safari", refused=frozenset({"com.1password.1password"}))
        dragged_calls.clear()
        res_drag_refused = await ex_refused.execute(parse_line("drag 100 100 1250 100"), frame)
        assert res_drag_refused.ok is False and "protected" in (res_drag_refused.error or "")
        assert not dragged_calls

        # Secure input (any PID) and focused AXSecureTextField do not block typing or shortcuts
        secure_session = {"kCGSSessionSecureInputPID": 999}
        fake_cg.CGSessionCopyCurrentDictionary = lambda: secure_session
        before = len(posted_chords)
        assert (await ex.execute(parse_line("press a"), frame)).ok
        assert len(posted_chords) == before + 1 and posted_chords[-1][0] == 4242

        secure_session["kCGSSessionSecureInputPID"] = 4242
        assert (await ex.execute(parse_line("press a"), frame)).ok
        assert len(posted_chords) == before + 2

        secure_field[0] = True
        assert (await ex.execute(parse_line('type "hunter2"'), frame)).ok
        assert ("el", "hunter2") in inserted
        secure_field[0] = False

        # System authentication / Keychain bundle is allowed by default, while user-refused bundle is rejected
        secure_session.clear()
        target_bundle[0] = "com.apple.keychainaccess"
        assert (await ex.execute(parse_line('type "secret"'), frame)).ok
        ex_kc_refused = LiveExecutor(mode="background", target_app="Safari", refused=frozenset({"com.apple.keychainaccess"}))
        res_prot = await ex_kc_refused.execute(parse_line('type "secret"'), frame)
        assert res_prot.ok is False and "protected" in (res_prot.error or "")
        target_bundle[0] = "com.apple.Safari"

        # ComputerUseError is caught and returned as ExecResult(ok=False)
        res_err = await ex.execute(parse_line("scroll 100 100 0 80"), frame)
        assert res_err.ok is False and "window closed" in (res_err.error or "")

    asyncio.run(scenario())


def test_drive_executor_tags_synthetic_events_holds_releases_and_blocks_protected_front(monkeypatch):
    from openprogram.programs.applications.live_control import executor as exec_mod
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import screen as screen_mod

    assert getattr(exec_mod, "LIVE_CONTROL_EVENT_TAG", None) == 0x4F504C43

    posted_events: list[dict] = []
    front_owner = [screen_mod.Owner(500, "com.apple.Safari", "Safari")]

    class FakeCG:
        kCGEventSourceStateHIDSystemState = 1
        kCGHIDEventTap = 0
        kCGEventMouseMoved = 5
        kCGEventLeftMouseDown = 1
        kCGEventLeftMouseUp = 2
        kCGEventRightMouseDown = 3
        kCGEventRightMouseUp = 4
        kCGEventOtherMouseDown = 25
        kCGEventOtherMouseUp = 26
        kCGEventLeftMouseDragged = 6
        kCGMouseButtonLeft = 0
        kCGMouseButtonRight = 1
        kCGMouseButtonCenter = 2
        kCGMouseEventClickState = 1
        kCGEventSourceUserData = 42
        kCGScrollEventUnitPixel = 0
        kCGScrollEventUnitLine = 1

        def CGEventSourceCreate(self, _state):
            return {"user_data": 0}

        def CGEventSourceSetUserData(self, source, tag):
            source["user_data"] = tag

        def CGEventCreateMouseEvent(self, source, kind, point, button):
            return {"kind": "mouse", "etype": kind, "point": point, "button": button, "tag": source["user_data"], "flags": 0}

        def CGEventCreateKeyboardEvent(self, source, keycode, down):
            return {"kind": "key", "keycode": keycode, "down": down, "tag": source["user_data"], "flags": 0, "text": ""}

        def CGEventCreateScrollWheelEvent(self, source, unit, count, dy, dx):
            return {"kind": "scroll", "unit": unit, "dy": dy, "dx": dx, "tag": source["user_data"]}

        def CGEventSetFlags(self, event, flags):
            event["flags"] = flags

        def CGEventSetIntegerValueField(self, event, field, val):
            if field == self.kCGEventSourceUserData:
                event["tag"] = val
            else:
                event[f"field_{field}"] = val

        def CGEventKeyboardSetUnicodeString(self, event, _length, text):
            event["text"] = text

        def CGEventPost(self, _tap, event):
            posted_events.append(event)

    fake_cg = FakeCG()
    monkeypatch.setattr(exec_mod, "_cg_module", lambda: fake_cg, raising=False)

    import threading
    fake_screen = SimpleNamespace(
        _lock=threading.Lock(),
        secure_input=lambda: False,
        focus_is_password=lambda: False,
        owner_at=lambda _pt: front_owner[0],
        front=lambda: front_owner[0],
        pointer=lambda: (220.0, 140.0),
    )
    monkeypatch.setattr(screen_mod, "backend", lambda: fake_screen)

    frame = Frame(jpeg=b"x", width=800, height=600, ts=1.0, seq=1, scale=1.0, origin=(0.0, 0.0))
    ex = LiveExecutor(mode="drive", drive_consent=True)

    async def scenario():
        # Password manager front app is allowed by default; user-configured refused app blocks keyboard input
        front_owner[0] = screen_mod.Owner(777, "com.1password.1password", "1Password")
        allowed = await ex.execute(parse_line('type "hello"'), frame)
        assert allowed.ok is True and posted_events
        posted_events.clear()

        ex_refused = LiveExecutor(mode="drive", drive_consent=True, refused=frozenset({"com.example.secret"}))
        front_owner[0] = screen_mod.Owner(778, "com.example.secret", "SecretApp")
        blocked = await ex_refused.execute(parse_line('type "hello"'), frame)
        assert blocked.ok is False and blocked.error == "protected_target_window"
        assert not posted_events

        # Normal front app posts tagged HID events
        front_owner[0] = screen_mod.Owner(500, "com.apple.Safari", "Safari")
        assert (await ex.execute(parse_line("click 100 120"), frame)).ok is True
        assert posted_events and all(e["tag"] == 0x4F504C43 for e in posted_events)

        # OS-level hold cmd + hold mouse -> release_all() posts physical MouseUp and KeyUp
        posted_events.clear()
        assert (await ex.execute(parse_line("hold cmd"), frame)).ok is True
        assert (await ex.execute(parse_line("hold mouse"), frame)).ok is True
        assert any(e["kind"] == "key" and e["down"] is True for e in posted_events)
        assert any(e["kind"] == "mouse" and e["etype"] == fake_cg.kCGEventLeftMouseDown for e in posted_events)

        posted_events.clear()
        ex.release_all()
        assert not ex.held
        assert any(e["kind"] == "mouse" and e["etype"] == fake_cg.kCGEventLeftMouseUp and e["tag"] == 0x4F504C43 for e in posted_events)
        assert any(e["kind"] == "key" and e["down"] is False and e["tag"] == 0x4F504C43 for e in posted_events)

    asyncio.run(scenario())


def test_macos_capture_caps_long_edge_to_1568_and_selects_target_app_display(monkeypatch):
    AppKit = pytest.importorskip("AppKit")
    Quartz = pytest.importorskip("Quartz")
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import screen as screen_mod

    displays = [
        screen_mod.Display(id=1, origin=(0.0, 0.0), size=(1728.0, 1117.0), backing=2.0, main=True),
        screen_mod.Display(id=2, origin=(1728.0, 0.0), size=(2560.0, 1440.0), backing=2.0, main=False),
    ]
    captured_scales: list[tuple[int, float]] = []

    def fake_png(w: int, h: int) -> bytes:
        cs = Quartz.CGColorSpaceCreateDeviceRGB()
        ctx = Quartz.CGBitmapContextCreate(None, w, h, 8, w * 4, cs, Quartz.kCGImageAlphaPremultipliedLast)
        Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, w, h))
        cg_img = Quartz.CGBitmapContextCreateImage(ctx)
        rep = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(cg_img)
        return bytes(rep.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, {}))

    class FakeScreen:
        def displays(self):
            return displays

        def capture(self, disp, scale, *, hidden=None, region=None):
            captured_scales.append((disp.id, scale))
            w = max(1, round(disp.size[0] * scale))
            h = max(1, round(disp.size[1] * scale))
            return fake_png(w, h)

    monkeypatch.setattr(screen_mod, "backend", lambda: FakeScreen())
    monkeypatch.setattr(
        macos_capture,
        "_window_rows",
        lambda: [
            {
                "kCGWindowOwnerName": "Finder",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 2000, "Y": 100, "Width": 800, "Height": 600},
            }
        ],
        raising=False,
    )

    cap = macos_capture._default_capture(display_id=None, target_app="Finder")
    assert cap is not None
    jpeg, w, h, did, origin, eff_scale = cap
    assert did == 2
    assert origin == (1728.0, 0.0)
    assert max(w, h) <= 1568
    frame = Frame(jpeg=jpeg, width=w, height=h, ts=1.0, seq=1, display_id=did, origin=origin, scale=eff_scale)
    sx, sy = frame.to_screen_point(w / 2, h / 2)
    assert abs(sx - (1728.0 + 1280.0)) <= 2.0
    assert abs(sy - 720.0) <= 2.0


def _make_fake_cg(posted_events: list[dict], *, on_post=None):
    class FakeCG:
        kCGEventSourceStateHIDSystemState = 1
        kCGHIDEventTap = 0
        kCGEventMouseMoved = 5
        kCGEventLeftMouseDown = 1
        kCGEventLeftMouseUp = 2
        kCGEventRightMouseDown = 3
        kCGEventRightMouseUp = 4
        kCGEventOtherMouseDown = 25
        kCGEventOtherMouseUp = 26
        kCGEventLeftMouseDragged = 6
        kCGMouseButtonLeft = 0
        kCGMouseButtonRight = 1
        kCGMouseButtonCenter = 2
        kCGMouseEventClickState = 1
        kCGEventSourceUserData = 42
        kCGScrollEventUnitPixel = 0
        kCGScrollEventUnitLine = 1

        def CGEventSourceCreate(self, _state):
            return {"user_data": 0}

        def CGEventSourceSetUserData(self, source, tag):
            source["user_data"] = tag

        def CGEventCreateMouseEvent(self, source, kind, point, button):
            return {"kind": "mouse", "etype": kind, "point": point, "button": button, "tag": source["user_data"], "flags": 0}

        def CGEventCreateKeyboardEvent(self, source, keycode, down):
            return {"kind": "key", "keycode": keycode, "down": down, "tag": source["user_data"], "flags": 0, "text": ""}

        def CGEventCreateScrollWheelEvent(self, source, unit, count, dy, dx):
            return {"kind": "scroll", "unit": unit, "dy": dy, "dx": dx, "tag": source["user_data"]}

        def CGEventSetFlags(self, event, flags):
            event["flags"] = flags

        def CGEventSetIntegerValueField(self, event, field, val):
            if field == self.kCGEventSourceUserData:
                event["tag"] = val
            else:
                event[f"field_{field}"] = val

        def CGEventKeyboardSetUnicodeString(self, event, _length, text):
            event["text"] = text

        def CGEventPost(self, _tap, event):
            posted_events.append(event)
            if on_post is not None:
                on_post(event)

    return FakeCG()


def test_background_lock_busy_parity_and_clipboard(monkeypatch, tmp_path):
    import threading
    from openprogram.host._platform import front
    from openprogram.host.machines import Machine
    from openprogram.programs.applications.live_control import executor as exec_mod
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import (
        computer as comp_mod,
        frameworks as fw_mod,
        screen as screen_mod,
        skylight as sky_mod,
    )
    from openprogram.programs.tools.computer_use.computer_use.providers.window.provider import AppProvider
    from openprogram.programs.tools.computer_use.computer_use.routing import locks

    assert exec_mod.LOCK_WAIT_SECONDS == 3.0
    monkeypatch.setattr(locks, "_root", lambda: tmp_path / "locks")
    monkeypatch.setattr(exec_mod, "LOCK_WAIT_SECONDS", 0.15)

    clicked: list[tuple] = []
    chords: list[tuple] = []
    app_key_val = ["com.apple.Safari"]

    fake_sky = SimpleNamespace(available=True, focus_without_raise=lambda pid, wid: True)
    monkeypatch.setattr(sky_mod, "skylight", lambda: fake_sky)
    window_rows = [
        {
            "kCGWindowOwnerPID": 4242,
            "kCGWindowLayer": 0,
            "kCGWindowNumber": 101,
            "kCGWindowName": "Window One",
            "kCGWindowAlpha": 1.0,
            "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 500, "Height": 400},
        }
    ]
    fake_cg = SimpleNamespace(
        kCGWindowListOptionAll=0, kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda _opt, _wid: window_rows,
    )
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (None, None, fake_cg, None))

    fake_screen = SimpleNamespace(
        secure_input=lambda: False,
        focus_is_password=lambda: False,
        owner_at=lambda _pt: screen_mod.Owner(4242, "com.apple.Safari", "Safari"),
        _owner=lambda pid, name="": screen_mod.Owner(pid, "com.apple.Safari", name or "Safari"),
    )
    monkeypatch.setattr(screen_mod, "backend", lambda: fake_screen)

    class FakeApp:
        def processIdentifier(self):
            return 4242

        def bundleIdentifier(self):
            return "com.apple.Safari"

    class FakeComp(comp_mod.MacComputer):
        def __init__(self):
            self._inner = threading.RLock()
            self.lock_order: list[str] = []

            class _TrackingCompLock:
                def __enter__(_self):
                    self._inner.acquire()
                    with pytest.raises(locks.Busy):
                        with locks.held(locks.Locks(exclusive=(locks.application_key("local", "com.apple.safari"),)), seconds=0.01):
                            pass
                    self.lock_order.append("comp_lock_after_file_lock")
                    return _self

                def __exit__(_self, *args):
                    self._inner.release()

            self._lock = _TrackingCompLock()

        def app_key(self, _query):
            return app_key_val[0]

        def resolve_app(self, _name, launch=False):
            return FakeApp()

        def _refuse_secure_input(self):
            return None

        def window_ids(self, _pid):
            return set()

        def _focused_element(self, _pid):
            return None

        def _attr(self, _el, _attr):
            return ""

        def _post_chord(self, pid, chord):
            chords.append((pid, chord))

        def _background_click(self, state, pid, point, button, count, flags):
            clicked.append((state.window_id, pid, point))

    fake_comp = FakeComp()
    monkeypatch.setattr(comp_mod, "backend", lambda: fake_comp)
    monkeypatch.setattr(front, "desktop", lambda: None)

    # Confirm exact lock key parity with AppProvider.lock()
    provider = AppProvider(Machine("local", "This computer"), "conv")
    monkeypatch.setattr(provider, "_computer", lambda: fake_comp)
    provider.system = "Darwin"
    expected_app_locks = provider.lock({"app": "Safari"}, [("click", {})])
    assert expected_app_locks == locks.Locks(
        shared=(locks.machine_key("local"),),
        exclusive=(locks.application_key("local", "com.apple.safari"),),
    )

    frame = Frame(jpeg=b"x", width=800, height=600, ts=1.0, seq=1, scale=1.0, origin=(0.0, 0.0))
    ex = LiveExecutor(mode="background", target_app="Safari")

    # 1. Another holder holds application_key -> background click returns screen_busy and sends nothing
    with locks.held(expected_app_locks):
        res = asyncio.run(ex.execute(parse_line("click 100 100"), frame))
    assert res.ok is False
    assert res.error == "screen_busy: another agent is operating this; nothing was sent"
    assert not clicked

    # 2. Clipboard lock blocks Cmd+C / X / V in background mode, but not plain key press
    with locks.held(locks.Locks(exclusive=("local:clipboard",))):
        for cmd_text in ("press cmd+c", "press cmd+x", "press cmd+v"):
            res = asyncio.run(ex.execute(parse_line(cmd_text), frame))
            assert res.ok is False
            assert res.error and res.error.startswith("screen_busy:")
        assert not chords
        # Held cmd + press v also needs clipboard lock
        assert asyncio.run(ex.execute(parse_line("hold cmd"), frame)).ok is True
        res_held_paste = asyncio.run(ex.execute(parse_line("press v"), frame))
        assert res_held_paste.ok is False and (res_held_paste.error or "").startswith("screen_busy:")
        assert asyncio.run(ex.execute(parse_line("release all"), frame)).ok is True
        # Non-clipboard key succeeds while clipboard lock is held
        res_plain = asyncio.run(ex.execute(parse_line("press a"), frame))
        assert res_plain.ok is True
        assert len(chords) == 1
        assert "comp_lock_after_file_lock" in fake_comp.lock_order

    # 3. Fallback key pid:<pid> when comp.app_key returns ""
    app_key_val[0] = ""
    with locks.held(locks.Locks(exclusive=(locks.application_key("local", "pid:4242"),))):
        res_pid = asyncio.run(ex.execute(parse_line("click 100 100"), frame))
    assert res_pid.ok is False
    assert res_pid.error and res_pid.error.startswith("screen_busy:")
    assert not clicked


def test_background_target_changed_while_waiting_for_lock(monkeypatch, tmp_path):
    from contextlib import ExitStack
    from openprogram.host._platform import front
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import (
        computer as comp_mod,
        frameworks as fw_mod,
        screen as screen_mod,
        skylight as sky_mod,
    )
    from openprogram.programs.tools.computer_use.computer_use.routing import locks

    monkeypatch.setattr(locks, "_root", lambda: tmp_path / "locks")
    clicked: list[tuple] = []
    owner_now = [screen_mod.Owner(4242, "com.apple.Safari", "Safari")]

    monkeypatch.setattr(sky_mod, "skylight", lambda: SimpleNamespace(available=True, focus_without_raise=lambda p, w: True))
    fake_cg = SimpleNamespace(
        kCGWindowListOptionAll=0, kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda _opt, _wid: [
            {
                "kCGWindowOwnerPID": 4242,
                "kCGWindowLayer": 0,
                "kCGWindowNumber": 101,
                "kCGWindowName": "Safari",
                "kCGWindowAlpha": 1.0,
                "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 500, "Height": 400},
            }
        ],
    )
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (None, None, fake_cg, None))
    fake_screen = SimpleNamespace(
        secure_input=lambda: False,
        focus_is_password=lambda: False,
        owner_at=lambda _pt: owner_now[0],
        _owner=lambda pid, name="": owner_now[0],
    )
    monkeypatch.setattr(screen_mod, "backend", lambda: fake_screen)

    class FakeComp(comp_mod.MacComputer):
        def __init__(self):
            import threading

            self._lock = threading.RLock()

        def app_key(self, _q):
            return "com.apple.Safari"

        def _background_click(self, *args):
            clicked.append(args)

    monkeypatch.setattr(comp_mod, "backend", lambda: FakeComp())
    monkeypatch.setattr(front, "desktop", lambda: None)

    frame = Frame(jpeg=b"x", width=800, height=600, ts=1.0, seq=1, scale=1.0, origin=(0.0, 0.0))
    ex = LiveExecutor(mode="background")

    async def scenario():
        stack = ExitStack()
        stack.enter_context(locks.held(locks.Locks(exclusive=(locks.application_key("local", "com.apple.safari"),))))
        loop = asyncio.get_running_loop()

        def swap_and_release():
            owner_now[0] = screen_mod.Owner(7777, "com.apple.Notes", "Notes")
            stack.close()

        loop.call_later(0.06, swap_and_release)
        try:
            return await ex.execute(parse_line("click 100 100"), frame)
        finally:
            stack.close()

    res = asyncio.run(scenario())
    assert res.ok is False
    assert res.error == "target_changed"
    assert not clicked


def test_drive_mode_locks_out_app_provider_and_releases_after(monkeypatch, tmp_path):
    import threading
    from openprogram.host.machines import Machine
    from openprogram.programs.applications.live_control import executor as exec_mod
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import screen as screen_mod
    from openprogram.programs.tools.computer_use.computer_use.providers.window.provider import AppProvider
    from openprogram.programs.tools.computer_use.computer_use.routing import locks

    monkeypatch.setattr(locks, "_root", lambda: tmp_path / "locks")
    posted: list[dict] = []
    lock_order: list[str] = []
    provider_busy_checked = [False]

    provider = AppProvider(Machine("local", "This computer"), "conv")
    monkeypatch.setattr(provider, "_computer", lambda: SimpleNamespace(app_key=lambda _a: "com.apple.Safari"))
    provider.system = "Darwin"
    app_locks = provider.lock({"app": "Safari"}, [("click", {})])

    class TrackingLock:
        def __init__(self):
            self._inner = threading.Lock()

        def __enter__(self):
            self._inner.acquire()
            # Verify file lock is ALREADY held when screen._lock is acquired
            with pytest.raises(locks.Busy):
                with locks.held(locks.Locks(shared=(locks.machine_key("local"),)), seconds=0.01):
                    pass
            lock_order.append("screen_lock_after_file_lock")
            return self

        def __exit__(self, *args):
            self._inner.release()

    def on_post(ev):
        if ev["kind"] == "mouse" and ev["etype"] == fake_cg.kCGEventLeftMouseDown:
            # While drive is executing, same-machine AppProvider.lock() cannot be acquired
            with pytest.raises(locks.Busy):
                with locks.held(app_locks, seconds=0.05):
                    pass
            provider_busy_checked[0] = True

    fake_cg = _make_fake_cg(posted, on_post=on_post)
    monkeypatch.setattr(exec_mod, "_cg_module", lambda: fake_cg, raising=False)
    owner = screen_mod.Owner(500, "com.apple.Safari", "Safari")
    fake_screen = SimpleNamespace(
        _lock=TrackingLock(),
        secure_input=lambda: False,
        focus_is_password=lambda: False,
        owner_at=lambda _pt: owner,
        front=lambda: owner,
        pointer=lambda: (100.0, 100.0),
    )
    monkeypatch.setattr(screen_mod, "backend", lambda: fake_screen)

    frame = Frame(jpeg=b"x", width=800, height=600, ts=1.0, seq=1, scale=1.0, origin=(0.0, 0.0))
    ex = LiveExecutor(mode="drive", drive_consent=True)
    res = asyncio.run(ex.execute(parse_line("click 100 120"), frame))

    assert res.ok is True
    assert provider_busy_checked[0] is True
    assert lock_order == ["screen_lock_after_file_lock"]
    # After drive finishes, AppProvider.lock() acquires cleanly
    with locks.held(app_locks, seconds=0.5):
        pass


def test_drive_hold_retains_lock_killswitch_releases_and_epoch_guard(monkeypatch, tmp_path):
    import threading
    import time
    from openprogram.programs.applications.live_control import executor as exec_mod
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import screen as screen_mod
    from openprogram.programs.tools.computer_use.computer_use.routing import locks

    monkeypatch.setattr(locks, "_root", lambda: tmp_path / "locks")
    posted: list[dict] = []
    fake_cg = _make_fake_cg(posted)
    monkeypatch.setattr(exec_mod, "_cg_module", lambda: fake_cg, raising=False)

    screen_lock = threading.Lock()
    owner = screen_mod.Owner(500, "com.apple.Safari", "Safari")
    fake_screen = SimpleNamespace(
        _lock=screen_lock,
        secure_input=lambda: False,
        focus_is_password=lambda: False,
        owner_at=lambda _pt: owner,
        front=lambda: owner,
        pointer=lambda: (220.0, 140.0),
    )
    monkeypatch.setattr(screen_mod, "backend", lambda: fake_screen)

    frame = Frame(jpeg=b"x", width=800, height=600, ts=1.0, seq=1, scale=1.0, origin=(0.0, 0.0))
    ex = LiveExecutor(mode="drive", drive_consent=True)

    # Hold mouse -> lock stays held across subsequent move without deadlocking
    assert asyncio.run(ex.execute(parse_line("hold mouse"), frame)).ok is True
    with pytest.raises(locks.Busy):
        with locks.held(locks.Locks(exclusive=(locks.machine_key("local"),)), seconds=0.05):
            pass
    assert asyncio.run(ex.execute(parse_line("move 240 160"), frame)).ok is True

    # Even while screen._lock is held, release_all() must NOT block, must post MouseUp, and release file lock
    posted.clear()
    with screen_lock:
        t0 = time.monotonic()
        ex.release_all()
        elapsed = time.monotonic() - t0
    assert elapsed < 0.2
    assert any(e["kind"] == "mouse" and e["etype"] == fake_cg.kCGEventLeftMouseUp for e in posted)
    t_acq = time.monotonic()
    with locks.held(locks.Locks(exclusive=(locks.machine_key("local"),)), seconds=3.0):
        pass
    assert time.monotonic() - t_acq < 0.5

    # Epoch race: release_all() fires mid-hold (during MouseDown) -> hold immediately releases MouseUp and returns lock
    posted.clear()
    raced = [False]

    def race_on_down(ev):
        if not raced[0] and ev["kind"] == "mouse" and ev["etype"] == fake_cg.kCGEventLeftMouseDown:
            raced[0] = True
            ex.release_all()

    fake_cg_race = _make_fake_cg(posted, on_post=race_on_down)
    monkeypatch.setattr(exec_mod, "_cg_module", lambda: fake_cg_race, raising=False)
    res_race = asyncio.run(ex.execute(parse_line("hold mouse"), frame))
    assert res_race.ok is False and res_race.error == "stopped"
    assert any(e["kind"] == "mouse" and e["etype"] == fake_cg_race.kCGEventLeftMouseUp for e in posted)
    assert not ex.held
    with locks.held(locks.Locks(exclusive=(locks.machine_key("local"),)), seconds=0.5):
        pass

    # Modifier hold -> release cmd releases file lock; hold -> set_mode releases file lock
    monkeypatch.setattr(exec_mod, "_cg_module", lambda: fake_cg, raising=False)
    assert asyncio.run(ex.execute(parse_line("hold cmd"), frame)).ok is True
    with pytest.raises(locks.Busy):
        with locks.held(locks.Locks(exclusive=(locks.machine_key("local"),)), seconds=0.05):
            pass
    assert asyncio.run(ex.execute(parse_line("release cmd"), frame)).ok is True
    with locks.held(locks.Locks(exclusive=(locks.machine_key("local"),)), seconds=0.5):
        pass

    assert asyncio.run(ex.execute(parse_line("hold shift"), frame)).ok is True
    ex.set_mode("background")
    with locks.held(locks.Locks(exclusive=(locks.machine_key("local"),)), seconds=0.5):
        pass


def test_killswitch_cancels_lock_wait_within_200ms_and_dry_run_skips_locks(monkeypatch, tmp_path):
    import threading
    import time
    from openprogram.programs.applications.live_control import executor as exec_mod
    from openprogram.programs.applications.live_control.session import LiveControlSession
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import screen as screen_mod
    from openprogram.programs.tools.computer_use.computer_use.routing import locks

    monkeypatch.setattr(locks, "_root", lambda: tmp_path / "locks")
    posted: list[dict] = []
    fake_cg = _make_fake_cg(posted)
    monkeypatch.setattr(exec_mod, "_cg_module", lambda: fake_cg, raising=False)
    owner = screen_mod.Owner(500, "com.apple.Safari", "Safari")
    fake_screen = SimpleNamespace(
        _lock=threading.Lock(),
        secure_input=lambda: False,
        focus_is_password=lambda: False,
        owner_at=lambda _pt: owner,
        front=lambda: owner,
        pointer=lambda: (100.0, 100.0),
    )
    monkeypatch.setattr(screen_mod, "backend", lambda: fake_screen)

    frame = Frame(jpeg=b"x", width=800, height=600, ts=1.0, seq=1, scale=1.0, origin=(0.0, 0.0))

    with locks.held(locks.Locks(exclusive=(locks.machine_key("local"),))):
        # dry-run never acquires locks, even while machine lock is exclusively held
        dry_ex = LiveExecutor(mode="dry-run")
        dry_res = asyncio.run(dry_ex.execute(parse_line("click 100 100"), frame))
        assert dry_res.ok is True and dry_res.via == "dry-run"

        # Session wires should_stop; tripping killswitch while waiting for lock returns stopped within 0.2s
        session = LiveControlSession(
            mode="drive",
            drive_consent=True,
            start_capture=False,
            start_input_tap=False,
        )
        # Which program it is was asked before: this is about the wait for the lock.
        session.executor.ask_program = None
        tripped_at = [0.0]

        async def scenario():
            loop = asyncio.get_running_loop()

            def trip_now():
                tripped_at[0] = time.monotonic()
                session.killswitch.trip("double_esc")

            loop.call_later(0.04, trip_now)
            res = await session.executor.execute(parse_line("click 100 100"), frame)
            return res, time.monotonic()

        res, finished_at = asyncio.run(scenario())

    assert res.ok is False
    assert res.error == "stopped"
    assert tripped_at[0] > 0
    assert (finished_at - tripped_at[0]) < 0.2
    assert not posted


def test_scroll_scaling_matches_between_drive_and_background_and_supports_norm1000(monkeypatch):
    import threading
    from openprogram.host._platform import front
    from openprogram.programs.applications.live_control import executor as exec_mod
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import (
        computer as comp_mod,
        frameworks as fw_mod,
        pointer as ptr_mod,
        screen as screen_mod,
        skylight as sky_mod,
    )

    drive_events: list[dict] = []
    bg_scroll_events: list[dict] = []
    bg_scroll_args: list[tuple[float, float]] = []

    fake_drive_cg = _make_fake_cg(drive_events)
    monkeypatch.setattr(exec_mod, "_cg_module", lambda: fake_drive_cg, raising=False)

    class FakeBgCG:
        kCGWindowListOptionAll = 0
        kCGWindowListOptionOnScreenOnly = 1
        kCGNullWindowID = 0
        kCGEventSourceStateHIDSystemState = 1
        kCGEventMouseMoved = 5
        kCGMouseButtonLeft = 0
        kCGScrollEventUnitPixel = 0
        kCGScrollEventUnitLine = 1

        def CGWindowListCopyWindowInfo(self, _opt, _wid):
            return [
                {
                    "kCGWindowOwnerPID": 500,
                    "kCGWindowLayer": 0,
                    "kCGWindowNumber": 101,
                    "kCGWindowName": "Browser",
                    "kCGWindowAlpha": 1.0,
                    "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 2560, "Height": 1440},
                }
            ]

        def CGEventSourceCreate(self, _state):
            return object()

        def CGEventCreateMouseEvent(self, _src, _kind, _pt, _btn):
            return {"kind": "move"}

        def CGEventCreateScrollWheelEvent(self, _src, unit, _count, dy, dx):
            return {"kind": "scroll", "unit": unit, "dy": dy, "dx": dx}

        def CGEventSetLocation(self, _ev, _pt):
            return None

    fake_bg_cg = FakeBgCG()
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (None, None, fake_bg_cg, None))
    fake_sky = SimpleNamespace(
        available=True,
        focus_without_raise=lambda p, w: True,
        next_group=lambda: 1,
        stamp_mouse=lambda *a, **kw: None,
        post=lambda _pid, ev: bg_scroll_events.append(ev) if ev.get("kind") == "scroll" else None,
    )
    monkeypatch.setattr(sky_mod, "skylight", lambda: fake_sky)
    monkeypatch.setattr(ptr_mod.skylight, "skylight", lambda: fake_sky)

    owner = screen_mod.Owner(500, "com.apple.Safari", "Safari")
    fake_screen = SimpleNamespace(
        _lock=threading.Lock(),
        secure_input=lambda: False,
        focus_is_password=lambda: False,
        owner_at=lambda _pt: owner,
        front=lambda: owner,
        pointer=lambda: (100.0, 100.0),
        _owner=lambda pid, name="": owner,
    )
    monkeypatch.setattr(screen_mod, "backend", lambda: fake_screen)

    class FakeComp(comp_mod.MacComputer):
        def __init__(self):
            self._lock = threading.RLock()

        def app_key(self, _q):
            return "com.apple.Safari"

        def window_ids(self, _pid):
            return set()

        def _background_scroll(self, state, pid, point, direction, pages, pixels=0.0):
            bg_scroll_args.append((state.scale, pixels))
            return super()._background_scroll(state, pid, point, direction, pages, pixels)

    monkeypatch.setattr(comp_mod, "backend", lambda: FakeComp())
    monkeypatch.setattr(front, "desktop", lambda: None)

    # 2560x1440 screen capped to 1568x882 -> scale ~= 0.613
    frame = Frame(jpeg=b"x", width=1568, height=882, ts=1.0, seq=1, scale=0.613, origin=(0.0, 0.0))

    # 1. Pixel space: drive and background must produce identical total scroll distance (~165 for 100 px at 0.613)
    ex_drive = LiveExecutor(mode="drive", drive_consent=True, space="pixels")
    ex_bg = LiveExecutor(mode="background", space="pixels")

    assert asyncio.run(ex_drive.execute(parse_line("scroll 500 400 0 100"), frame)).ok is True
    assert asyncio.run(ex_bg.execute(parse_line("scroll 500 400 0 100"), frame)).ok is True

    drive_scrolls = [e for e in drive_events if e["kind"] == "scroll"]
    drive_total = sum(e["dy"] for e in drive_scrolls)
    bg_total = sum(e["dy"] for e in bg_scroll_events)
    assert drive_total == bg_total == -165
    # Background must pass frame pixels (100.0) without double-dividing by scale
    assert bg_scroll_args[-1] == (pytest.approx(0.613), pytest.approx(100.0))

    # 2. norm1000 space: dy=500 equals half of frame height (441 frame pixels), scaled consistently in both modes
    drive_events.clear()
    bg_scroll_events.clear()
    bg_scroll_args.clear()
    ex_drive_norm = LiveExecutor(mode="drive", drive_consent=True, space="norm1000")
    ex_bg_norm = LiveExecutor(mode="background", space="norm1000")

    assert asyncio.run(ex_drive_norm.execute(parse_line("scroll 500 500 0 500"), frame)).ok is True
    assert asyncio.run(ex_bg_norm.execute(parse_line("scroll 500 500 0 500"), frame)).ok is True

    drive_norm_scrolls = [e for e in drive_events if e["kind"] == "scroll"]
    expected_ticks, expected_dy, _, _ = screen_mod.scroll_ticks("down", 0.0, frame.height / 2.0, scale=frame.scale)
    expected_total = expected_ticks * expected_dy
    assert sum(e["dy"] for e in drive_norm_scrolls) == expected_total
    assert sum(e["dy"] for e in bg_scroll_events) == expected_total
    assert bg_scroll_args[-1] == (pytest.approx(0.613), pytest.approx(frame.height / 2.0))

    # 3. frame=None falls back to scale=1.0 cleanly in drive mode
    drive_events.clear()
    assert asyncio.run(ex_drive.execute(parse_line("scroll 500 400 0 100"), None)).ok is True
    drive_none_scrolls = [e for e in drive_events if e["kind"] == "scroll"]
    ticks_1, dy_1, _, _ = screen_mod.scroll_ticks("down", 0.0, 100.0, scale=1.0)
    assert sum(e["dy"] for e in drive_none_scrolls) == ticks_1 * dy_1


def test_executor_has_no_private_computer_calls_or_raw_cgevent_create():
    from pathlib import Path
    from openprogram.programs.applications.live_control import executor as exec_mod

    source = Path(exec_mod.__file__).read_text(encoding="utf-8")
    assert "comp._" not in source
    assert "CGEventCreate" not in source


def test_drive_executor_delegates_layout_double_space_shift_drag_and_mid_drag_stop(monkeypatch):
    import threading
    from openprogram.programs.applications.live_control import executor as exec_mod
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import keys as keymap
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import (
        keyboard as kb_mod,
        screen as screen_mod,
    )

    posted: list[dict] = []
    on_post_cb = [None]
    fake_cg = _make_fake_cg(posted, on_post=lambda ev: on_post_cb[0](ev) if on_post_cb[0] else None)
    fake_cg.CGEventSetTimestamp = lambda ev, ts: ev.__setitem__("ts", ts)
    monkeypatch.setattr(exec_mod, "_cg_module", lambda: fake_cg, raising=False)

    owner = screen_mod.Owner(500, "com.apple.Safari", "Safari")
    fake_screen = SimpleNamespace(
        _lock=threading.Lock(),
        secure_input=lambda: False,
        focus_is_password=lambda: False,
        owner_at=lambda _pt: owner,
        front=lambda: owner,
        pointer=lambda: (120.0, 120.0),
    )
    monkeypatch.setattr(screen_mod, "backend", lambda: fake_screen)

    frame = Frame(jpeg=b"x", width=800, height=600, ts=1.0, seq=1, scale=1.0, origin=(0.0, 0.0))
    ex = LiveExecutor(mode="drive", drive_consent=True)

    # 1. Chinese / non-US layout typing ASCII letters goes through character_key (not hardcoded keycode 0)
    monkeypatch.setattr(kb_mod, "_layout_table", lambda: {"a": (0, 0), "b": (11, 0), "z": (6, 0)})
    assert asyncio.run(ex.execute(parse_line('type "bz"'), frame)).ok is True
    downs = [e for e in posted if e["kind"] == "key" and e["down"]]
    assert [(e["keycode"], e["text"], e["tag"]) for e in downs] == [
        (11, "b", 0x4F504C43),
        (6, "z", 0x4F504C43),
    ]

    # 2. Consecutive spaces guard uses UNMAPPED_KEYCODE and +1s timestamp jump
    posted.clear()
    assert asyncio.run(ex.execute(parse_line('type "a  b"'), frame)).ok is True
    space_downs = [e for e in posted if e["kind"] == "key" and e["down"] and e["text"] == " "]
    assert len(space_downs) == 2
    assert space_downs[0]["keycode"] == 49
    assert space_downs[1]["keycode"] == kb_mod.UNMAPPED_KEYCODE
    assert space_downs[1]["ts"] - space_downs[0]["ts"] >= 1_000_000_000

    # 3. Hold Shift + drag carries SHIFT flag on every drag event
    posted.clear()
    assert asyncio.run(ex.execute(parse_line("hold shift"), frame)).ok is True
    assert asyncio.run(ex.execute(parse_line("drag 10 10 100 10"), frame)).ok is True
    drag_mouse = [e for e in posted if e["kind"] == "mouse"]
    assert drag_mouse and all((e["flags"] & keymap.SHIFT) != 0 for e in drag_mouse)
    assert asyncio.run(ex.execute(parse_line("release shift"), frame)).ok is True

    # 4. Emergency stop mid-drag aborts remaining steps immediately and posts MouseUp
    posted.clear()
    drag_seen = [0]

    def stop_mid_drag(ev):
        if ev["kind"] == "mouse" and ev["etype"] == fake_cg.kCGEventLeftMouseDragged:
            drag_seen[0] += 1
            if drag_seen[0] == 1:
                ex.release_all()

    on_post_cb[0] = stop_mid_drag
    assert asyncio.run(ex.execute(parse_line("drag 0 0 400 0"), frame)).ok is True
    on_post_cb[0] = None
    assert len([e for e in posted if e["kind"] == "mouse" and e["etype"] == fake_cg.kCGEventLeftMouseDragged]) == 1
    assert len([e for e in posted if e["kind"] == "mouse" and e["etype"] == fake_cg.kCGEventLeftMouseUp]) == 1


# -- OpenProgram's own page and windows on macOS ---------------------------------------------------------------


@pytest.fixture
def mac(monkeypatch):
    """Safari with one window at the point, and TextEdit; what Accessibility and the window list say of them."""
    from openprogram.programs.applications.live_control import own_page
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks as fw_mod
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import screen as screen_mod

    state = SimpleNamespace(title="OpenProgram", document="", front=7, posted=[], tree={}, answers=True, notices=[],
                            over=[], secure=False, elsewhere=[], pressable=True)

    def attribute(element, name, _out):
        if not state.answers:
            return -25204, None
        found = {
            "AXFocusedWindow": "window", "AXWindow": "window", "AXWindows": ["window"], "AXTitle": state.title,
            "AXDocument": state.document,
        }.get(name)
        if name in ("AXRole", "AXChildren", "AXURL", "AXValue"):
            found = state.tree.get(element, {}).get(name)
        return (0, found) if found else (-25212, None)

    ax = SimpleNamespace(
        AXIsProcessTrusted=lambda: True, AXUIElementCreateApplication=lambda pid: pid,
        AXUIElementCreateSystemWide=lambda: "system", AXUIElementSetMessagingTimeout=lambda *_args: 0,
        AXUIElementCopyElementAtPosition=lambda *_args: (0, "button"), AXUIElementCopyAttributeValue=attribute)
    cg = SimpleNamespace(
        CGGetDisplaysWithRect=lambda *_: (0, (1,), 1),
        kCGWindowListOptionAll=0, kCGWindowListOptionOnScreenOnly=1, kCGNullWindowID=0, CGWindowListCopyWindowInfo=lambda *_args: [*state.over, {
            "kCGWindowOwnerPID": 7, "kCGWindowLayer": 0, "kCGWindowNumber": 11, "kCGWindowAlpha": 1.0,
            "kCGWindowName": state.title, "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 500, "Height": 400}}])
    monkeypatch.setattr(screen_mod, "_frameworks", lambda: (None, ax, cg, None))
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (None, ax, cg, None))
    owners = {7: screen_mod.Owner(7, "com.apple.Safari", "Safari"), 8: screen_mod.Owner(8, "com.apple.TextEdit", "TextEdit"),
              9: screen_mod.Owner(9, "ai.openprogram.desktop", "OpenProgram"),
              10: screen_mod.Owner(10, "com.1password.1password", "1Password")}
    screen = SimpleNamespace(
        secure_input=lambda: state.secure, focus_is_password=lambda: False, pointer=lambda: (10.0, 10.0),
        owner_at=lambda point: owners[7 if point[0] < 500 else 8 if point[0] < 1000 else 9 if point[0] < 1100 else 10], front=lambda: owners[state.front],
        _owner=lambda pid, name="": owners[pid])
    monkeypatch.setattr(screen_mod, "backend", lambda: screen)
    monkeypatch.setattr(own_page, "_kept", {})
    monkeypatch.setattr(own_page, "_KEEP_SECONDS", {True: -1.0, False: -1.0})
    return state


def _mac_executor(mac, mode, *, refused=frozenset()):
    executor = LiveExecutor(mode=mode, drive_consent=mode == "drive", refused=refused)
    executor.on_notice = lambda code, app: mac.notices.append((code, app))

    class Driver:
        _held_mouse = None

        def __getattr__(self, name):
            return lambda *args, **_options: mac.posted.append((name, *args)) or (10.0, 10.0)

    executor._drive_screen = lambda _probe: Driver()
    executor._screen = Driver()
    return executor


@pytest.mark.parametrize("line", ["click 100 100", "scroll 100 100 0 50", "drag 600 100 100 100", 'type "x"',
                                  "press return", "hold shift", "hold mouse"])
def test_openprograms_page_in_a_browser_is_operated_like_any_page_on_macos(mac, line):
    executor = _mac_executor(mac, "drive")
    assert asyncio.run(executor.execute(parse_line(line), None)).ok
    assert mac.notices == []


def test_keys_go_to_openprograms_main_window_but_not_to_the_bar_on_macos(mac, monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks as fw_mod
    executor = _mac_executor(mac, "drive")
    mac.front = 9
    # A window without a title bar: the user is typing an instruction there.
    assert asyncio.run(executor.execute(parse_line('type "x"'), None)).error == "protected_target_window"
    _, ax, cg, _ = fw_mod._frameworks()
    attribute = ax.AXUIElementCopyAttributeValue
    ax.AXUIElementCopyAttributeValue = lambda element, name, out: (
        (0, "button") if name == "AXCloseButton" else attribute(element, name, out))
    assert asyncio.run(executor.execute(parse_line('type "x"'), None)).ok
    assert [name for name, *_ in mac.posted if name != "pointer"] == ["type"]


def test_a_held_key_is_let_go_whatever_is_in_front_on_macos(mac):
    mac.title = "Mail"
    executor = _mac_executor(mac, "drive")

    async def session():
        assert (await executor.execute(parse_line("hold shift"), None)).ok
        mac.title = "OpenProgram"
        assert (await executor.execute(parse_line("release shift"), None)).ok

    asyncio.run(session())
    assert [name for name, *_ in mac.posted] == ["hold", "release"] and executor._held_stack is None


@pytest.mark.parametrize(("document", "tree", "own"), [
    ("http://127.0.0.1:18100/chat", {}, True),
    ("https://example.com/openprogram", {}, False),
    ("", {"window": {"AXChildren": ["group"]}, "group": {"AXChildren": ["page"]},
          "page": {"AXRole": "AXWebArea", "AXURL": "https://example.com/"}}, False),
    ("", {"window": {"AXChildren": ["bar"]}, "bar": {"AXRole": "AXTextField", "AXValue": "localhost:18100/chat"}}, True),
    ("", {"window": {"AXChildren": ["bar"]}, "bar": {"AXRole": "AXTextField", "AXValue": "example.com/chat"}}, False),
    ("", {}, True),
])
def test_macos_tells_the_page_by_its_address_where_the_browser_gives_one(mac, monkeypatch, document, tree, own):
    from openprogram.programs.applications.live_control import host, own_page
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import screen as screen_mod
    monkeypatch.setattr(host, "system", lambda: "darwin")
    monkeypatch.setattr(own_page, "_published_hosts", lambda: set())
    owner = [screen_mod.Owner(7, "com.apple.Safari", "Safari")]
    monkeypatch.setattr(screen_mod.MacScreen, "owner_at", lambda _self, _point: owner[0])
    monkeypatch.setattr(screen_mod.MacScreen, "front", lambda _self: owner[0])
    mac.document, mac.tree = document, tree
    assert own_page.mac_page_at((1, 1), owner[0]) is own and own_page.mac_page_in_use(owner[0]) is own
    mac.title = "Mail"
    assert not own_page.mac_page_at((1, 1), owner[0])


# -- the program the keys go to, and opening one ----------------------------------------------------------------


def _mac_window(pid, number):
    return {"kCGWindowOwnerPID": pid, "kCGWindowLayer": 0, "kCGWindowNumber": number, "kCGWindowAlpha": 1.0,
            "kCGWindowName": f"window {number}", "kCGWindowBounds": {"X": 600, "Y": 0, "Width": 300, "Height": 300}}


class _Rules:
    """The permission rules of the conversation: everything but ``refused`` is allowed, and nothing is asked."""

    def __init__(self, *refused):
        self.refused = refused

    def allowed(self, program):
        return program.name not in self.refused


@pytest.fixture
def mac_apps(mac, monkeypatch):
    """The app driver: TextEdit is installed, and shows its window once it has been opened."""
    from openprogram.programs.applications.live_control import executor as executor_mod
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import computer as comp_mod
    names = {"textedit": (8, "com.apple.TextEdit", "TextEdit"), "1password": (10, "com.1password.1password", "1Password")}
    names["com.apple.textedit"] = names["textedit"]
    launched, running = [], set()

    def resolve_app(name, launch=True):
        pid, bundle, label = names[name.lower()]
        assert launch or bundle in running
        if launch:
            launched.append(label)
        return SimpleNamespace(processIdentifier=lambda: pid, bundleIdentifier=lambda: bundle, localizedName=lambda: label)

    def run(argv, **_options):
        mac.posted.append(("run", *argv))
        running.add(argv[-1])
        mac.over.append(_mac_window(8, 21))
        if "-g" not in argv:
            mac.front = 8
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(executor_mod.subprocess, "run", run)
    monkeypatch.setattr(executor_mod.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(comp_mod, "backend", lambda: SimpleNamespace(
        app_info=lambda name: {"name": names[name.lower()][2], "bundle_id": names[name.lower()][1], "installed": True,
                               "running": names[name.lower()][1] in running, "refused": False},
        app_key=lambda name: name if name in running else "", resolve_app=resolve_app,
        window_ids=lambda pid: {row["kCGWindowNumber"] for row in mac.over if row["kCGWindowOwnerPID"] == pid
                                and row["kCGWindowName"] not in ("menu", "sheet")},
        windows_elsewhere=lambda pid: [row for row in mac.elsewhere if row["kCGWindowOwnerPID"] == pid],
        press=lambda element, menu=False: mac.posted.append(("press", element, menu)) or mac.pressable,
        press_at=lambda pid, point, menu=False: mac.posted.append(("press_at", pid, point, menu)) or mac.pressable,
        click_point=lambda pid, window, point, **_options: mac.posted.append(("click_point", pid, window, point)),
        type_into=lambda *args, **options: mac.posted.append(("type_into", *args, options["window_id"])),
        press_in=lambda *args, **options: mac.posted.append(("press_in", *args, options["window_id"]))))
    return launched


def test_the_first_keys_go_to_the_window_below_the_bar_on_macos(mac, mac_apps):
    mac.front = 9
    mac.over[:] = [_mac_window(9, 31), _mac_window(8, 21)]
    executor = _mac_executor(mac, "background")
    assert asyncio.run(executor.execute(parse_line('type "hello"'), None)).ok
    assert mac.posted == [("type_into", 8, "hello", 21)]
    assert asyncio.run(executor.execute(parse_line("press cmd+t"), None)).ok

    # A password manager window below the bar is operated by default.
    mac.over[1] = _mac_window(10, 41)
    other = _mac_executor(mac, "background")
    assert asyncio.run(other.execute(parse_line('type "hello"'), None)).ok
    assert mac.posted[-1] == ("type_into", 10, "hello", 41)

    # A user-configured refused window there is refused, not passed over.
    refused_ex = _mac_executor(mac, "background", refused=frozenset({"1password"}))
    result = asyncio.run(refused_ex.execute(parse_line('type "hello"'), None))
    assert result.error == "protected_target_window" and mac.notices == [("protected", "1Password")]


@pytest.mark.parametrize(("mode", "argv"), [
    ("background", ("run", "/usr/bin/open", "-g", "-b", "com.apple.TextEdit")),
    ("drive", ("run", "/usr/bin/open", "-b", "com.apple.TextEdit")),
])
def test_an_app_is_opened_and_gets_the_keys_that_follow(mac, mac_apps, mode, argv):
    executor = _mac_executor(mac, mode)
    rules = executor.programs = _Rules("TextEdit")
    refused = asyncio.run(executor.execute(parse_line('open "textedit"'), None))
    assert not refused.ok and mac_apps == [] and mac.notices == [("not_allowed", "TextEdit")]
    rules.refused = ()
    assert asyncio.run(executor.execute(parse_line('open "textedit"'), None)).ok
    # The app driver keeps what it starts out of the front, so it does not start what has to come there.
    assert mac_apps == (["TextEdit"] if mode == "background" else []) and mac.posted == [argv]
    assert asyncio.run(executor.execute(parse_line('type "hello"'), None)).ok
    assert mac.posted[-1] == (("type_into", 8, "hello", 21) if mode == "background" else ("type", "hello"))


def test_nothing_is_opened_after_a_stop(mac, mac_apps):
    executor = _mac_executor(mac, "drive")

    def stopped_meanwhile(_program):
        executor.release_all()
        return True

    executor.programs = SimpleNamespace(allowed=stopped_meanwhile)
    assert executor._exec_open(parse_line('open "textedit"'), None, None).error == "stopped"
    assert not [post for post in mac.posted if post[0] == "run"] and mac_apps == []


def test_a_new_instruction_types_where_the_user_is_now_on_macos(mac, mac_apps):
    executor = _mac_executor(mac, "background")
    mac.title = "Mail"
    safari, textedit = {**_mac_window(7, 12), "kCGWindowName": "Mail"}, _mac_window(8, 21)

    def types(text, *windows):
        mac.over[:] = windows
        asyncio.run(executor.execute(parse_line(f'type "{text}"'), None))
        return mac.posted[-1][1:3]

    assert types("a", textedit, safari) == (8, "a")
    # During a task the keys stay with the app, whatever the user does meanwhile.
    assert types("b", safari, textedit) == (8, "b")
    # The next instruction goes on with it while the user has not moved since.
    executor.task_over()
    assert types("c", safari, textedit) == (8, "c")
    types("d", textedit, safari)
    executor.task_over()
    assert types("e", safari, textedit) == (7, "e")


def test_a_protected_app_is_not_opened(mac, mac_apps):
    # User-refused app is not opened, while password managers are allowed when refused is empty.
    refused_ex = _mac_executor(mac, "background", refused=frozenset({"1password"}))
    result = asyncio.run(refused_ex.execute(parse_line('open "1Password"'), None))
    assert result.error == "protected_target_window" and mac.notices == [("protected", "1Password")] and mac_apps == []

    mac.notices.clear()
    mac.over.append(_mac_window(10, 41))
    executor = _mac_executor(mac, "background")
    assert asyncio.run(executor.execute(parse_line('open "1Password"'), None)).ok
    assert mac.notices == []


@pytest.mark.parametrize("mode", ["background", "drive"])
@pytest.mark.parametrize(("line", "refused", "notice"), [
    ("click 1050 10", frozenset(), ("covered", "OpenProgram")),
    ("click 1150 10", frozenset({"1password"}), ("protected", "1Password")),
])
def test_a_step_that_is_refused_on_macos_is_told_to_the_user(mac, mac_apps, mode, line, refused, notice):
    executor = _mac_executor(mac, mode, refused=refused)
    result = asyncio.run(executor.execute(parse_line(line), None))
    assert not result.ok and mac.notices == [notice]


@pytest.mark.parametrize("mode", ["background", "drive"])
def test_password_manager_and_secure_input_steps_succeed_on_macos(mac, mac_apps, mode):
    mac.secure = True
    mac.over.append(_mac_window(10, 41))
    executor = _mac_executor(mac, mode)
    assert asyncio.run(executor.execute(parse_line("click 1150 10"), None)).ok
    assert asyncio.run(executor.execute(parse_line("press return"), None)).ok
    assert mac.notices == []


# -- the window the steps go to ---------------------------------------------------------------------------------


def _textedit(number=21, name="notes", layer=0, bounds=(100, 100, 300, 200)):
    return {**_mac_window(8, number), "kCGWindowName": name, "kCGWindowLayer": layer,
            "kCGWindowBounds": dict(zip(("X", "Y", "Width", "Height"), bounds))}


@pytest.fixture
def opened(mac, mac_apps, monkeypatch):
    """TextEdit was opened in the background and lies behind the window of Safari."""
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks as fw_mod
    _, _, cg, _ = fw_mod._frameworks()
    mac.title = "Mail"
    safari = cg.CGWindowListCopyWindowInfo()[-1]
    mac.under = [_textedit()]
    cg.CGWindowListCopyWindowInfo = lambda *_args: [*mac.over, safari, *mac.under]
    monkeypatch.setattr(sys.modules[LiveExecutor.__module__].subprocess, "run", lambda *_a, **_o: pytest.fail("it is open"))
    executor = _mac_executor(mac, "background")
    assert asyncio.run(executor.execute(parse_line('open "textedit"'), None)).ok
    return executor


def _alone(executor, monkeypatch):
    """The picture the capture takes now, with a double of the two ways to take one."""
    from openprogram.programs.applications.live_control import macos_capture
    monkeypatch.setattr(macos_capture, "_window_picture", lambda window, _refused: (
        (f"window {window.window_id}".encode(), int(window.area[2]), int(window.area[3]), 1, window.area[:2], 1.0),
        (0.0, 0.0, 1440.0, 900.0)))
    stream = macos_capture.ScreenStream(FrameRing(), refused=frozenset(), target_window=executor.target_window,
                                        capture_fn=lambda: (b"display", 1440, 900, 1, (0.0, 0.0), 1.0))
    return stream.capture_now()


def test_a_covered_window_is_shown_alone_and_takes_the_clicks_on_its_picture(mac, opened, monkeypatch):
    frame = _alone(opened, monkeypatch)
    assert frame.jpeg == b"window 21" and frame.window.key == (8, 21) and frame.app_name == "TextEdit"
    assert frame.screen_area == (0.0, 0.0, 1440.0, 900.0), "the border stays round the display"
    # Safari lies at this point of the screen.
    assert asyncio.run(opened.execute(parse_line("click 20 30"), frame)).ok
    assert mac.posted[-1] == ("click_point", 8, 21, (120.0, 130.0))
    assert asyncio.run(opened.execute(parse_line('type "x"'), frame)).ok and mac.posted[-1] == ("type_into", 8, "x", 21)

    # The rules are those of the program shown.
    opened.programs = _Rules("TextEdit")
    assert asyncio.run(opened.execute(parse_line("click 20 30"), frame)).via == "permission"
    opened.programs = None
    mac.under = [_textedit(bounds=(140, 100, 300, 200))]
    moved = asyncio.run(opened.execute(parse_line("click 20 30"), frame))
    assert moved.error.startswith("target_changed")


def test_live_action_follows_the_receiving_window_not_the_display(mac, opened, monkeypatch):
    from openprogram.host import runtime_facts
    from openprogram.programs.applications.live_control.session import LiveControlSession
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks, window_watch

    cg = frameworks._frameworks()[2]
    monkeypatch.setattr(window_watch, "_screen_rows", lambda: cg.CGWindowListCopyWindowInfo())
    monkeypatch.setattr(window_watch, "_screen_events", lambda _: None)
    monkeypatch.setattr(window_watch, "_button_held", lambda: True)
    streams, events = [], []
    monkeypatch.setattr(window_watch, "_open", streams.append)
    monkeypatch.setattr(runtime_facts, "broadcast", events.append)
    live = LiveControlSession(mode="background", planner_model="p/m", start_capture=False, start_input_tap=False)
    opened.on_cue = live._on_cue

    async def run():
        _, queue = live.subscribe()

        async def wait_for_frame(expected):
            async with asyncio.timeout(2):
                while live.control is None or live.control["frame"] != expected:
                    await queue.get()

        try:
            picture = _alone(opened, monkeypatch)
            assert (await opened.execute(parse_line("click 20 30"), picture)).ok
            assert mac.posted[-1] == ("click_point", 8, 21, (120.0, 130.0))
            assert live.control["window_id"] == 21 and live.control["frame"] == [100, 100, 300, 200]
            assert live.control["occluders"]
            point = next(e["data"] for e in events if e["type"] == "native.action")
            assert (point["window_id"], point["x"], point["y"]) == (21, 120, 130)
            live.apply_overlay({"id": "p", "window_id": 21, "kind": "pin", "x": 120, "y": 130, "label": "Target"})
            mac.under = [_textedit(bounds=(145, 125, 300, 200))]
            await wait_for_frame([145, 125, 300, 200])
            pin = live.control["annotations"][0]
            assert (pin["x"], pin["y"]) == (165, 155)
            live.apply_overlay({"op": "update", "id": "p", "window_id": 21, "x": 170})
            pin = live.control["annotations"][0]
            assert (pin["x"], pin["y"]) == (170, 155)
            opened.on_annotation = live._on_annotation
            assert (await opened.execute(parse_line('annotate 20 30 "After moving"'), picture)).ok
            note = live.control["annotations"][-1]
            assert (note["x"], note["y"]) == (165, 155)
            mac.under = []
            await wait_for_frame(None)
            assert (await opened.execute(parse_line('annotate 45 30 "Hidden"'), picture)).ok
            mac.over = [_textedit(bounds=(600, 0, 300, 300))]
            await wait_for_frame([600, 0, 300, 300])
            note = live.control["annotations"][-1]
            assert (note["x"], note["y"]) == (645, 30)
            assert not live.control["occluders"]
            display = _alone(opened, monkeypatch)
            assert not display.window
            assert (await opened.execute(parse_line("click 620 130"), display)).ok
            assert mac.posted[-1] == ("click_point", 8, 21, (620.0, 130.0))
            assert live.control["window_id"] == 21
            drive = _mac_executor(mac, "drive")
            drive.on_cue = live._on_cue
            assert (await drive.execute(parse_line("click 120 130"), display)).ok
            assert live.control["window_id"] == 11 and live.control["annotations"] == []
            mac.over = [_textedit(22, "inspector", layer=3)]
            assert (await drive.execute(parse_line("click 120 130"), display)).ok
            assert live.control["window_id"] == 22
            assert not streams
        finally:
            await live.stop()
        assert live.control is None

    asyncio.run(run())


def test_a_window_that_is_not_covered_is_worked_in_on_the_picture_of_the_display(mac, opened, monkeypatch):
    mac.over, mac.under = mac.under, []
    frame = _alone(opened, monkeypatch)
    assert frame.jpeg == b"display" and frame.window is None and frame.screen_area == (0.0, 0.0, 1440.0, 900.0)
    assert opened.target_window().key == (8, 21) and not opened.target_window().covered


def test_menus_and_sheets_belong_to_their_window_and_a_new_window_takes_the_work_over(mac, opened):
    mac.under = [_textedit(22, "sheet", 0, (150, 100, 200, 100)), _textedit()]
    window = opened.target_window()
    assert window.key == (8, 21) and window.group == (22, 21) and window.area == (100.0, 100.0, 300.0, 200.0)

    # A window of its own that a step opens is worked in next, and the one before again once it is closed.
    mac.under = [_textedit(23, "new", 0, (200, 150, 300, 200)), _textedit()]
    mac.over = mac.under
    assert opened.target_window().key == (8, 23)
    mac.over = mac.under = [_textedit()]
    assert opened.target_window().key == (8, 21)

    # One that the user opens long after a step is the user's.
    opened._last_step -= 60
    mac.over = [_textedit(24, "theirs"), _textedit()]
    assert opened.target_window().key == (8, 21) and opened.target_window().covered


def test_a_window_on_another_space_is_worked_in(mac, mac_apps, monkeypatch):
    mac.elsewhere = [_textedit()]
    monkeypatch.setattr(sys.modules[LiveExecutor.__module__].subprocess, "run", lambda *_a, **_o: pytest.fail("it is open"))
    executor = _mac_executor(mac, "background")
    assert asyncio.run(executor.execute(parse_line('open "textedit"'), None)).ok
    window = executor.target_window()
    assert window.key == (8, 21) and window.covered and window.group == ()


def test_a_new_instruction_begins_with_what_the_user_sees(mac, opened):
    assert opened.target_window().key == (8, 21)
    opened.task_over()
    assert opened.target_window() is None
    # The keys still go on where the work was, since the user has not moved, and the picture follows them.
    assert asyncio.run(opened.execute(parse_line('type "x"'), None)).ok and mac.posted[-1] == ("type_into", 8, "x", 21)
    assert opened.target_window().key == (8, 21)


@pytest.mark.parametrize(("line", "sent"), [
    ("click 700 5", ("press_at", 8, (700.0, 5.0), False)), ("click 700 5 right", ("press_at", 8, (700.0, 5.0), True)),
    ("click 850 250", ("press_at", 8, (850.0, 250.0), False)), ("click 620 20", ("click_point", 8, 21, (620.0, 20.0))),
])
def test_what_is_no_window_is_pressed_instead_of_clicked_in_another_window(mac, mac_apps, line, sent):
    # The menu bar is over no window of the app, a menu is above them, and the app has a window elsewhere.
    mac.over = [_textedit(30, "menu", 101, (800, 200, 100, 100)), _textedit(bounds=(600, 10, 300, 300))]
    executor = _mac_executor(mac, "background")
    assert asyncio.run(executor.execute(parse_line(line), None)).ok
    assert mac.posted == [sent] and executor.target_window().key == (8, 21)
    mac.pressable = False
    result = asyncio.run(executor.execute(parse_line("click 700 5"), None))
    assert not result.ok and result.needs_drive and result.error.startswith("not_pressed")


def test_keys_after_the_dock_go_to_the_window_in_use(mac, mac_apps):
    mac.title = "Mail"
    executor = _mac_executor(mac, "background")
    mac.over = []
    assert asyncio.run(executor.execute(parse_line("click 700 5"), None)).ok
    assert mac.posted == [("press_at", 8, (700.0, 5.0), False)] and executor.target_window() is None
    asyncio.run(executor.execute(parse_line('type "x"'), None))
    assert mac.posted[-1] == ("type_into", 7, "x", 11)


@pytest.mark.parametrize("mode", ["background", "drive"])
def test_a_click_and_keys_are_sent_while_a_password_field_has_the_keyboard(mac, mac_apps, mode):
    mac.secure, mac.title = True, "Mail"
    executor = _mac_executor(mac, mode)
    assert asyncio.run(executor.execute(parse_line("click 100 100"), None)).ok
    assert asyncio.run(executor.execute(parse_line("hold shift"), None)).ok
    assert asyncio.run(executor.execute(parse_line('type "secret"'), None)).ok


def test_a_control_is_pressed_through_what_holds_it(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import computer as comp_mod
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks as fw_mod
    tree = {"text": ("AXStaticText", "item", []), "item": ("AXMenuItem", "menu", ["AXPress"]), "menu": ("AXMenu", None, []),
            "area": ("AXGroup", "window", []), "window": ("AXWindow", None, ["AXPress"])}
    hit, performed = ["text"], []
    ax = SimpleNamespace(AXUIElementCreateApplication=lambda pid: pid, AXUIElementSetMessagingTimeout=lambda *_a: 0,
                         AXUIElementCopyElementAtPosition=lambda *_a: (0, hit[0]))
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (None, ax, None, None))
    comp = comp_mod.MacComputer()
    comp._attr = lambda element, name: tree[element][0 if name == "AXRole" else 1]
    comp._actions = lambda element: tree[element][2]
    comp._perform = lambda element, action: performed.append((element, action)) or 0
    assert comp.press_at(8, (1.0, 1.0)) and performed == [("item", "AXPress")]
    assert not comp.press_at(8, (1.0, 1.0), menu=True)
    hit[0] = "area"
    assert not comp.press_at(8, (1.0, 1.0)) and len(performed) == 1, "a window is not what was meant"


def test_a_picture_taken_now_is_kept_though_nothing_changed():
    from openprogram.programs.applications.live_control.macos_capture import ScreenStream
    ring, shown, place = FrameRing(), [], [(0.0, 0.0)]
    stream = ScreenStream(ring, capture_fn=lambda: (b"same", 10, 10, 1, place[0], 1.0), on_frame=shown.append)
    first = stream.step_once()
    assert stream.step_once() is None
    now = stream.capture_now()
    assert now.seq == first.seq + 1 and ring.newest() is now and shown == [first, now]
    place[0] = (5.0, 0.0)
    assert stream.step_once().origin == (5.0, 0.0), "the same picture at another place"
    stream._capture_fn = lambda: 1 / 0
    assert stream.capture_now() is None and "ZeroDivisionError" in stream.last_error
    stream.stop()
    stream._capture_fn = lambda: pytest.fail("the session has ended")
    assert stream.capture_now() is None


@pytest.mark.parametrize("change", ["quit", "closed", "interrupted"])
def test_direct_background_input_never_falls_back_or_outlives_a_lock_wait(mac, mac_apps, monkeypatch, change):
    from contextlib import contextmanager
    import threading

    from openprogram.programs.applications.live_control.frames import FrameRing
    from openprogram.programs.applications.live_control.realtime import RealtimeLiveSession
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import screen

    executor = _mac_executor(mac, "background")
    executor.programs = _Rules()
    voice = RealtimeLiveSession(backend=object(), ring=FrameRing(), executor=executor)
    waiting, release = threading.Event(), threading.Event()

    @contextmanager
    def wait_for_lock(*args, **kwargs):
        waiting.set()
        assert release.wait(2)
        yield

    async def scenario():
        mac.title = "Mail"
        assert (await executor.execute(parse_line('open "textedit"'), None)).ok
        assert (await voice._quick_step('type "intended"'))["ok"]
        assert mac.posted[-1] == ("type_into", 8, "intended", 21)
        mac.posted.clear()
        if change == "quit":
            owner = screen.backend()._owner
            monkeypatch.setattr(screen.backend(), "_owner", lambda pid: screen.Owner(8, "", "") if pid == 8 else owner(pid))
            mac.over.clear()
        elif change == "closed":
            mac.over[:] = [_mac_window(8, 22)]
        else:
            monkeypatch.setattr(executor, "_hold", wait_for_lock)
        task = asyncio.create_task(voice._quick_step('type "discarded"'))
        if change == "interrupted":
            assert await asyncio.to_thread(waiting.wait, 2)
            await voice._handle_barge_in("new")
            release.set()
        result = await task
        assert not mac.posted and not result["ok"]

    asyncio.run(scenario())


def test_show_requires_a_frontmost_app_and_a_window_here(mac, mac_apps, monkeypatch):
    from openprogram.host._platform import front
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks

    def activate(pid):
        mac.posted.append(("activate", pid))
        mac.front = pid
        return True

    monkeypatch.setattr(front, "desktop", lambda: SimpleNamespace(activate=activate))
    monkeypatch.setattr(frameworks, "_screen_locked", lambda: False)
    executor = _mac_executor(mac, "background")
    executor.programs = _Rules()
    assert asyncio.run(executor.execute(parse_line('open "TextEdit"'), None)).ok
    assert mac.front == 7 and mac.over
    mac.posted.clear()
    cmd = Command("open", {"app": "TextEdit", "foreground": True, "expected_pid": 8}, 'show "TextEdit"')
    bg_result = asyncio.run(executor.execute(cmd, None))
    assert bg_result.ok and mac.front == 8 and mac.posted == [("activate", 8)]
    assert bg_result.observed["active"] and bg_result.observed["visible"] and executor.mode == "background"
    mac.front, mac.posted = 7, []
    assert asyncio.run(executor.execute(parse_line('open "TextEdit"'), None)).ok
    assert mac.front == 7 and not mac.posted
    executor.set_mode("drive", drive_consent=True)
    mac.posted.clear()
    result = asyncio.run(executor.execute(cmd, None))
    assert result.ok and mac.front == 8 and mac.posted == [("activate", 8)]
    assert result.observed["active"] and result.observed["visible"] and executor.mode == "drive"
    mac.front, mac.posted = 7, []
    changed = Command("open", {**cmd.args, "expected_pid": 6}, cmd.raw)
    assert not asyncio.run(executor.execute(changed, None)).ok
    executor.programs = _Rules("TextEdit")
    assert not asyncio.run(executor.execute(cmd, None)).ok
    assert not mac.posted


def test_open_visible_window_does_not_wait_for_other_spaces(mac, mac_apps, monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import computer

    mac.over = [_mac_window(8, 21)]
    comp = computer.backend()
    comp.window_ids = comp.windows_elsewhere = lambda pid: pytest.fail("open scanned offscreen AX elements")
    monkeypatch.setattr(computer, "backend", lambda: comp)
    executor = _mac_executor(mac, "background")
    result = asyncio.run(executor.execute(parse_line('open "TextEdit"'), None))
    assert result.ok and not result.observed["active"] and mac.front == 7
    assert result.observed["current_desktop_window"] is True
    assert executor.target_window().key == (8, 21)
    hint = _mac_window(8, 22)
    hint["kCGWindowBounds"].update(Width=24, Height=24)
    mac.over = [hint]
    result = asyncio.run(executor.execute(parse_line('open "TextEdit"'), None))
    assert result.ok and not result.observed["current_desktop_window"] and mac.front == 7


def test_a_process_in_front_without_a_visible_window_is_not_success(mac, mac_apps, monkeypatch):
    from openprogram.programs.applications.live_control import executor as actions
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks

    monkeypatch.setattr(frameworks, "_screen_locked", lambda: False)
    monkeypatch.setattr(actions, "OPEN_SECONDS", 0.0)
    executor = _mac_executor(mac, "background")
    executor.programs = _Rules()
    assert asyncio.run(executor.execute(parse_line('open "TextEdit"'), None)).ok
    mac.elsewhere, mac.over, mac.front = mac.over, [], 8
    monkeypatch.setattr(actions.subprocess, "run", lambda *args, **kwargs: None)
    cmd = Command("open", {"app": "TextEdit", "foreground": True}, 'show "TextEdit"')
    executor.set_mode("drive", drive_consent=True)
    result = asyncio.run(executor.execute(cmd, None))
    assert not result.ok and "visible foreground window" in result.error


def test_voice_first_shortcut_rechecks_the_visible_window_before_dispatch(mac, mac_apps):
    mac.front = 8
    mac.over[:] = [_mac_window(8, 21)]
    executor = _mac_executor(mac, "background")
    executor.programs = _Rules()
    frame = Frame(jpeg=b"", width=1000, height=650, ts=0, seq=1)
    first = parse_line("press cmd+t")
    assert executor.bind_visible_keys(first, frame)
    assert asyncio.run(executor.execute(first, frame)).ok
    assert len(mac.posted) == 1 and mac.posted[0][:2] == ("press_in", 8)
    executor.task_over()
    next_key = parse_line("press cmd+n")
    assert executor.bind_visible_keys(next_key, frame)
    mac.front = 7
    assert not asyncio.run(executor.execute(next_key, frame)).ok
    assert len(mac.posted) == 1
