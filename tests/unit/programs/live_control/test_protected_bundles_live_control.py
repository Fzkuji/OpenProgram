"""Unit tests verifying Live Control capture and executor obey protected_bundles and refused_apps."""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from openprogram.programs.applications.live_control import executor as exec_mod
from openprogram.programs.applications.live_control import macos_capture
from openprogram.programs.applications.live_control.commands import parse_line
from openprogram.programs.applications.live_control.executor import LiveExecutor
from openprogram.programs.applications.live_control.frames import Frame, FrameRing
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import protected_bundles
from openprogram.programs.tools.computer_use.computer_use.desktop.macos import screen as screen_mod


@pytest.fixture(autouse=True)
def _isolate_locks(monkeypatch, tmp_path):
    from openprogram.programs.tools.computer_use.computer_use.routing import locks

    monkeypatch.setattr(locks, "_root", lambda: tmp_path / "locks")


def test_macos_capture_has_no_builtin_dropped_bundles():
    assert not hasattr(macos_capture, "DROPPED_BUNDLES")


def test_live_control_capture_excludes_own_and_user_refused_apps_only(monkeypatch):
    config_state = {"computer_use": {"refused_apps": ["com.example.Vault", "Signal"]}}
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: config_state)

    captured_hidden: list[object] = []

    class FakeScreen:
        def displays(self):
            return [screen_mod.Display(id=1, origin=(0.0, 0.0), size=(1200.0, 800.0), backing=1.0, main=True)]

        def capture(self, display, scale, *, hidden):
            captured_hidden.append(hidden)
            return b"fake-png"

    monkeypatch.setattr(screen_mod, "backend", lambda: FakeScreen())
    monkeypatch.setattr(macos_capture, "_png_to_jpeg", lambda _png: (b"\xff\xd8\xff\xd9", 1200, 800))

    stream = macos_capture.ScreenStream(FrameRing())
    # Mutate config after session start: snapshot must stay as read once at session start.
    config_state["computer_use"] = {"refused_apps": ["OtherApp"]}

    stream.step_once()
    assert len(captured_hidden) == 1
    hidden = captured_hidden[0]

    assert hidden(screen_mod.Owner(10, "ai.openprogram.desktop.dev", "OpenProgram Dev")) is True
    # Password managers and system auth windows are NOT hidden unless explicitly in refused_apps.
    assert hidden(screen_mod.Owner(11, "com.1password.1password", "1Password")) is False
    assert hidden(screen_mod.Owner(12, "com.apple.keychainaccess", "Keychain Access")) is False
    assert hidden(screen_mod.Owner(17, "com.apple.securityagent", "SecurityAgent")) is False
    assert hidden(screen_mod.Owner(18, "com.apple.passwords", "Passwords")) is False
    assert hidden(screen_mod.Owner(19, "com.bitwarden.desktop", "Bitwarden")) is False
    assert hidden(screen_mod.Owner(13, "com.example.vault", "Vault")) is True
    assert hidden(screen_mod.Owner(14, "com.example.messenger", "Signal")) is True
    # Config changed mid-session does not affect the active stream's snapshot.
    assert hidden(screen_mod.Owner(15, "com.example.other", "OtherApp")) is False
    assert hidden(screen_mod.Owner(16, "com.apple.Safari", "Safari")) is False

    # A new session picks up the updated refused_apps list.
    stream2 = macos_capture.ScreenStream(FrameRing())
    stream2.step_once()
    hidden2 = captured_hidden[-1]
    assert hidden2(screen_mod.Owner(15, "com.example.other", "OtherApp")) is True
    assert hidden2(screen_mod.Owner(13, "com.example.vault", "Vault")) is False


def test_live_control_drive_blocks_refused_apps_and_dev_app(monkeypatch):
    config_state = {"computer_use": {"refused_apps": ["com.example.vault", "Signal"]}}
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: config_state)

    posted: list[object] = []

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

        def CGEventSourceCreate(self, _state):
            return {}

        def CGEventSourceSetUserData(self, _source, _tag):
            return None

        def CGEventCreateMouseEvent(self, _source, kind, point, button):
            return ("mouse", kind, point, button)

        def CGEventCreateKeyboardEvent(self, _source, keycode, down):
            return ("key", keycode, down)

        def CGEventSetFlags(self, _ev, _flags):
            return None

        def CGEventSetIntegerValueField(self, _ev, _field, _val):
            return None

        def CGEventKeyboardSetUnicodeString(self, _ev, _length, _text):
            return None

        def CGEventPost(self, _tap, ev):
            posted.append(ev)

    monkeypatch.setattr(exec_mod, "_cg_module", lambda: FakeCG(), raising=False)

    current_owner = [screen_mod.Owner(500, "com.apple.Safari", "Safari")]

    def owner_at(pt):
        if pt[0] >= 500:
            return screen_mod.Owner(702, "com.example.chat", "Signal")
        return current_owner[0]

    fake_screen = SimpleNamespace(
        _lock=threading.Lock(),
        secure_input=lambda: False,
        focus_is_password=lambda: False,
        owner_at=owner_at,
        front=lambda: current_owner[0],
        pointer=lambda: (100.0, 100.0),
    )
    monkeypatch.setattr(screen_mod, "backend", lambda: fake_screen)

    frame = Frame(jpeg=b"x", width=800, height=600, ts=1.0, seq=1, scale=1.0, origin=(0.0, 0.0))
    ex = LiveExecutor(mode="drive", drive_consent=True)
    # Config change mid-session does not affect existing executor snapshot.
    config_state["computer_use"] = {"refused_apps": []}

    async def scenario():
        for owner in (
            screen_mod.Owner(701, "com.example.vault", "Vault"),
            screen_mod.Owner(702, "com.example.chat", "Signal"),
        ):
            current_owner[0] = owner
            res_click = await ex.execute(parse_line("click 100 120"), frame)
            assert res_click.ok is False and "protected" in (res_click.error or "")
            res_type = await ex.execute(parse_line('type "secret"'), frame)
            assert res_type.ok is False and res_type.error == "protected_target_window"
            assert not posted

        # Dragging from Safari onto a refused app (Signal at x>=500) is also blocked.
        current_owner[0] = screen_mod.Owner(500, "com.apple.Safari", "Safari")
        res_drag = await ex.execute(parse_line("drag 100 120 600 120"), frame)
        assert res_drag.ok is False and "protected" in (res_drag.error or "")
        assert not posted

        # Ordinary Safari click succeeds.
        res_ok = await ex.execute(parse_line("click 100 120"), frame)
        assert res_ok.ok is True and posted

    asyncio.run(scenario())


def test_live_control_background_blocks_refused_apps_by_name_or_bundle(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import (
        computer as comp_mod,
        frameworks as fw_mod,
    )

    monkeypatch.setattr(
        "openprogram.state.user.config.read_config",
        lambda: {"computer_use": {"refused_apps": ["Signal", "com.example.vault"]}},
    )

    clicked: list[object] = []
    target_state = {"pid": 4242, "bundle": "com.example.chat", "name": "Signal"}

    class FakeApp:
        def processIdentifier(self):
            return target_state["pid"]

        def bundleIdentifier(self):
            return target_state["bundle"]

        def localizedName(self):
            return target_state["name"]

    class FakeComp:
        def resolve_app(self, _name, launch=False):
            return FakeApp()

        def _background_click(self, *args):
            clicked.append(args)

    fake_cg = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda _opt, _wid: [],
    )
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (None, None, fake_cg, None))
    monkeypatch.setattr(comp_mod, "backend", lambda: FakeComp())

    fake_screen = SimpleNamespace(
        secure_input=lambda: False,
        focus_is_password=lambda: False,
        owner_at=lambda _pt: screen_mod.Owner(target_state["pid"], target_state["bundle"], target_state["name"]),
        _owner=lambda pid, name="": screen_mod.Owner(pid, target_state["bundle"], name or target_state["name"]),
    )
    monkeypatch.setattr(screen_mod, "backend", lambda: fake_screen)

    frame = Frame(jpeg=b"x", width=800, height=600, ts=1.0, seq=1, scale=1.0, origin=(0.0, 0.0))
    ex = LiveExecutor(mode="background", target_app="Signal")

    async def scenario():
        # Refused by display name ("Signal")
        res_name = await ex.execute(parse_line('type "hello"'), frame)
        assert res_name.ok is False and res_name.error == "protected_target_window"

        # Refused by bundle ("com.example.vault")
        target_state.update(bundle="com.example.vault", name="Vault")
        res_bundle = await ex.execute(parse_line("click 100 100"), frame)
        assert res_bundle.ok is False and "protected" in (res_bundle.error or "")

        assert not clicked

    asyncio.run(scenario())


def test_only_the_bar_is_passed_over_and_openprograms_main_window_is_operated(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks

    owners = {
        1: screen_mod.Owner(1, "ai.openprogram.desktop", "OpenProgram"),
        2: screen_mod.Owner(2, "com.apple.TextEdit", "TextEdit"),
        3: screen_mod.Owner(3, "com.1password.1password", "1Password"),
        4: screen_mod.Owner(4, "com.example.secret", "SecretApp"),
    }
    whole = {"X": 0, "Y": 0, "Width": 800, "Height": 600}
    shown = [(1, 3), (2, 0)]  # program and level: the bar floats over TextEdit
    cg = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1, kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda *_args: [
            {"kCGWindowOwnerPID": pid, "kCGWindowBounds": whole, "kCGWindowLayer": level, "kCGWindowAlpha": 1}
            for pid, level in shown])
    monkeypatch.setattr(frameworks, "_frameworks", lambda: (None, None, cg, None))
    notices = []
    screen = SimpleNamespace(
        owner_at=lambda _point: owners[1], _owner=lambda pid, name="": owners[pid])
    executor = LiveExecutor(mode="background", refused=frozenset({"secretapp"}))
    executor.on_notice = lambda code, app="": notices.append((code, app))
    monkeypatch.setattr(screen_mod, "backend", lambda: screen)
    point, click = (10.0, 10.0), parse_line("click 10 10")

    assert executor._check_safe_target(screen, point) is None
    assert executor._program_for(click, None, point).name == "TextEdit"
    executor.mode = "drive"
    assert executor._check_safe_target(screen, point).startswith("covered")
    assert executor._program_for(click, None, point) is None
    # The main window in front, alone and below the bar.
    shown[:] = [(1, 0), (2, 0)]
    assert executor._check_safe_target(screen, point) is None
    assert executor._program_for(click, None, point).name == "OpenProgram"
    executor.mode = "background"
    shown.insert(0, (1, 3))
    assert executor._program_for(click, None, point).name == "OpenProgram"
    # Password manager is NOT blocked unless user listed it in refused_apps.
    shown[:] = [(1, 3), (3, 0)]
    assert executor._check_safe_target(screen, point) is None
    # User-refused app is blocked.
    shown[:] = [(1, 3), (4, 0)]
    assert "SecretApp is protected" in executor._check_safe_target(screen, point)
    assert [code for code, _app in notices] == ["covered", "protected"]


def test_openprogram_is_an_app_like_another_for_live_control_only(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import base

    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {})
    own = ("ai.openprogram.desktop", "OpenProgram")
    apps = base.RefusedApps(frozenset({"ai.openprogram.desktop"}))
    assert apps.hits(*own)
    with base.own_windows_operable():
        assert not apps.hits(*own) and not apps.hits("com.apple.passwords")
    assert protected_bundles.hidden_from_capture(*own) and not protected_bundles.is_refused(*own)
