"""Tests for the Windows whole-screen driver (``desktop/windows/screen.py``).

The fake-system tests run on every platform (including macOS and Linux) and
verify multi-monitor negative coordinates, 150% DPI physical-pixel scaling,
elevated-window refusal, lock-screen / UAC handling, capture exclusion and
blackout, input tagging, and scroll math.

The live Notepad test runs on Windows (including ``windows-core`` CI) and
fails rather than skipping if no interactive desktop is available.
"""
from __future__ import annotations

import logging
import os
import struct
import subprocess
import sys
import time
import zlib

import pytest

from openprogram.host.machines import Machine
from openprogram.programs.tools.computer_use.computer_use.actions import vocabulary
from openprogram.programs.tools.computer_use.computer_use.contract import Call
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import (
    BadArgument,
    ComputerUseError,
)
from openprogram.programs.tools.computer_use.computer_use.desktop.windows import screen as win_screen
from openprogram.programs.tools.computer_use.computer_use.desktop.windows.screen import (
    INPUT_TAG,
    MIN_BUILD,
    MOUSE_ABSOLUTE,
    MOUSE_MOVE,
    MOUSE_VIRTUALDESK,
    MOUSE_WHEEL,
    Image,
    System,
    TopWindow,
    WindowsScreen,
    normalized,
    support_for,
    wheel_notches,
)
from openprogram.programs.tools.computer_use.computer_use.providers.screen import local as local_screen
from openprogram.programs.tools.computer_use.computer_use.providers.screen import shots as screen_shots
from openprogram.programs.tools.computer_use.computer_use.providers.screen.local import LocalScreen
from openprogram.programs.tools.computer_use.computer_use.providers.screen.step_arguments import Policy
from openprogram.programs.tools.computer_use.computer_use.routing.dispatch import run_steps
from openprogram.runtime.permissions.refusal import Refused


def _decode_rgb_png(png: bytes) -> tuple[int, int, bytes]:
    """Minimal PNG decoder for 8-bit RGB images written by ``formats.png_encode``."""
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    pos = 8
    width = height = 0
    idat = bytearray()
    while pos < len(png):
        length = struct.unpack(">I", png[pos:pos + 4])[0]
        kind = png[pos + 4:pos + 8]
        data = png[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            width, height = struct.unpack(">II", data[:8])
        elif kind == b"IDAT":
            idat += data
    raw = zlib.decompress(bytes(idat))
    stride = 1 + width * 3
    out = bytearray()
    for row in range(height):
        start = row * stride
        assert raw[start] == 0
        out += raw[start + 1:start + stride]
    return width, height, bytes(out)


class FakeWindowsSystem:
    """In-memory substitute for :class:`System` so every Windows branch runs on any OS."""

    def __init__(self) -> None:
        self.win_build = 22631
        self.win_version = "10.0.22631"
        self.desktop_ok = True
        self.uac = False
        # Primary at (0, 0) 2560x1440; secondary to the left at (-1920, -120) 1920x1080.
        self.monitor_list: list[tuple[str, tuple[int, int, int, int], bool]] = [
            (r"\\.\DISPLAY2", (-1920, -120, 1920, 1080), False),
            (r"\\.\DISPLAY1", (0, 0, 2560, 1440), True),
        ]
        self.vscreen = (-1920, -120, 4480, 1560)
        self.cursor_pos = (100, 100)
        self.fg_hwnd = 101
        self.point_hwnds: dict[tuple[int, int], int] = {}
        self.default_hwnd = 101
        self.hwnd_pids: dict[int, int] = {101: 4001, 202: 5002, 303: os.getpid(), 404: 6004}
        self.pid_exes: dict[int, str] = {
            4001: r"C:\Windows\System32\notepad.exe",
            5002: r"C:\Program Files\1Password\1Password.exe",
            os.getpid(): r"C:\Program Files\OpenProgram\OpenProgram.exe",
            6004: r"C:\Windows\System32\Taskmgr.exe",
        }
        self.pid_integrity: dict[int, int | None] = {
            os.getpid(): 0x2000,
            4001: 0x2000,
            5002: 0x2000,
            6004: 0x3000,  # High integrity (Administrator)
        }
        self.top_windows: list[TopWindow] = [
            TopWindow(101, 4001, (100, 100, 800, 600)),
            TopWindow(202, 5002, (-1500, 0, 400, 300)),
            TopWindow(303, os.getpid(), (20, 20, 300, 80)),
        ]
        self.windows_error: Exception | None = None
        self.password_focus = False
        self.clipboard: str | None = "original-clipboard"
        self.excluded_hwnds: list[int] = []
        self.grab_calls: list[tuple[int, int, int, int, int, int]] = []
        self.sent_batches: list[list[tuple]] = []
        self.vk_map: dict[str, int] = {"-": 0xBD, "@": 0x132}
        self.fill_bgra = bytes([0x40, 0x80, 0xC0, 0xFF])  # RGB = (0xC0, 0x80, 0x40)

    def build(self) -> int:
        return self.win_build

    def version(self) -> str:
        return self.win_version

    def uia_support(self) -> dict:
        return {"available": True, "reason": ""}

    def desktop_available(self) -> bool:
        return self.desktop_ok

    def uac_prompt(self) -> bool:
        return self.uac

    def virtual_screen(self) -> tuple[int, int, int, int]:
        return self.vscreen

    def monitors(self):
        return list(self.monitor_list)

    def cursor(self) -> tuple[int, int]:
        return self.cursor_pos

    def root_at(self, point: tuple[float, float]) -> int:
        key = (int(round(point[0])), int(round(point[1])))
        return self.point_hwnds.get(key, self.default_hwnd)

    def foreground(self) -> int:
        return self.fg_hwnd

    def window_pid(self, hwnd: int) -> int:
        return self.hwnd_pids.get(hwnd, 0)

    def exe(self, pid: int) -> str:
        return self.pid_exes.get(pid, "")

    def start_menu_app(self, pid: int, exe: str) -> tuple[str, str]:
        return "", ""

    def integrity(self, pid: int) -> int | None:
        return self.pid_integrity.get(pid, 0x2000)

    def windows(self) -> list[TopWindow]:
        if self.windows_error is not None:
            raise self.windows_error
        return list(self.top_windows)

    def exclude_from_capture(self, hwnd: int) -> bool:
        self.excluded_hwnds.append(hwnd)
        return True

    def grab(self, left: int, top: int, width: int, height: int, out_width: int, out_height: int) -> Image:
        self.grab_calls.append((left, top, width, height, out_width, out_height))
        return Image(out_width, out_height, self.fill_bgra * (out_width * out_height))

    def focus_is_password(self) -> bool:
        return self.password_focus

    def vk_scan(self, char: str) -> int:
        return self.vk_map.get(char, -1)

    def send(self, events: list[tuple]) -> None:
        self.sent_batches.append(list(events))

    def clipboard_text(self) -> str | None:
        return self.clipboard

    def set_clipboard(self, text: str) -> None:
        self.clipboard = text


@pytest.fixture(autouse=True)
def _quick(monkeypatch, request):
    if "live" not in request.node.name:
        monkeypatch.setattr(local_screen, "SETTLE_SECONDS", 0)
        monkeypatch.setattr(local_screen, "MOST_SECONDS", 0)
        monkeypatch.setattr(time, "sleep", lambda _s: None)
    screen_shots._shots.clear()
    yield
    screen_shots._shots.clear()


def _make_screen(fake: FakeWindowsSystem, policy: Policy | None = None) -> tuple[WindowsScreen, LocalScreen]:
    driver = WindowsScreen(fake)
    pol = policy or Policy(mode="default", refused=frozenset({"1password"}), refuse_password_fields=True)
    provider = LocalScreen(Machine("local", "This computer"), "conv", driver=lambda: driver, policy=lambda: pol)
    return driver, provider


def _run(provider: LocalScreen, steps: list[tuple[str, dict]], shared: dict | None = None):
    checked, subject = vocabulary.check(provider.surface(), steps, dict(shared or {}))
    call = Call(conversation="conv", agent="agent-win", images=True)
    return run_steps(provider, subject, checked, call)


# -- support & version checks -------------------------------------------------


def test_support_requires_windows_10_2004_and_uia():
    assert support_for("darwin", 22631)["available"] is False
    assert support_for("linux", 22631)["available"] is False
    old = support_for("win32", MIN_BUILD - 1, {"available": True, "reason": ""})
    assert old["available"] is False and str(MIN_BUILD) in old["reason"]
    no_uia = support_for("win32", MIN_BUILD, {"available": False, "reason": "comtypes missing"})
    assert no_uia["available"] is False and "comtypes" in no_uia["reason"]
    ok = support_for("win32", MIN_BUILD, {"available": True, "reason": ""})
    assert ok == {"available": True, "reason": ""}


def test_driver_for_windows_respects_support(monkeypatch):
    monkeypatch.setattr(WindowsScreen, "support", staticmethod(lambda: {"available": False, "reason": "old"}))
    assert screen_shots._driver_for("Windows") is None
    monkeypatch.setattr(WindowsScreen, "support", staticmethod(lambda: {"available": True, "reason": ""}))
    assert screen_shots._driver_for("Windows") is win_screen.backend


# -- negative coordinates & multi-monitor ------------------------------------


def test_negative_coordinates_on_left_secondary_monitor():
    fake = FakeWindowsSystem()
    driver, provider = _make_screen(fake)

    displays = driver.displays()
    assert [d.id for d in displays] == [1, 2]
    assert displays[0].main is True and displays[0].origin == (0.0, 0.0)
    assert displays[1].main is False and displays[1].origin == (-1920.0, -120.0)

    # Capture display 2 (left of primary, negative coordinates).
    state = _run(provider, [("get_state", {})], {"display": 2})
    assert not state.is_error
    assert len(state.images) == 1
    assert fake.grab_calls[0][:4] == (-1920, -120, 1920, 1080)

    # Click the middle of display 2's screenshot -> negative physical point (-960, 420).
    shot = screen_shots._shots[("agent-win", 2)]
    px, py = shot.width / 2, shot.height / 2
    expected_x, expected_y = shot.point(px, py)
    assert expected_x < 0 and expected_y == pytest.approx(420.0, abs=1.0)

    res = _run(provider, [("click", {"x": px, "y": py})], {"display": 2})
    assert not res.is_error
    move_events = [e for batch in fake.sent_batches for e in batch if e[0] == "mouse" and (e[1] & MOUSE_MOVE)]
    assert move_events
    _, flags, dx, dy, _ = move_events[0]
    assert flags == (MOUSE_MOVE | MOUSE_ABSOLUTE | MOUSE_VIRTUALDESK)
    exp_dx, exp_dy = normalized((expected_x, expected_y), fake.vscreen)
    assert (dx, dy) == (exp_dx, exp_dy)
    assert 0 <= dx <= 65535 and 0 <= dy <= 65535


def test_normalized_virtual_desktop_edges():
    desk = (-1920, -200, 3840, 1280)
    assert normalized((-1920, -200), desk) == (0, 0)
    assert normalized((1919, 1079), desk) == (65535, 65535)
    cx, cy = normalized((0, 440), desk)
    assert 32000 < cx < 33600 and 32000 < cy < 33600


# -- 150% DPI scaling (physical pixels) --------------------------------------


def test_150_percent_dpi_uses_physical_pixels_without_double_scaling():
    fake = FakeWindowsSystem()
    # 1920x1080 logical @ 150% DPI -> 2880x1620 physical pixels from GetMonitorInfoW under PMv2.
    fake.monitor_list = [(r"\\.\DISPLAY1", (0, 0, 2880, 1620), True)]
    fake.vscreen = (0, 0, 2880, 1620)
    # Refused 1Password window occupies physical [1440..2880, 0..810] (top-right quadrant).
    fake.top_windows = [
        TopWindow(101, 4001, (0, 0, 1440, 1620)),
        TopWindow(202, 5002, (1440, 0, 1440, 810)),
    ]
    driver, provider = _make_screen(fake)

    state = _run(provider, [("get_state", {})])
    assert not state.is_error
    shot = screen_shots._shots[("agent-win", 1)]
    assert shot.display.size == (2880.0, 1620.0)
    assert shot.display.backing == 1.0
    assert shot.width == 1568 and shot.height == 882

    # Verify top-right quadrant (1Password) is blacked out and bottom-left (Notepad) is preserved.
    w, h, rgb = _decode_rgb_png(state.images[0])
    assert (w, h) == (1568, 882)
    top_right = (100 * w + (w - 100)) * 3
    bottom_left = ((h - 100) * w + 100) * 3
    assert tuple(rgb[top_right:top_right + 3]) == (0, 0, 0)
    assert tuple(rgb[bottom_left:bottom_left + 3]) == (0xC0, 0x80, 0x40)

    # Click at (392, 441) in the 1568x882 screenshot -> exact physical (720, 810).
    res = _run(provider, [("click", {"x": 392, "y": 441})])
    assert not res.is_error
    move = [e for batch in fake.sent_batches for e in batch if e[0] == "mouse" and (e[1] & MOUSE_MOVE)][0]
    assert (move[2], move[3]) == normalized((720.0, 810.0), fake.vscreen)

    # Scroll 100 screenshot pixels at scale ~0.5444 -> ~183.7 physical px -> ceil(183.7 / 40) = 5 notches.
    fake.sent_batches.clear()
    res = _run(provider, [("scroll", {"x": 392, "y": 441, "direction": "down", "pixels": 100})])
    assert not res.is_error
    wheel_events = [e for batch in fake.sent_batches for e in batch if e[0] == "mouse" and (e[1] & MOUSE_WHEEL)]
    assert len(wheel_events) == 5
    assert all(e[4] == -120 for e in wheel_events)


# -- administrator / elevated window refusal ---------------------------------


def test_elevated_administrator_window_is_refused_before_sending():
    fake = FakeWindowsSystem()
    driver, provider = _make_screen(fake)
    _run(provider, [("get_state", {})])

    # Clicking an elevated window (Task Manager at high integrity 0x3000 while we are 0x2000).
    fake.default_hwnd = 404
    res = _run(provider, [("click", {"x": 100, "y": 100})])
    assert res.is_error
    assert res.json_data == {"action_dispatched": False}
    assert "higher privileges" in res.text and "administrator" in res.text
    assert fake.sent_batches == []

    # Typing / pressing keys / pasting when elevated window is in the foreground.
    fake.fg_hwnd = 404
    for step in (
        ("type_text", {"text": "hello"}),
        ("press_key", {"key": "Return"}),
        ("paste", {"text": "secret"}),
    ):
        res = _run(provider, [step])
        assert res.is_error
        assert res.json_data == {"action_dispatched": False}
        assert "higher privileges" in res.text
        assert fake.sent_batches == []
    assert fake.clipboard == "original-clipboard"

    # Unreadable token (integrity returns None, e.g. Access Denied on PPL/admin process) is also refused.
    fake.pid_integrity[6004] = None
    res = _run(provider, [("press_key", {"key": "Escape"})])
    assert res.is_error and fake.sent_batches == []

    # When both OpenProgram and target are elevated (0x3000 == 0x3000), input is allowed.
    fake.pid_integrity[os.getpid()] = 0x3000
    fake.pid_integrity[6004] = 0x3000
    res = _run(provider, [("press_key", {"key": "Escape"})])
    assert not res.is_error and len(fake.sent_batches) >= 2


# -- locked screen & UAC secure desktop --------------------------------------


def test_locked_screen_refuses_capture_and_input():
    fake = FakeWindowsSystem()
    fake.desktop_ok = False
    fake.uac = False
    driver, provider = _make_screen(fake)

    assert driver.locked() is True
    assert driver.busy() == ""

    res = _run(provider, [("get_state", {})])
    assert res.is_error
    assert res.json_data == {"action_dispatched": False}
    assert "locked" in res.text.lower()
    assert fake.grab_calls == []
    assert fake.sent_batches == []


def test_uac_prompt_reports_system_busy_without_operating():
    fake = FakeWindowsSystem()
    fake.desktop_ok = False
    fake.uac = True
    driver, provider = _make_screen(fake)

    assert driver.locked() is False
    assert "User Account Control" in driver.busy()

    res = _run(provider, [("get_state", {})])
    assert res.is_error
    assert res.json_data == {"action_dispatched": False}
    assert "User Account Control" in res.text or "secure desktop" in res.text
    assert fake.grab_calls == []
    assert fake.sent_batches == []


# -- capture exclusion, password focus, input tagging & clipboard ------------


def test_capture_excludes_own_windows_and_fails_closed_when_enumeration_errors():
    fake = FakeWindowsSystem()
    fake.top_windows.append(TopWindow(999, os.getpid(), (0, 0, 2560, 1440), click_through=True))
    driver, provider = _make_screen(fake)

    res = _run(provider, [("get_state", {})])
    assert not res.is_error
    # Both own-PID windows received SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE).
    assert set(fake.excluded_hwnds) == {303, 999}
    # The full-screen click-through overlay must NOT black out the entire screenshot.
    w, h, rgb = _decode_rgb_png(res.images[0])
    mid = ((h // 2) * w + (w // 2)) * 3
    assert tuple(rgb[mid:mid + 3]) == (0xC0, 0x80, 0x40)

    # If enumerating windows fails, capture must fail closed instead of leaking hidden windows.
    fake.windows_error = ComputerUseError("EnumWindows failed")
    res = _run(provider, [("get_state", {})])
    assert res.is_error
    assert "could not be listed" in res.text


def test_capture_redacts_click_through_window_of_hidden_app_and_unexcluded_own_window():
    fake = FakeWindowsSystem()
    # A hidden/refused app (1Password, pid 5002) with WS_EX_TRANSPARENT (click_through=True)
    # MUST still be blacked out in screenshots.
    fake.top_windows.append(TopWindow(555, 5002, (1200, 200, 400, 300), click_through=True))
    # A cloaked (off-screen DWM) window of a hidden app is not drawn and remains skipped.
    fake.top_windows.append(TopWindow(556, 5002, (1800, 200, 300, 300), cloaked=True))
    driver, provider = _make_screen(fake)

    res = _run(provider, [("get_state", {})])
    assert not res.is_error
    w, h, rgb = _decode_rgb_png(res.images[0])
    scale_x, scale_y = w / 2560.0, h / 1440.0

    # Center of hidden click-through window (1400, 350) MUST be blacked out.
    cx, cy = int(1400 * scale_x), int(350 * scale_y)
    idx = (cy * w + cx) * 3
    assert tuple(rgb[idx:idx + 3]) == (0, 0, 0)

    # Center of cloaked window (1950, 350) is NOT blacked out.
    kx, ky = int(1950 * scale_x), int(350 * scale_y)
    kidx = (ky * w + kx) * 3
    assert tuple(rgb[kidx:kidx + 3]) == (0xC0, 0x80, 0x40)

    # If SetWindowDisplayAffinity fails for an own click-through overlay, fail closed and black it out too.
    fake.top_windows.append(TopWindow(998, os.getpid(), (100, 800, 400, 200), click_through=True))
    fake.exclude_from_capture = lambda _hwnd: False
    res2 = _run(provider, [("get_state", {})])
    assert not res2.is_error
    w2, h2, rgb2 = _decode_rgb_png(res2.images[0])
    ox, oy = int(300 * (w2 / 2560.0)), int(900 * (h2 / 1440.0))
    oidx = (oy * w2 + ox) * 3
    assert tuple(rgb2[oidx:oidx + 3]) == (0, 0, 0)


def test_system_focus_is_password_caches_automation_and_resets_on_com_error(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import automation as win_auto

    created: list[object] = []
    behavior = {"fail_times": 0, "is_password": True}

    class FakeElement:
        def __init__(self, is_password: bool) -> None:
            self.CurrentIsPassword = is_password

    class FakeAutomation:
        def __init__(self) -> None:
            created.append(self)

        @staticmethod
        def _safe(call, default=None):
            try:
                return call()
            except Exception:
                return default

        def _focused(self, _state):
            if behavior["fail_times"] > 0:
                behavior["fail_times"] -= 1
                raise OSError("COMError: UIA focus handle invalidated")
            return FakeElement(behavior["is_password"])

    monkeypatch.setattr(win_auto, "Automation", FakeAutomation)
    sys_obj = System()

    # Repeated calls reuse one cached Automation instance.
    assert sys_obj.focus_is_password() is True
    behavior["is_password"] = False
    assert sys_obj.focus_is_password() is False
    assert sys_obj.focus_is_password() is False
    assert len(created) == 1

    # On transient COM error, System resets the cached instance, recreates it once, and recovers.
    behavior["fail_times"] = 1
    behavior["is_password"] = True
    assert sys_obj.focus_is_password() is True
    assert len(created) == 2

    # Subsequent calls reuse the new cached instance.
    assert sys_obj.focus_is_password() is True
    assert len(created) == 2

    # Persistent COM error fails safe to False and clears the broken cache.
    behavior["fail_times"] = 5
    assert sys_obj.focus_is_password() is False
    assert len(created) == 3
    assert sys_obj._automation is None


def test_password_field_and_clipboard_restore_and_type_unicode():
    fake = FakeWindowsSystem()
    driver, provider = _make_screen(fake)
    assert "Windows" in provider.note() and "Windows key" in provider.note()

    fake.password_focus = True
    with pytest.raises(Refused):
        _run(provider, [("type_text", {"text": "hunter2"})])
    assert fake.sent_batches == []

    fake.password_focus = False
    res = _run(provider, [("type_text", {"text": "hi\t中文\r\n!"})])
    assert not res.is_error
    flat = [ev for batch in fake.sent_batches for ev in batch]
    assert ("key", 0x09, False) in flat  # Tab
    assert ("key", 0x0D, False) in flat  # Return
    assert ("unicode", ord("中"), False) in flat
    assert ("unicode", ord("文"), True) in flat

    # Paste uses ctrl+v and restores the previous clipboard.
    fake.sent_batches.clear()
    res = _run(provider, [("paste", {"text": "pasted-value"})])
    assert not res.is_error
    assert fake.clipboard == "original-clipboard"
    key_events = [ev for batch in fake.sent_batches for ev in batch if ev[0] == "key"]
    assert (0x11, False) in [(e[1], e[2]) for e in key_events]  # Ctrl down
    assert (ord("V"), False) in [(e[1], e[2]) for e in key_events]


def test_system_send_tags_every_event_with_input_tag():
    captured: list[tuple[int, int]] = []

    class FakeUser32:
        def SendInput(self, count, array, size):
            for idx in range(count):
                item = array[idx]
                tag = item.mi.dwExtraInfo if item.type == 0 else item.ki.dwExtraInfo
                captured.append((item.type, tag))
            return count

    sys_obj = System()
    sys_obj._dlls = {"user32": FakeUser32()}
    sys_obj.send([
        ("mouse", MOUSE_MOVE | MOUSE_ABSOLUTE | MOUSE_VIRTUALDESK, 100, 200, 0),
        ("key", 0x0D, False),
        ("unicode", ord("A"), False),
    ])
    assert captured == [(0, INPUT_TAG), (1, INPUT_TAG), (1, INPUT_TAG)]

    # Partial acceptance raises ComputerUseError.
    class BlockedUser32:
        def SendInput(self, count, array, size):
            return 0

    sys_obj._dlls = {"user32": BlockedUser32()}
    with pytest.raises(ComputerUseError, match="accepted 0 of 1"):
        sys_obj.send([("key", 0x0D, False)])


def test_wheel_notches_horizontal_and_scale():
    assert wheel_notches("up", 1.0, 0.0) == (5, 120, False)
    assert wheel_notches("down", 0.0, 80.0, scale=0.5) == (4, -120, False)
    assert wheel_notches("left", 0.0, 40.0, scale=1.0) == (1, -120, True)
    assert wheel_notches("right", 0.0, 40.0, scale=1.0) == (1, 120, True)


def test_drag_releases_button_and_rejects_bad_modifiers():
    fake = FakeWindowsSystem()
    driver = WindowsScreen(fake)

    with pytest.raises(BadArgument):
        driver.click((10.0, 10.0), "left", 1, modifiers="bogus")

    # Simulate an exception mid-drag to verify left mouse button is still released.
    orig_send = fake.send
    calls = 0

    def fail_mid_drag(events):
        nonlocal calls
        calls += 1
        if calls == 4:
            raise RuntimeError("interrupted")
        orig_send(events)

    fake.send = fail_mid_drag
    with pytest.raises(RuntimeError, match="interrupted"):
        driver.drag((10.0, 10.0), (200.0, 200.0), 0.1)
    assert fake.sent_batches[-1] == [("mouse", 0x0004, 0, 0, 0)]


# -- real Windows desktop integration test (runs in windows-core CI) ----------


@pytest.mark.skipif(sys.platform != "win32", reason="Real Windows desktop round-trip runs on Windows only")
def test_windows_live_notepad_screen_roundtrip(tmp_path):
    """Open Notepad on a real Windows desktop and exercise screenshot, click, type, scroll, and text check.

    Must FAIL (never skip) on Windows when no interactive desktop is available.
    """
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import clipboard as win_clip
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import win32

    support = WindowsScreen.support()
    assert support["available"], f"Windows whole-screen driver unavailable on CI host: {support['reason']}"

    driver = WindowsScreen()
    assert not driver.locked(), "Windows desktop is locked; an interactive desktop is required (must not skip)"
    assert not driver.busy(), f"Windows desktop is held by system: {driver.busy()}"
    displays = driver.displays()
    assert displays, "Windows host reported no active display"

    note_file = tmp_path / "openprogram_d10_screen_test.txt"
    note_file.write_text("", encoding="utf-8")
    proc = subprocess.Popen(["notepad.exe", str(note_file)])
    target_hwnd = 0
    try:
        user32 = win32._user32()
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            for hwnd in win32._top_windows():
                title = win32._text(hwnd).lower()
                if "openprogram_d10_screen_test" in title or "notepad" in title:
                    target_hwnd = hwnd
                    break
            if target_hwnd:
                break
            time.sleep(0.25)
        assert target_hwnd, "Notepad window did not appear on the interactive Windows desktop"

        user32.ShowWindow(target_hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(target_hwnd)
        time.sleep(0.4)

        left, top, width, height = win32._rect(target_hwnd)
        assert width > 50 and height > 50, f"Unexpected Notepad geometry: {(left, top, width, height)}"
        center = (left + width / 2.0, top + height / 2.0)
        display = next((d for d in displays if d.contains(center)), displays[0])

        policy = Policy(mode="default", refused=frozenset(), refuse_password_fields=False)
        provider = LocalScreen(Machine("local", "This computer"), "ci-win-screen",
                               driver=lambda: driver, policy=lambda: policy)

        # 1. Screenshot via LocalScreen.get_state
        state = _run(provider, [("get_state", {})], {"display": display.id})
        assert not state.is_error, f"get_state failed: {state.text}"
        assert len(state.images) == 1 and state.images[0].startswith(b"\x89PNG\r\n\x1a\n")

        shot = screen_shots._shots[("agent-win", display.id)]
        click_x = max(1.0, min(shot.width - 2.0, (center[0] - display.origin[0]) * shot.scale))
        click_y = max(1.0, min(shot.height - 2.0, (center[1] - display.origin[1]) * shot.scale))

        # 2. Click inside Notepad, type multiline text, and scroll.
        marker = "openprogram-d10-screen-ok"
        lines = "\n".join(f"{marker}-line-{idx}" for idx in range(1, 25))
        res = _run(
            provider,
            [
                ("click", {"x": click_x, "y": click_y}),
                ("type_text", {"text": lines}),
                ("scroll", {"x": click_x, "y": click_y, "direction": "up", "pages": 1}),
                ("scroll", {"x": click_x, "y": click_y, "direction": "down", "pages": 1}),
            ],
            {"display": display.id},
        )
        assert not res.is_error, f"Whole-screen steps failed: {res.text}"

        # 3. Verify typed text via Select All + Copy, then clear so closing needs no save prompt.
        win_clip._set_clipboard("", None)
        verify = _run(
            provider,
            [
                ("press_key", {"key": "ctrl+a"}),
                ("press_key", {"key": "ctrl+c"}),
            ],
            {"display": display.id},
        )
        assert not verify.is_error, f"Copy verification steps failed: {verify.text}"
        copied = win_clip._clipboard_text() or ""
        assert f"{marker}-line-1" in copied and f"{marker}-line-24" in copied, (
            f"Expected typed text in Notepad, got clipboard: {copied!r}"
        )

        # Clean buffer so Notepad closes cleanly without a save prompt.
        _run(provider, [("press_key", {"key": "ctrl+a"}), ("press_key", {"key": "BackSpace"})],
             {"display": display.id})
    finally:
        if target_hwnd:
            try:
                pid = win32._window_pid(target_hwnd)
                win32._user32().PostMessageW(target_hwnd, 0x0010, 0, 0)  # WM_CLOSE
                if pid:
                    subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False, timeout=5)
            except Exception:
                logging.getLogger(__name__).debug("Notepad cleanup failed", exc_info=True)
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
