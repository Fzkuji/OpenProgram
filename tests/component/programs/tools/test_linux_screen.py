"""Tests for the Linux X11 whole-screen driver (``desktop/linux/screen.py``).

The fake-system tests run on every platform (including macOS and Windows) and
verify Wayland / XWayland / DISPLAY session checks, missing ``xdotool`` hints,
AT-SPI password-field refusal, ``login1`` / ``ScreenSaver`` lock detection,
layout-independent CJK text insertion, capture blackout and fail-closed
window listing, scroll scaling, and stacking-order hit-testing.

The live Xvfb GTK text-window test runs in the ``linux-screen`` CI job (and on
Linux X11 sessions) and fails rather than skipping when ``OPENPROGRAM_TEST_LINUX_SCREEN=1``
is set without a working X11 desktop.
"""
from __future__ import annotations

import os
import struct
import subprocess
import sys
import textwrap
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
from openprogram.programs.tools.computer_use.computer_use.desktop.linux import screen as linux_screen
from openprogram.programs.tools.computer_use.computer_use.desktop.linux.screen import (
    Image,
    LinuxScreen,
    XTopWindow,
    parse_chord,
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


class FakeLinuxSystem:
    """In-memory substitute for :class:`System` so every Linux X11 branch runs on any OS."""

    def __init__(self) -> None:
        self.kernel_version = "6.8.0"
        self.monitor_list: list[tuple[int, tuple[int, int, int, int], bool]] = [
            (2, (1920, 0, 1280, 1024), False),
            (1, (0, 0, 1920, 1080), True),
        ]
        # Bottom-to-top stacking order: window 100 (gedit) below 200 (keepassxc) below 300 (openprogram).
        self.top_windows: list[XTopWindow] = [
            XTopWindow(100, 3001, (0, 0, 1920, 1080), ("gedit", "Gedit")),
            XTopWindow(200, 3002, (960, 0, 960, 540), ("keepassxc", "KeePassXC")),
            XTopWindow(300, os.getpid(), (20, 20, 300, 80), ("openprogram", "OpenProgram")),
        ]
        self.windows_error: Exception | None = None
        self.active: tuple[int, int, tuple[str, ...]] | None = (100, 3001, ("gedit", "Gedit"))
        self.proc_names: dict[int, str] = {
            3001: "gedit",
            3002: "keepassxc",
            os.getpid(): "openprogram",
        }
        self.cursor_pos = (400, 400)
        self.password_focus = False
        self.login1_state: bool | None = False
        self.screensaver_state: bool | None = None
        self.screensaver_queries = 0
        self.insert_ok = False
        self.inserted_texts: list[str] = []
        self.clipboard_available = True
        self.clipboard: str | None = "saved-clipboard"
        self.xdotool_calls: list[tuple] = []
        self.grab_calls: list[tuple[int, int, int, int, int, int]] = []
        self.fill_rgb = bytes([0x20, 0x90, 0xD0])

    def version(self) -> str:
        return self.kernel_version

    def monitors(self):
        return list(self.monitor_list)

    def windows(self) -> list[XTopWindow]:
        if self.windows_error is not None:
            raise self.windows_error
        return list(self.top_windows)

    def active_window(self):
        return self.active

    def proc_name(self, pid: int) -> str:
        return self.proc_names.get(pid, "")

    def pointer(self) -> tuple[int, int]:
        return self.cursor_pos

    def grab(self, left: int, top: int, width: int, height: int, out_width: int, out_height: int) -> Image:
        self.grab_calls.append((left, top, width, height, out_width, out_height))
        return Image(out_width, out_height, self.fill_rgb * (out_width * out_height))

    def focus_is_password(self) -> bool:
        return self.password_focus

    def insert_text(self, text: str) -> bool:
        if not self.insert_ok:
            return False
        self.inserted_texts.append(text)
        return True

    def login1_locked(self) -> bool | None:
        return self.login1_state

    def screensaver_active(self) -> bool | None:
        self.screensaver_queries += 1
        return self.screensaver_state

    def xdotool(self, *args, check: bool = True, timeout: float = 5.0) -> str:
        self.xdotool_calls.append(tuple(args))
        return ""

    def has_clipboard(self) -> bool:
        return self.clipboard_available

    def clipboard_text(self) -> str | None:
        return self.clipboard

    def set_clipboard(self, text: str) -> bool:
        self.clipboard = text
        return True


@pytest.fixture(autouse=True)
def _quick(monkeypatch, request):
    if "live" not in request.node.name:
        monkeypatch.setattr(local_screen, "SETTLE_SECONDS", 0)
        monkeypatch.setattr(local_screen, "MOST_SECONDS", 0)
        monkeypatch.setattr(time, "sleep", lambda _s: None)
    screen_shots._shots.clear()
    yield
    screen_shots._shots.clear()


def _make_screen(fake: FakeLinuxSystem, policy: Policy | None = None) -> tuple[LinuxScreen, LocalScreen]:
    driver = LinuxScreen(fake)
    pol = policy or Policy(mode="default", refused=frozenset({"keepassxc"}), refuse_password_fields=True)
    provider = LocalScreen(Machine("local", "This computer"), "conv", driver=lambda: driver, policy=lambda: pol)
    return driver, provider


def _run(provider: LocalScreen, steps: list[tuple[str, dict]], shared: dict | None = None):
    checked, subject = vocabulary.check(provider.surface(), steps, dict(shared or {}))
    call = Call(conversation="conv", agent="agent-linux", images=True)
    return run_steps(provider, subject, checked, call)


# -- Wayland / XWayland / X11 session detection ------------------------------


def test_support_matrix_wayland_xwayland_and_display_only():
    # 1. WAYLAND_DISPLAY only -> unavailable, tells user to select X11 at login.
    wayland_only = support_for("Linux", {"WAYLAND_DISPLAY": "wayland-0"}, has_xdotool=True, has_gdk=True)
    assert wayland_only["available"] is False
    assert "X11" in wayland_only["reason"] and "login" in wayland_only["reason"].lower()

    # 2. Both WAYLAND_DISPLAY and DISPLAY (XWayland) -> unavailable.
    xwayland = support_for(
        "Linux",
        {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"},
        has_xdotool=True,
        has_gdk=True,
    )
    assert xwayland["available"] is False
    assert "XWayland" in xwayland["reason"] and "X11" in xwayland["reason"]

    # 3. DISPLAY only -> available.
    x11_only = support_for("Linux", {"DISPLAY": ":0"}, has_xdotool=True, has_gdk=True)
    assert x11_only == {"available": True, "reason": ""}

    # 4. Neither DISPLAY nor WAYLAND_DISPLAY -> unavailable.
    headless = support_for("Linux", {}, has_xdotool=True, has_gdk=True)
    assert headless["available"] is False and "DISPLAY" in headless["reason"]

    # 5. XDG_SESSION_TYPE=wayland with DISPLAY -> unavailable.
    xdg_wayland = support_for("Linux", {"DISPLAY": ":0", "XDG_SESSION_TYPE": "wayland"}, has_xdotool=True, has_gdk=True)
    assert xdg_wayland["available"] is False and "X11" in xdg_wayland["reason"]

    # 6. Missing xdotool gives install hint, does not auto-install.
    no_xdotool = support_for("Linux", {"DISPLAY": ":0"}, has_xdotool=False, has_gdk=True)
    assert no_xdotool["available"] is False
    assert "xdotool" in no_xdotool["reason"] and "install" in no_xdotool["reason"].lower()

    # 7. Missing GDK bindings -> unavailable.
    no_gdk = support_for("Linux", {"DISPLAY": ":0"}, has_xdotool=True, has_gdk=False)
    assert no_gdk["available"] is False and "GDK" in no_gdk["reason"]

    # 8. Non-Linux -> unavailable.
    assert support_for("Darwin", {"DISPLAY": ":0"}, has_xdotool=True, has_gdk=True)["available"] is False


def test_driver_for_linux_respects_support(monkeypatch):
    monkeypatch.setattr(LinuxScreen, "support", staticmethod(lambda: {"available": False, "reason": "wayland"}))
    assert screen_shots._driver_for("Linux") is None
    monkeypatch.setattr(LinuxScreen, "support", staticmethod(lambda: {"available": True, "reason": ""}))
    assert screen_shots._driver_for("Linux") is linux_screen.backend


# -- screen lock: login1 -> ScreenSaver -> unlocked fallback -----------------


def test_lock_detection_login1_then_screensaver_then_unlocked():
    fake = FakeLinuxSystem()
    driver, provider = _make_screen(fake)

    # login1=True -> locked without consulting ScreenSaver.
    fake.login1_state = True
    fake.screensaver_state = False
    assert driver.locked() is True
    assert fake.screensaver_queries == 0
    res = _run(provider, [("get_state", {})])
    assert res.is_error and "locked" in res.text.lower()
    assert res.json_data == {"action_dispatched": False}
    assert fake.grab_calls == []

    # login1=False -> unlocked without consulting ScreenSaver.
    fake.login1_state = False
    fake.screensaver_state = True
    assert driver.locked() is False
    assert fake.screensaver_queries == 0

    # login1 unreachable (None) -> falls back to ScreenSaver.
    fake.login1_state = None
    fake.screensaver_state = True
    assert driver.locked() is True
    assert fake.screensaver_queries == 1

    fake.screensaver_state = False
    assert driver.locked() is False

    # Both unreachable -> treated as unlocked.
    fake.screensaver_state = None
    assert driver.locked() is False


# -- capture blackout, fail-closed, stacking hit-test, password fields -------


def test_capture_blacks_out_refused_and_own_windows_and_fails_closed():
    fake = FakeLinuxSystem()
    driver, provider = _make_screen(fake)

    displays = driver.displays()
    assert [d.id for d in displays] == [1, 2]
    assert displays[0].main is True

    state = _run(provider, [("get_state", {})])
    assert not state.is_error
    w, h, rgb = _decode_rgb_png(state.images[0])
    assert (w, h) == (1568, 882)

    # Top-right quadrant (keepassxc, refused) is blacked out; bottom-left (gedit) is preserved.
    top_right = (100 * w + (w - 100)) * 3
    bottom_left = ((h - 100) * w + 100) * 3
    assert tuple(rgb[top_right:top_right + 3]) == (0, 0, 0)
    assert tuple(rgb[bottom_left:bottom_left + 3]) == (0x20, 0x90, 0xD0)

    # Click on refused keepassxc window (top-right) is rejected before xdotool runs.
    with pytest.raises(Refused):
        _run(provider, [("click", {"x": w - 100, "y": 100})])
    assert fake.xdotool_calls == []

    # Click on OpenProgram window (top-left 20..320, 20..100) is rejected outside Bypass mode.
    with pytest.raises(Refused):
        _run(provider, [("click", {"x": 50, "y": 30})])
    assert fake.xdotool_calls == []

    # Enumeration failure must fail closed rather than leaking hidden windows.
    fake.windows_error = ComputerUseError("xprop failed")
    failed = _run(provider, [("get_state", {})])
    assert failed.is_error and "could not be listed" in failed.text


def test_password_field_via_atspi_refuses_keyboard_input():
    fake = FakeLinuxSystem()
    driver, provider = _make_screen(fake)
    assert "Linux" in provider.note() and "Super (Windows) key" in provider.note()

    fake.password_focus = True
    with pytest.raises(Refused):
        _run(provider, [("type_text", {"text": "secret"})])
    assert fake.xdotool_calls == []
    assert fake.inserted_texts == []


# -- layout-independent CJK typing, ASCII typing, scroll, drag, chords -------


def test_cjk_typing_does_not_depend_on_keyboard_layout():
    fake = FakeLinuxSystem()
    driver, provider = _make_screen(fake)

    # Path 1: AT-SPI EditableText.insert_text inserts Chinese directly without xdotool type.
    fake.insert_ok = True
    res = _run(provider, [("type_text", {"text": "你好世界"})])
    assert not res.is_error
    assert fake.inserted_texts == ["你好世界"]
    assert fake.xdotool_calls == []

    # Path 2: Without AT-SPI, Chinese text uses clipboard paste + Ctrl+V and restores clipboard.
    fake.insert_ok = False
    fake.xdotool_calls.clear()
    res = _run(provider, [("type_text", {"text": "中文测试"})])
    assert not res.is_error
    assert ("key", "--clearmodifiers", "ctrl+v") in fake.xdotool_calls
    assert not any(call[0] == "type" for call in fake.xdotool_calls)
    assert fake.clipboard == "saved-clipboard"

    # Path 3: Pure ASCII without AT-SPI uses xdotool type with Tab and Return keys.
    fake.xdotool_calls.clear()
    res = _run(provider, [("type_text", {"text": "hello\tworld\nline2"})])
    assert not res.is_error
    assert ("type", "--clearmodifiers", "--delay", 8, "--", "hello") in fake.xdotool_calls
    assert ("key", "Tab") in fake.xdotool_calls
    assert ("type", "--clearmodifiers", "--delay", 8, "--", "world") in fake.xdotool_calls
    assert ("key", "Return") in fake.xdotool_calls
    assert ("type", "--clearmodifiers", "--delay", 8, "--", "line2") in fake.xdotool_calls


def test_scroll_scaling_chords_and_drag_release():
    assert wheel_notches("up", 1.0, 0.0) == (5, 4)
    assert wheel_notches("down", 0.0, 80.0, scale=0.5) == (4, 5)
    assert wheel_notches("left", 0.0, 40.0, scale=1.0) == (1, 6)
    assert wheel_notches("right", 0.0, 40.0, scale=1.0) == (1, 7)

    assert parse_chord("cmd+a") == "super+a"
    assert parse_chord("ctrl+shift+Enter") == "ctrl+shift+Return"
    with pytest.raises(BadArgument):
        parse_chord("bogus+a")

    fake = FakeLinuxSystem()
    driver = LinuxScreen(fake)

    orig_xdo = fake.xdotool
    count = 0

    def fail_mid_drag(*args, **kwargs):
        nonlocal count
        count += 1
        if count == 4:
            raise RuntimeError("interrupted")
        return orig_xdo(*args, **kwargs)

    fake.xdotool = fail_mid_drag
    with pytest.raises(RuntimeError, match="interrupted"):
        driver.drag((10.0, 10.0), (200.0, 200.0), 0.1)
    assert fake.xdotool_calls[-1] == ("mouseup", 1)


def test_system_windows_uses_xlib_fast_path_without_subprocesses_and_falls_back(monkeypatch):
    import ctypes
    from openprogram.programs.tools.computer_use.computer_use.desktop.linux import x11

    class FakeXlib:
        def __init__(self) -> None:
            self.closed = 0
            self.atoms = {
                b"_NET_CLIENT_LIST_STACKING": 1,
                b"_NET_FRAME_EXTENTS": 2,
                b"_NET_WM_PID": 3,
                b"WM_CLASS": 4,
                b"_NET_ACTIVE_WINDOW": 5,
            }
            self.props: dict[tuple[int, int], tuple[int, int, bytes]] = {
                # Root window = 10: stacking order bottom-to-top [101, 102 (unmapped), 202]
                (10, 1): (33, 32, bytes((ctypes.c_ulong * 3)(101, 102, 202))),
                (10, 5): (33, 32, bytes((ctypes.c_ulong * 1)(202))),
                # Window 101: frame extents [4, 4, 24, 4], pid 4001, WM_CLASS "gedit\0Gedit\0"
                (101, 2): (6, 32, bytes((ctypes.c_ulong * 4)(4, 4, 24, 4))),
                (101, 3): (6, 32, bytes((ctypes.c_ulong * 1)(4001))),
                (101, 4): (31, 8, b"gedit\x00Gedit\x00"),
                # Window 202: no frame extents, pid 5002, WM_CLASS "1password\01Password\0"
                (202, 3): (6, 32, bytes((ctypes.c_ulong * 1)(5002))),
                (202, 4): (31, 8, b"1password\x001Password\x00"),
            }
            self.attrs = {
                101: (104, 124, 800, 600, 2),   # viewable
                102: (0, 0, 200, 200, 0),       # unmapped -> must be skipped
                202: (300, 200, 400, 300, 2),   # viewable
            }
            self._buffers: dict[int, ctypes.Array] = {}

        def XOpenDisplay(self, _name):
            return 0x1234

        def XCloseDisplay(self, _display):
            self.closed += 1
            return 0

        def XDefaultRootWindow(self, _display):
            return 10

        def XInternAtom(self, _display, name, _only_if_exists):
            return self.atoms.get(name, 0)

        def XGetWindowProperty(
            self, _display, window, atom, _offset, _length, _delete, _req_type,
            actual_p, fmt_p, items_p, after_p, data_p,
        ):
            entry = self.props.get((int(window), int(atom)))
            if entry is None:
                actual_p._obj.value = 0
                fmt_p._obj.value = 0
                items_p._obj.value = 0
                after_p._obj.value = 0
                data_p._obj.value = None
                return 0
            actual, fmt, raw = entry
            buf = ctypes.create_string_buffer(raw, len(raw))
            addr = ctypes.addressof(buf)
            self._buffers[addr] = buf
            actual_p._obj.value = actual
            fmt_p._obj.value = fmt
            item_size = ctypes.sizeof(ctypes.c_ulong) if fmt == 32 else 1
            items_p._obj.value = len(raw) // item_size
            after_p._obj.value = 0
            data_p._obj.value = addr
            return 0

        def XFree(self, ptr):
            addr = ptr.value if isinstance(ptr, ctypes.c_void_p) else int(ptr)
            self._buffers.pop(addr, None)
            return 0

        def XGetWindowAttributes(self, _display, window, attrs_p):
            entry = self.attrs.get(int(window))
            if entry is None:
                return 0
            x, y, w, h, map_state = entry
            attrs_p._obj.x = x
            attrs_p._obj.y = y
            attrs_p._obj.width = w
            attrs_p._obj.height = h
            attrs_p._obj.map_state = map_state
            return 1

        def XTranslateCoordinates(self, _display, window, _root, _sx, _sy, dx_p, dy_p, child_p):
            entry = self.attrs.get(int(window))
            if entry is None:
                return 0
            dx_p._obj.value = entry[0]
            dy_p._obj.value = entry[1]
            child_p._obj.value = 0
            return 1

    fake_lib = FakeXlib()
    monkeypatch.setattr(linux_screen, "_xlib", lambda: fake_lib)

    def _forbid_subprocess(*_args, **_kwargs):
        raise AssertionError("xdotool/xprop subprocess must not be called when Xlib fast path succeeds")

    monkeypatch.setattr(x11, "_stacking", _forbid_subprocess)
    monkeypatch.setattr(x11, "_x", _forbid_subprocess)
    monkeypatch.setattr(x11, "_window_classes", _forbid_subprocess)

    sys_obj = linux_screen.System()
    wins = sys_obj.windows()
    assert wins == [
        XTopWindow(101, 4001, (100, 100, 808, 628), ("gedit", "gedit")),
        XTopWindow(202, 5002, (300, 200, 400, 300), ("1password", "1password")),
    ]
    assert sys_obj.active_window() == (202, 5002, ("1password", "1password"))
    assert fake_lib.closed == 2
    assert fake_lib._buffers == {}

    # Fallback path when Xlib is unavailable preserves exact x11 subprocess behavior.
    monkeypatch.setattr(linux_screen, "_xlib", lambda: None)
    monkeypatch.setattr(x11, "_stacking", lambda: ["301"])
    monkeypatch.setattr(
        x11,
        "_x",
        lambda *args, **_kw: (
            "X=10\nY=20\nWIDTH=300\nHEIGHT=200\n"
            if args[0] == "getwindowgeometry"
            else ("7001" if args[0] == "getwindowpid" else "")
        ),
    )
    monkeypatch.setattr(x11, "_window_classes", lambda _xid: ["xterm", "xterm"])
    assert sys_obj.windows() == [XTopWindow(301, 7001, (10, 20, 300, 200), ("xterm", "xterm"))]


def test_focused_accessible_prioritizes_active_app_and_bounds_fallback_walk(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.linux import x11

    class FakeStateType:
        FOCUSED = 1
        ACTIVE = 2

    class FakeStateSet:
        def __init__(self, states: set[int]) -> None:
            self._states = states

        def contains(self, state: int) -> bool:
            return state in self._states

    class FakeNode:
        def __init__(
            self,
            *,
            pid: int = 0,
            role: str = "panel",
            states: set[int] | None = None,
            children: list[FakeNode] | None = None,
            counter: list[int] | None = None,
        ) -> None:
            self._pid = pid
            self._role = role
            self._states = states or set()
            self._children = children or []
            self._counter = counter

        def get_process_id(self) -> int:
            return self._pid

        def get_role_name(self) -> str:
            return self._role

        def get_state_set(self):
            if self._counter is not None:
                self._counter[0] += 1
            return FakeStateSet(self._states)

        def get_child_count(self) -> int:
            return len(self._children)

        def get_child_at_index(self, idx: int):
            return self._children[idx]

    class FakeAtspi:
        StateType = FakeStateType
        desktop = None

        @classmethod
        def get_desktop(cls, _idx: int):
            return cls.desktop

    monkeypatch.setattr(x11, "_atspi", lambda: FakeAtspi)
    sys_obj = linux_screen.System()

    # Case 1: Active app holds focused password field -> background apps must NOT be scanned at all.
    bg_visits = [0]
    active_visits = [0]
    pw_node = FakeNode(role="password text", states={FakeStateType.FOCUSED}, counter=active_visits)
    active_app = FakeNode(
        pid=200,
        children=[FakeNode(states={FakeStateType.ACTIVE}, children=[pw_node], counter=active_visits)],
        counter=active_visits,
    )
    bg_apps = [
        FakeNode(
            pid=300 + i,
            children=[FakeNode(children=[FakeNode(counter=bg_visits) for _ in range(50)], counter=bg_visits)],
            counter=bg_visits,
        )
        for i in range(5)
    ]
    FakeAtspi.desktop = FakeNode(children=[*bg_apps, active_app])
    monkeypatch.setattr(sys_obj, "active_window", lambda: (101, 200, ("browser",)))

    assert sys_obj.focus_is_password() is True
    assert bg_visits[0] == 0

    # Case 2: Active app has NO focused node and 5 background apps have 2000+ nodes total ->
    # fallback walk is strictly bounded to _FOCUS_FALLBACK_BUDGET (never 1500 per background app).
    bg_visits2 = [0]
    active_app_empty = FakeNode(
        pid=200,
        children=[FakeNode(children=[FakeNode() for _ in range(5)])],
    )
    huge_bg_apps = [
        FakeNode(
            pid=400 + i,
            children=[
                FakeNode(
                    children=[FakeNode(counter=bg_visits2) for _ in range(100)],
                    counter=bg_visits2,
                )
                for _ in range(4)
            ],
            counter=bg_visits2,
        )
        for i in range(5)
    ]
    FakeAtspi.desktop = FakeNode(children=[active_app_empty, *huge_bg_apps])
    assert sys_obj._focused_accessible() is None
    assert bg_visits2[0] <= linux_screen._FOCUS_FALLBACK_BUDGET

    # Case 3: Multi-process app where active PID does not match the AT-SPI app PID,
    # but the app's ACTIVE window holds a focused password field -> still detected within budget.
    bg_visits3 = [0]
    inactive_huge = FakeNode(
        pid=501,
        children=[
            FakeNode(
                children=[FakeNode(counter=bg_visits3) for _ in range(100)],
                counter=bg_visits3,
            )
            for _ in range(3)
        ],
        counter=bg_visits3,
    )
    multi_proc_pw = FakeNode(role="password text", states={FakeStateType.FOCUSED})
    multi_proc_app = FakeNode(
        pid=502,
        children=[FakeNode(states={FakeStateType.ACTIVE}, children=[multi_proc_pw])],
    )
    FakeAtspi.desktop = FakeNode(children=[inactive_huge, multi_proc_app])
    monkeypatch.setattr(sys_obj, "active_window", lambda: (202, 999, ("electron",)))
    assert sys_obj.focus_is_password() is True


# -- live Xvfb GTK text window test (runs in linux-screen CI job) ------------


_RUN_LIVE_LINUX = sys.platform == "linux" and (
    os.environ.get("OPENPROGRAM_TEST_LINUX_SCREEN") == "1" or bool(os.environ.get("DISPLAY"))
)


@pytest.mark.skipif(
    not _RUN_LIVE_LINUX,
    reason="Real X11 GTK test runs on Linux with DISPLAY or OPENPROGRAM_TEST_LINUX_SCREEN=1",
)
def test_linux_x11_live_gtk_screen_roundtrip(tmp_path):
    """Open a real GTK 3 TextView under Xvfb and exercise screenshot, click, type, scroll, and text check.

    When ``OPENPROGRAM_TEST_LINUX_SCREEN=1`` is set (the CI job), missing DISPLAY/xdotool/GDK
    MUST fail rather than skip.
    """
    from openprogram.programs.tools.computer_use.computer_use.desktop.linux import x11

    support = LinuxScreen.support()
    assert support["available"], f"Linux X11 whole-screen driver unavailable on CI host: {support['reason']}"

    driver = LinuxScreen()
    assert not driver.locked(), "Linux X11 session reports locked; an unlocked Xvfb desktop is required"
    displays = driver.displays()
    assert displays, "Linux X11 host reported no monitor"

    text_out = tmp_path / "gtk_buffer.txt"
    scroll_out = tmp_path / "gtk_scroll.txt"
    helper = tmp_path / "gtk_text_app.py"
    helper.write_text(
        textwrap.dedent(
            """\
            import pathlib, sys
            import gi
            gi.require_version("Gtk", "3.0")
            from gi.repository import Gtk

            text_path = pathlib.Path(sys.argv[1])
            scroll_path = pathlib.Path(sys.argv[2])

            win = Gtk.Window(title="openprogram-d11-gtk")
            win.set_default_size(560, 360)
            win.move(120, 100)
            scrolled = Gtk.ScrolledWindow()
            view = Gtk.TextView()
            buf = view.get_buffer()
            scrolled.add(view)
            win.add(scrolled)

            def on_changed(_buf):
                start, end = buf.get_bounds()
                text_path.write_text(buf.get_text(start, end, True), encoding="utf-8")

            def on_scroll(adj):
                scroll_path.write_text(f"{adj.get_value():.2f}", encoding="utf-8")

            buf.connect("changed", on_changed)
            scrolled.get_vadjustment().connect("value-changed", on_scroll)
            win.connect("destroy", Gtk.main_quit)
            win.show_all()
            win.present()
            Gtk.main()
            """
        ),
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["PYTHONPATH"] = f"/usr/lib/python3/dist-packages:{env.get('PYTHONPATH', '')}".rstrip(":")
    proc = subprocess.Popen([sys.executable, str(helper), str(text_out), str(scroll_out)], env=env)
    try:
        xid = ""
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            assert proc.poll() is None, f"GTK helper exited early with code {proc.returncode}"
            found = x11._x("search", "--onlyvisible", "--name", "openprogram-d11-gtk", check=False)
            lines = [line.strip() for line in found.splitlines() if line.strip().isdigit()]
            if lines:
                xid = lines[0]
                break
            time.sleep(0.2)
        assert xid, "GTK text window did not map under Xvfb"

        x11._x("windowactivate", "--sync", xid, check=False, timeout=3)
        time.sleep(0.3)

        rect = linux_screen._geometry(xid)
        assert rect is not None and rect[2] > 50 and rect[3] > 50, f"Unexpected GTK geometry: {rect}"
        center = (rect[0] + rect[2] / 2.0, rect[1] + rect[3] / 2.0)
        display = next((d for d in displays if d.contains(center)), displays[0])

        policy = Policy(mode="default", refused=frozenset(), refuse_password_fields=False)
        provider = LocalScreen(
            Machine("local", "This computer"),
            "ci-linux-screen",
            driver=lambda: driver,
            policy=lambda: policy,
        )

        # 1. Screenshot via LocalScreen.get_state
        state = _run(provider, [("get_state", {})], {"display": display.id})
        assert not state.is_error, f"get_state failed: {state.text}"
        assert len(state.images) == 1 and state.images[0].startswith(b"\x89PNG\r\n\x1a\n")

        shot = screen_shots._shots[("agent-linux", display.id)]
        click_x = max(1.0, min(shot.width - 2.0, (center[0] - display.origin[0]) * shot.scale))
        click_y = max(1.0, min(shot.height - 2.0, (center[1] - display.origin[1]) * shot.scale))

        # 2. Click inside the GTK TextView, type 30 lines (including Chinese), and scroll.
        marker = "openprogram-d11-screen-ok"
        lines = "\n".join(f"{marker}-line-{idx}" for idx in range(1, 31)) + "\n你好"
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

        # 3. Verify typed text landed in the GTK TextView buffer.
        deadline = time.monotonic() + 5.0
        content = ""
        while time.monotonic() < deadline:
            if text_out.exists():
                content = text_out.read_text(encoding="utf-8")
                if f"{marker}-line-1" in content and f"{marker}-line-30" in content and "你好" in content:
                    break
            time.sleep(0.1)
        assert f"{marker}-line-1" in content and f"{marker}-line-30" in content and "你好" in content, (
            f"Expected typed ASCII + Chinese lines in GTK TextView, got: {content!r}"
        )
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
