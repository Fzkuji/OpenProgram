"""The Windows computer_use backend's host-independent parts; the UI Automation
and Win32 paths need a Windows host (see the design record)."""
from __future__ import annotations

import contextlib
import ctypes
import platform
import struct
import sys
import threading
import time
from types import SimpleNamespace
import zlib

import pytest

from openprogram.host import machines

from openprogram.programs.tools.computer_use.computer_use.desktop import backends
from openprogram.programs.tools.computer_use.computer_use.desktop.windows import (computer as windows,
    audio as windows_audio)
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import ComputerUseError
from openprogram.programs.tools.computer_use.computer_use.providers.window import provider
from openprogram.programs.tools.computer_use.computer_use.desktop.windows import formats as win_formats
from openprogram.programs.tools.computer_use.computer_use.desktop.windows import send_input as win_send_input
from openprogram.programs.tools.computer_use.computer_use.desktop.windows import win32 as win_win32


def _png_pixels(png: bytes) -> tuple[int, int, bytes]:
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    width, height = struct.unpack(">II", png[16:24])
    idat = png.index(b"IDAT")
    size = struct.unpack(">I", png[idat - 4:idat])[0]
    return width, height, zlib.decompress(png[idat + 4:idat + 4 + size])


def test_png_turns_gdi_bgra_rows_into_rgb():
    blue_red = bytes([255, 0, 0, 255, 0, 0, 255, 255])  # BGRA: blue, then red
    width, height, raw = _png_pixels(win_formats.png_encode(2, 1, blue_red))
    assert (width, height) == (2, 1)
    assert raw == bytes([0, 0, 0, 255, 255, 0, 0])  # filter byte, then RGB blue, RGB red


def test_key_chords_map_to_virtual_keys():
    assert win_formats.key_chord("Return") == ([], 0x0D, "")
    assert win_formats.key_chord("ctrl+shift+Tab") == ([0x11, 0x10], 0x09, "")
    assert win_formats.key_chord("cmd+a") == ([0x5B], ord("A"), "a")
    assert win_formats.key_chord("F5") == ([], 0x74, "")
    assert win_formats.key_chord("ctrl++") == ([0x11], 0, "+")
    assert win_formats.key_chord("plus") == ([], 0, "+")
    assert win_formats.key_chord("shift") == ([], 0x10, "")
    with pytest.raises(ComputerUseError):
        win_formats.key_chord("hyper+x")
    with pytest.raises(ComputerUseError):
        win_formats.key_chord("ctrl+nosuchkey")


def test_html_clipboard_offsets_point_at_the_fragment():
    payload = win_formats.cf_html("<b>héllo</b>")
    header = dict(line.split(":", 1) for line in payload.split(b"\r\n")[1:5] for line in [line.decode()])
    start, end = int(header["StartFragment"]), int(header["EndFragment"])
    assert payload[start:end].decode() == "<b>héllo</b>"
    assert payload[int(header["StartHTML"]):int(header["EndHTML"])].startswith(b"<html>")
    assert payload[int(header["EndHTML"]):] == b""


def test_control_types_cover_the_uia_range_with_tree_role_names():
    assert set(win_win32.CONTROL_TYPES) == set(range(50000, 50041))
    assert win_win32.CONTROL_TYPES[50000] == "button" and win_win32.CONTROL_TYPES[50004] == "edit"


def test_refused_apps_are_the_owners_list_and_openprogram(monkeypatch):
    refused = windows.WindowsComputer._refused
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {})
    assert not refused(win_win32.App(pid=2, name="KeePassXC", exe=r"C:\Program Files\KeePassXC\KeePassXC.exe"))
    monkeypatch.setattr("openprogram.state.user.config.read_config",
                        lambda: {"computer_use": {"refused_apps": ["keepassxc"]}})
    assert refused(win_win32.App(pid=2, name="KeePassXC", exe=r"C:\Program Files\KeePassXC\KeePassXC.exe"))
    assert refused({"name": "OpenProgram", "app_id": "ai.openprogram.desktop"})
    assert not refused(win_win32.App(pid=3, name="Notepad", exe=r"C:\Windows\notepad.exe"))


def test_support_reports_hosts_other_than_windows(monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    assert not win_win32.support()["available"]
    monkeypatch.setattr(backends.platform, "system", lambda: "Windows")
    monkeypatch.setattr(win_win32, "support", lambda: {"available": False, "reason": "no UIA"})
    assert backends.support() == {"available": False, "reason": "no UIA"}
    with pytest.raises(ComputerUseError, match="no UIA"):
        backends.backend()


def test_the_windows_note_says_what_the_platform_lacks_and_how_keys_are_named(local_machine):
    app = provider.AppProvider(local_machine, system="Windows")
    note = app.note()
    assert "Windows key" in note and "ctrl+c, not super+c" in note and "There is no open_file" in note
    assert "open_file" not in app.extra_actions()


def test_recording_format_is_the_shared_16k_mono_float():
    fmt = windows_audio.recorder_format()
    assert ctypes.sizeof(fmt) == 18
    assert (fmt.wFormatTag, fmt.nChannels, fmt.nSamplesPerSec, fmt.wBitsPerSample, fmt.nBlockAlign) == \
        (3, 1, 16_000, 32, 4)
    clip = windows_audio.Recording(app="x", pid=1, limit=0.001)
    clip.take(bytes(4 * 100))
    assert clip.frames == 16 and clip.seconds == pytest.approx(0.001)


def test_a_window_brought_forward_for_input_goes_back_under_the_window_it_stood_under(monkeypatch):
    from openprogram.host._platform import front

    USERS, OPERATED, ABOVE = 100, 200, 150
    calls: list[tuple] = []

    class User32:
        foreground = USERS

        def GetForegroundWindow(self):
            return self.foreground

        def GetWindow(self, hwnd, which):
            return ABOVE if (hwnd, which) == (OPERATED, 3) else 0

        def GetCursorPos(self, point):
            return True

        def SetCursorPos(self, x, y):
            return True

        def IsWindow(self, hwnd):
            return True

        def SetWindowPos(self, hwnd, after, x, y, w, h, flags):
            calls.append(("place", hwnd, after, flags))
            return True

    user32 = User32()
    monkeypatch.setattr(win_win32, "_user32", lambda: user32)
    monkeypatch.setattr(win_send_input._Forward, "restore", staticmethod(
        lambda hwnd: (calls.append(("front", hwnd)), setattr(user32, "foreground", hwnd))))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setattr(ctypes, "byref", lambda value: value, raising=False)
    wintypes = type("wintypes", (), {"POINT": lambda: type("P", (), {"x": 5, "y": 6})()})
    monkeypatch.setitem(__import__("sys").modules, "ctypes.wintypes", wintypes)
    monkeypatch.setattr(ctypes, "wintypes", wintypes, raising=False)

    with win_send_input._Forward(OPERATED):
        assert front._standing["forward"] == 1
    assert front._standing["forward"] == 0
    # Forward, the user's window back in front, then the operated one under its old neighbour without activating.
    assert calls == [("front", OPERATED), ("front", USERS), ("place", OPERATED, ABOVE, 0x13)]


@pytest.fixture
def local_machine():
    return machines.local_machine({})


def test_a_drag_posted_to_the_window_names_where_it_dropped(monkeypatch):
    posted = []

    class _User32:
        def PostMessageW(self, hwnd, message, wparam, lparam):
            posted.append(hwnd)
            return True

        def ScreenToClient(self, hwnd, point):
            return True

    computer = object.__new__(windows.WindowsComputer)
    ends = iter([((10.0, 10.0), 'button "A"'), ((50.0, 50.0), 'list "Inbox"')])
    monkeypatch.setattr(computer, "_drag_end", lambda state, args, *names: next(ends), raising=False)
    monkeypatch.setattr(computer, "_foreground_only", lambda state: False, raising=False)
    monkeypatch.setattr(computer, "_target_child", lambda hwnd, x, y: (1312456, 1, 1), raising=False)
    monkeypatch.setattr(win_win32, "_user32", lambda: _User32())
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    state = win_win32.WindowState(pid=1, window_title="Mail", window_id=7, origin=(0, 0), size=(100, 100))
    said = computer._do_drag(None, state, {"element": 1, "to_element": 2})
    assert said == 'dragged from button "A" to list "Inbox"'
    assert set(posted) == {1312456}


def test_a_running_app_takes_its_own_start_menu_row_not_a_match_in_part(monkeypatch):
    computer = object.__new__(windows.WindowsComputer)
    installed = [{"name": "Notepad++", "app_id": "notepad++"}, {"name": "Notepad", "app_id": "Microsoft.Notepad!App"}]
    monkeypatch.setattr(computer, "_installed", lambda: installed, raising=False)
    monkeypatch.setattr(computer, "_running", lambda: [win_win32.App(pid=7, name="note", exe="C:\\Tools\\note.exe")],
                        raising=False)
    monkeypatch.setattr(windows.WindowsComputer, "_refused", classmethod(lambda cls, app: False))
    info = computer.app_info("note")
    assert info["running"] and info["name"] == "note" and not info["installed"]
    monkeypatch.setattr(computer, "_running", lambda: [], raising=False)
    assert computer.app_info("Notepad")["name"] == "Notepad"


def test_the_rule_name_of_a_process_is_its_program_and_never_waits_for_the_start_menu(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import start_menu
    computer = object.__new__(windows.WindowsComputer)
    monkeypatch.setattr(computer, "_installed", lambda: pytest.fail("the shell can take seconds"), raising=False)
    monkeypatch.setattr(start_menu, "known", lambda: [], raising=False)
    monkeypatch.setattr(win_win32, "_exe", lambda pid: "C:\\Program Files\\App\\Code.exe" if pid == 7 else "")
    assert computer.app_name("7") == "Code"
    assert computer.app_name("C:\\Program Files\\App\\Code.exe") == "Code" and computer.app_name("code.exe") == "code"
    assert computer.app_name("Visual Studio Code") == "" and computer.app_name("8") == ""


# -- which application a process is ------------------------------------------------------------------------------

CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
START_MENU = [
    {"name": "Command Prompt", "app_id": r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\cmd.exe",
     "program": r"C:\WINDOWS\system32\cmd.exe", "arguments": ""},
    {"name": "Anaconda Prompt", "app_id": "Microsoft.AutoGenerated.{04D7AE9A}",
     "program": r"C:\WINDOWS\system32\cmd.exe", "arguments": "/K activate.bat"},
    {"name": "File Explorer", "app_id": "Microsoft.Windows.Explorer",
     "program": "::{52205FD8-5DFB-447D-801A-D0B52F2E83E1}", "arguments": ""},
    {"name": "Git Bash", "app_id": "Microsoft.AutoGenerated.{0FDD9C6B}",
     "program": r"C:\Program Files\Git\git-bash.exe", "arguments": "--cd-to-home"},
    {"name": "Google Chrome", "app_id": "Chrome", "program": CHROME,
     "arguments": "--source-shortcut-location=start-menu"},
    {"name": "Paint", "app_id": "Microsoft.Paint_8wekyb3d8bbwe!App", "program": "", "arguments": ""},
    {"name": "Slack", "app_id": "com.squirrel.slack.slack",
     "program": r"C:\Users\me\AppData\Local\slack\Update.exe", "arguments": "--processStart slack.exe"},
    {"name": "\u5fae\u4fe1", "app_id": r"{6D809377-6AF0-444B-8957-A3773F02200E}\Tencent\Weixin\Weixin.exe",
     "program": r"C:\Program Files\Tencent\Weixin\Weixin.exe", "arguments": ""},
]


class _Desktop:
    """Processes with windows, and the Start menu above, as the backend reads them."""

    def __init__(self, monkeypatch, processes: dict[int, tuple[str, list[int]]], packaged=None, refused=()):
        self.processes = dict(processes)
        self.launched: list[list[str]] = []
        self.on_launch = lambda: None
        self.computer = windows.WindowsComputer()
        monkeypatch.setattr(self.computer, "_installed", lambda: START_MENU, raising=False)
        monkeypatch.setattr(self.computer, "_apps_by_pid",
                            lambda: {pid: list(hwnds) for pid, (_, hwnds) in self.processes.items()}, raising=False)
        monkeypatch.setattr(win_win32, "_exe", lambda pid: self.processes.get(pid, ("", []))[0])
        monkeypatch.setattr(win_win32, "_app_model_id", lambda pid: (packaged or {}).get(pid, ""), raising=False)
        monkeypatch.setattr(win_win32, "_started", lambda pid: time.time(), raising=False)
        monkeypatch.setattr("openprogram.state.user.config.read_config",
                            lambda: {"computer_use": {"refused_apps": list(refused)}})
        monkeypatch.setattr("openprogram.host._platform.front.starting", contextlib.nullcontext)
        monkeypatch.setattr("openprogram.host._platform.front.note", lambda *pids: None)
        monkeypatch.setattr("subprocess.Popen", self._popen)

    def _popen(self, command, **_kwargs):
        self.launched.append(command)
        self.on_launch()


def test_a_running_program_is_found_by_its_start_menu_name_and_not_started_again(monkeypatch):
    desk = _Desktop(monkeypatch, {
        1: (CHROME, [11]), 2: (r"C:\Windows\explorer.exe", [12]), 3: (r"C:\Windows\System32\cmd.exe", [13]),
        4: (r"C:\Program Files\WindowsApps\Microsoft.Paint_11\PaintApp\mspaint.exe", [14]),
        5: (r"C:\Users\me\AppData\Local\slack\app-4.1\slack.exe", [15]), 6: ("", [16])},
        packaged={4: "Microsoft.Paint_8wekyb3d8bbwe!App"})
    for name, pid in {"Google Chrome": 1, "chrome": 1, "File Explorer": 2, "explorer": 2, "Command Prompt": 3,
                      "Paint": 4, "mspaint": 4, "Slack": 5}.items():
        assert desk.computer.resolve_app(name).pid == pid, name
    assert desk.launched == []
    running, installed = desk.computer.list_apps().split("Installed, not running")
    assert "Google Chrome (Chrome, pid 1" in running and "Google Chrome" not in installed
    assert "\u5fae\u4fe1" in installed and "Git Bash" in installed
    # A process whose program cannot be read has no Start menu name to go by.
    assert "- 6 (6, pid 6" in running


@pytest.mark.parametrize("name, before, exe, hwnds", [
    ("Google Chrome", {}, CHROME, [21]),
    ("Paint", {}, r"C:\Program Files\WindowsApps\Microsoft.Paint_11\PaintApp\mspaint.exe", [21]),
    # The process already ran without a window of its own; the launch opens one in it.
    ("Slack", {9: (r"C:\Users\me\AppData\Local\slack\app-4.1\slack.exe", [])},
     r"C:\Users\me\AppData\Local\slack\app-4.1\slack.exe", [21]),
    # The launcher starts a program of another name.
    ("Git Bash", {}, r"C:\Program Files\Git\usr\bin\mintty.exe", [21]),
])
def test_a_launched_program_is_recognised_when_its_window_opens(monkeypatch, name, before, exe, hwnds):
    monkeypatch.setattr("openprogram.programs.tools.computer_use.computer_use.desktop.windows.apps.LAUNCH_SECONDS", 4.0)
    desk = _Desktop(monkeypatch, {1: (r"C:\Windows\explorer.exe", [11]), **before},
                    packaged={9: "Microsoft.Paint_8wekyb3d8bbwe!App"} if name == "Paint" else {})
    if before:
        monkeypatch.setattr(desk.computer, "_running_match", lambda query: None, raising=False)
    desk.on_launch = lambda: desk.processes.update({9: (exe, hwnds)})
    assert desk.computer.resolve_app(name).pid == 9
    assert len(desk.launched) == 1


TERMINAL = {"name": "Terminal", "app_id": "Microsoft.WindowsTerminal_8wekyb3d8bbwe!App", "program": "", "arguments": ""}
TERMINAL_EXE = r"C:\Program Files\WindowsApps\Microsoft.WindowsTerminal_1\WindowsTerminal.exe"
CONTROL_PANEL = {"name": "Control Panel", "app_id": "Microsoft.Windows.ControlPanel",
                 "program": "::{5399E694-6CE5-4D6C-8FCE-1D8870FDCBA0}", "arguments": ""}
WEB_APP = {"name": "Meet", "app_id": "Chrome._crx_1", "program": CHROME.replace("chrome.exe", "chrome_proxy.exe"),
           "arguments": "--app-id=1"}


@pytest.mark.parametrize("name, exe, app_id, already", [
    ("Command Prompt", TERMINAL_EXE, TERMINAL["app_id"], False),
    ("Command Prompt", TERMINAL_EXE, TERMINAL["app_id"], True),
    ("Control Panel", r"C:\Windows\explorer.exe", "", True),
    ("Meet", CHROME, "", True),
], ids=["a new terminal", "a running terminal", "File Explorer", "a browser"])
def test_an_entry_whose_window_another_program_shows_is_that_window_alone(monkeypatch, name, exe, app_id, already):
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import start_menu
    from openprogram.runtime.permissions.refusal import Refused
    monkeypatch.setattr("openprogram.programs.tools.computer_use.computer_use.desktop.windows.apps.LAUNCH_SECONDS", 5.0)
    monkeypatch.setattr(start_menu, "_is_console", lambda row: row["name"] == "Command Prompt", raising=False)
    monkeypatch.setitem(globals(), "START_MENU", [*START_MENU, TERMINAL, CONTROL_PANEL, WEB_APP])
    desk = _Desktop(monkeypatch, {9: (exe, [11, 12])} if already else {}, packaged={9: app_id})
    desk.on_launch = lambda: desk.processes.update({9: (exe, [21, 11, 12] if already else [21])})
    app = desk.computer.resolve_app(name)
    assert (app.pid, app.name, app.window) == (9, name, 21)
    # The same name is the same window, without another start, and no other window of that program.
    assert desk.computer.resolve_app(name, launch=False) == app and len(desk.launched) == 1
    monkeypatch.setattr(win_win32, "_user32", lambda: SimpleNamespace(IsIconic=lambda hwnd: False))
    for reader in ("_rect", "_text", "_class"):
        monkeypatch.setattr(f"{windows.AppWindows.__module__}.{reader}",
                            lambda hwnd, reader=reader: (0, 0, 9, 9) if reader == "_rect" else "w")
    assert [win.hwnd for win in desk.computer._windows(app)] == [21]
    whole = desk.computer.resolve_app("9")
    assert whole.window == 0 and len(desk.computer._windows(whole)) == (3 if already else 1)
    assert whole.state_key != app.state_key
    # The program shown in the window is refused by its own name too.
    if name == "Command Prompt":
        monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {"computer_use": {"refused_apps": ["cmd"]}})
        with pytest.raises(Refused):
            desk.computer.resolve_app(name)
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {})
    desk.processes[9] = (exe, [11, 12])
    with pytest.raises(ComputerUseError, match="not running"):
        desk.computer.resolve_app(name, launch=False)


def test_a_terminal_opened_by_someone_else_is_not_a_launched_window_program(monkeypatch):
    monkeypatch.setattr("openprogram.programs.tools.computer_use.computer_use.desktop.windows.apps.LAUNCH_SECONDS", 3.0)
    monkeypatch.setitem(globals(), "START_MENU", [*START_MENU, TERMINAL])
    desk = _Desktop(monkeypatch, {}, packaged={9: TERMINAL["app_id"]})
    desk.on_launch = lambda: desk.processes.update({9: (TERMINAL_EXE, [21])})
    with pytest.raises(ComputerUseError, match="no window of it appeared"):
        desk.computer.resolve_app("Google Chrome")


def test_a_console_program_is_known_by_its_header(tmp_path):
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import start_menu
    for name, subsystem in (("console", 3), ("window", 2)):
        (tmp_path / f"{name}.exe").write_bytes(
            b"MZ".ljust(0x3C, b"\0") + struct.pack("<I", 0x80) + bytes(0x40) + b"PE\0\0".ljust(0x5C, b"\0")
            + struct.pack("<H", subsystem) + bytes(64))
    (tmp_path / "short.exe").write_bytes(b"MZ")
    rows = {name: {"name": name, "app_id": name, "program": str(tmp_path / name), "arguments": ""}
            for name in ("console.exe", "window.exe", "short.exe", "missing.exe", "start.bat", "page.html")}
    assert [name for name, row in rows.items() if start_menu._is_console(row)] == ["console.exe", "start.bat"]
    assert start_menu.window_hosts(rows["console.exe"]) == {"windowsterminal"}
    assert start_menu.window_hosts(rows["window.exe"]) == frozenset()


ACME = {"name": "Acme Billing", "app_id": r"{6D809377-6AF0-444B-8957-A3773F02200E}\AcmeBilling\client.exe",
        "program": r"C:\Program Files\AcmeBilling\client.exe", "arguments": ""}
ZETA = {"name": "Zeta Chat", "app_id": r"{6D809377-6AF0-444B-8957-A3773F02200E}\Zeta\client.exe",
        "program": r"C:\Program Files\Zeta\client.exe", "arguments": "--quiet"}


def test_programs_of_two_applications_that_share_a_file_name_are_told_apart(monkeypatch):
    from openprogram.runtime.permissions.refusal import Refused
    monkeypatch.setitem(globals(), "START_MENU", [ACME, ZETA])
    processes = {5: (ZETA["program"], [11])}
    desk = _Desktop(monkeypatch, processes)
    assert desk.computer.resolve_app("Zeta Chat").pid == 5 and desk.launched == []
    assert desk.computer.resolve_app("client").name == "Zeta Chat"
    desk = _Desktop(monkeypatch, processes, refused=["Zeta Chat"])
    with pytest.raises(Refused):
        desk.computer.resolve_app("client")
    assert _Desktop(monkeypatch, processes, refused=["Acme Billing"]).computer.resolve_app("client").pid == 5


@pytest.mark.parametrize("exe, name", [
    (r"C:\Portable\client.exe", None),
    # A launcher starts the program of the same name in the folder of the installed version.
    (r"C:\Program Files\Zeta\app-4.1\client.exe", "Zeta Chat"),
    # The id of an entry whose shortcut names no program is the path below a known folder.
    (r"C:\Program Files\Old\old.exe", "Old Tool"), (r"D:\Other\old.exe", None),
])
def test_a_shared_file_name_alone_does_not_name_a_process(exe, name):
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import start_menu
    rows = [ACME, ZETA, {"name": "Old Tool", "app_id": r"{6D809377-6AF0-444B-8957-A3773F02200E}\Old\old.exe",
                         "program": r"C:\Windows\Installer\{1}\icon.ico", "arguments": ""}]
    assert (start_menu.entry_for(rows, exe) or {}).get("name") == name


def test_a_window_another_running_program_opens_is_not_the_launched_one(monkeypatch):
    monkeypatch.setattr("openprogram.programs.tools.computer_use.computer_use.desktop.windows.apps.LAUNCH_SECONDS", 3.0)
    desk = _Desktop(monkeypatch, {5: (r"C:\Tools\mail.exe", [11])})
    monkeypatch.setattr(win_win32, "_started", lambda pid: 1000.0, raising=False)
    desk.on_launch = lambda: desk.processes.update({5: (r"C:\Tools\mail.exe", [11, 12])})
    with pytest.raises(ComputerUseError, match="no window of it appeared"):
        desk.computer.resolve_app("Google Chrome")


@pytest.mark.parametrize("listed", ["Google Chrome", "chrome", "CHROME"])
def test_refused_apps_takes_the_start_menu_name_of_a_running_program(monkeypatch, listed):
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows.screen import Owner, WindowsScreen
    from openprogram.programs.tools.computer_use.computer_use.providers.screen.step_arguments import _read_policy
    from openprogram.runtime.permissions.refusal import Refused

    desk = _Desktop(monkeypatch, {1: (CHROME, [11]), 2: (r"C:\Windows\explorer.exe", [12])}, refused=[listed])
    for query in ("chrome", "Google Chrome", "1"):
        with pytest.raises(Refused):
            desk.computer.resolve_app(query)
    assert desk.computer.resolve_app("explorer").pid == 2

    system = SimpleNamespace(exe=win_win32._exe,
                             start_menu_app=lambda pid, exe: ("Google Chrome", "Chrome") if pid == 1 else ("", ""))
    screen, policy = WindowsScreen(system), _read_policy()
    assert policy.hides(screen._owner(1)) and not policy.hides(screen._owner(2))
    assert screen._owner(2) == Owner(2, "explorer", "explorer")


@pytest.mark.parametrize("listed, name", [("winword", "Word"), ("slack", "Chat"), ("chrome", "Meet"), ("vendor", "Panel")])
def test_a_refused_program_that_is_not_running_is_neither_offered_nor_started(monkeypatch, listed, name):
    from openprogram.runtime.permissions.refusal import Refused
    rows = [{"name": "Word", "app_id": "Microsoft.Office.WINWORD.EXE.15",
             "program": r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE", "arguments": ""},
            {"name": "Chat", "app_id": "com.squirrel.chat", "program": r"C:\Users\me\AppData\Local\slack\Update.exe",
             "arguments": '--processStart "slack.exe"'},
            WEB_APP,
            {"name": "Panel", "app_id": "Microsoft.AutoGenerated.{1}", "program": r"C:\Windows\System32\rundll32.exe",
             "arguments": "vendor.dll,Open"}]
    monkeypatch.setitem(globals(), "START_MENU", rows)
    desk = _Desktop(monkeypatch, {}, refused=[listed])
    offered = desk.computer.list_apps().split("Installed, not running")[1]
    assert [row["name"] for row in rows if f"- {row['name']} (" not in offered] == [name]
    with pytest.raises(Refused):
        desk.computer.resolve_app(name)
    assert desk.launched == []


def test_every_exact_name_of_an_application_gives_one_rule_name(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import start_menu
    desk = _Desktop(monkeypatch, {1: (CHROME, [11]), 2: (r"C:\Windows\explorer.exe", [12])})
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(start_menu, "_CACHE", None)
    monkeypatch.setattr(start_menu, "_KNOWN", [], raising=False)
    monkeypatch.setattr(start_menu, "_READER", None, raising=False)
    monkeypatch.setattr(start_menu, "_read", lambda: [*START_MENU, WEB_APP])
    named = provider.AppProvider(machines.local_machine({}), system="Windows")
    monkeypatch.setattr(named, "_computer", lambda: desk.computer)
    monkeypatch.setattr(provider, "_rule_names", {})
    for names, rule in ((("chrome", "Google Chrome", "1", CHROME, "Meet"), "chrome"), (("File Explorer", "2"), "explorer"),
                        (("Slack", "com.squirrel.slack.slack"), "slack"),
                        # Another application's program with arguments of its own, and a package: as written.
                        (("Anaconda Prompt",), "anaconda prompt"), (("Paint",), "paint")):
        assert {named._rule_name(name) for name in names} == {rule}

    # A list that has grown old answers at once, also while the shell does not.
    release = threading.Event()
    monkeypatch.setattr(start_menu, "_CACHE", (time.monotonic() - 1000, [], ""))
    monkeypatch.setattr(start_menu, "_read", lambda: release.wait(20) and START_MENU)
    started = time.monotonic()
    assert desk.computer.app_name("Google Chrome") == "chrome" and time.monotonic() - started < 2
    release.set()
    start_menu._READER.join(10)


def test_the_start_menu_app_of_a_process_is_the_one_both_routes_use(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import start_menu
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows.screen import System
    monkeypatch.setattr(start_menu, "entries", lambda: START_MENU)
    monkeypatch.setattr(win_win32, "_app_model_id", lambda pid: "")
    assert System().start_menu_app(1, CHROME) == ("Google Chrome", "Chrome")
    assert System().start_menu_app(2, r"C:\Tools\mail.exe") == ("mail", "")


def test_start_menu_entries_keep_their_names_whatever_the_console_code_page(monkeypatch):
    """Names come from the shell as Unicode, never through a console's code page."""
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import start_menu

    def item(row):
        links = {"System.Link.TargetParsingPath": row["program"] or None, "System.Link.Arguments": row["arguments"] or None}
        return SimpleNamespace(Name=row["name"], Path=row["app_id"], ExtendedProperty=links.get)

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr("subprocess.run", lambda *a, **k: pytest.fail("a console program writes in its code page"))
    monkeypatch.setattr(start_menu, "_CACHE", None)
    monkeypatch.setattr(start_menu, "_read", lambda: start_menu.from_items(map(item, reversed(START_MENU))))
    assert windows.WindowsComputer()._installed() == sorted(START_MENU, key=lambda row: row["name"].lower())
    assert start_menu.problem() == ""


def test_a_start_menu_that_cannot_be_read_is_said_and_read_again(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import start_menu
    desk = _Desktop(monkeypatch, {5: (r"C:\Tools\mail.exe", [11])})
    monkeypatch.setattr(desk.computer, "_installed", start_menu.entries, raising=False)
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(start_menu, "_CACHE", None)

    def broken():
        raise OSError("the shell is gone")

    monkeypatch.setattr(start_menu, "_read", broken)
    assert "could not be read (the shell is gone)" in desk.computer.list_apps()
    with pytest.raises(ComputerUseError, match="not running.*the shell is gone"):
        desk.computer.resolve_app("Google Chrome")
    assert desk.computer.resolve_app("mail").pid == 5
    monkeypatch.setattr(start_menu, "_read", lambda: START_MENU)
    monkeypatch.setattr(start_menu, "KEEP_FAILED_SECONDS", 0.0)
    assert "Google Chrome" in desk.computer.list_apps()


# -- Windows credential / auth windows are not refused by default -----------------------------------------------

@pytest.mark.parametrize("program", ["CredentialUIBroker", "consent", "LogonUI", "LockApp", "credwiz", "1Password", "Bitwarden"])
def test_windows_credential_and_password_manager_windows_are_not_refused_by_default(monkeypatch, program):
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows.screen import Owner
    from openprogram.programs.tools.computer_use.computer_use.providers.screen.step_arguments import Policy
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {})
    app = win_win32.App(pid=1, name="Windows Security", exe=rf"C:\Windows\System32\{program}.exe")
    assert not windows.WindowsComputer._refused(app)
    assert not Policy(bypass=True, mode="bypass").hides(Owner(1, program, "Windows Security"))
    assert not Policy(bypass=True, mode="bypass").hides(Owner(2, "notepad", "Notepad"))
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    assert not provider._is_refused_app(program) and not provider._is_refused_app("notepad")
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    assert not provider._is_refused_app(program)


def test_the_stored_passwords_dialog_is_named_by_the_dll_rundll32_shows(monkeypatch):
    from openprogram.host._platform import processes
    rundll32 = r"C:\Windows\System32\rundll32.exe"
    lines = {1: f'"{rundll32}" keymgr.dll,KRShowKeyMgr', 2: rf"{rundll32} C:\Windows\System32\shell32.dll,Control_RunDLL",
             3: ""}
    monkeypatch.setattr(processes, "process_command_line", lines.get)
    assert [win_win32._program(pid, rundll32) for pid in lines] == ["keymgr", "shell32", "rundll32"]
    desk = _Desktop(monkeypatch, {1: (rundll32, [11]), 2: (rundll32, [12])})
    # Not refused unless the owner lists keymgr explicitly in computer_use.refused_apps.
    assert [desk.computer._refused(app) for app in sorted(desk.computer._running(), key=lambda app: app.pid)] == \
        [False, False]
    assert desk.computer.app_name("1") == "keymgr"
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {"computer_use": {"refused_apps": ["keymgr"]}})
    assert [desk.computer._refused(app) for app in sorted(desk.computer._running(), key=lambda app: app.pid)] == \
        [True, False]


@pytest.mark.parametrize("arguments, named", [("vendor.dll,Open", "keymgr"), ("keymgr.dll,KRShowKeyMgr", "Shortcut")])
def test_a_shortcut_to_rundll32_still_matches_user_refused_dll_name(monkeypatch, arguments, named):
    from openprogram.host._platform import processes
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import start_menu
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows.screen import System, WindowsScreen
    from openprogram.programs.tools.computer_use.computer_use.providers.screen.step_arguments import Policy
    rundll32 = r"C:\Windows\System32\rundll32.exe"
    rows = [*START_MENU, {"name": "Shortcut", "app_id": "Microsoft.AutoGenerated.{1}", "program": rundll32,
                          "arguments": arguments}]
    monkeypatch.setitem(globals(), "START_MENU", rows)
    monkeypatch.setattr(start_menu, "entries", lambda: rows)
    monkeypatch.setattr(processes, "process_command_line", lambda pid: f'"{rundll32}" keymgr.dll,KRShowKeyMgr')
    desk = _Desktop(monkeypatch, {1: (rundll32, [11])})
    app, = desk.computer._running()
    assert app.name == named and not desk.computer._refused(app)
    system = System()
    monkeypatch.setattr(system, "exe", lambda pid: rundll32)
    owner = WindowsScreen(system)._owner(1)
    assert owner.name == named and not Policy(bypass=True, mode="bypass").hides(owner)
    assert Policy(refused=frozenset({"keymgr"})).refused_app(owner)


# -- input that Windows does not deliver ------------------------------------------------------------------------

class _BlockedUser32:
    def PostMessageW(self, *_args):
        return 0

    def SendInput(self, *_args):
        return 0


@pytest.mark.parametrize("code, said", [(5, "higher privileges"), (1400, "did not deliver")])
def test_a_message_windows_does_not_take_is_an_error(monkeypatch, code, said):
    computer = windows.WindowsComputer()
    monkeypatch.setattr(win_win32, "_user32", _BlockedUser32)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: code, raising=False)
    monkeypatch.setattr(computer, "_target_child", lambda hwnd, x, y: (7, 1, 1), raising=False)
    monkeypatch.setattr(computer, "_foreground_only", lambda state: False, raising=False)
    state = win_win32.WindowState(pid=1, window_title="", window_id=7, size=(100, 100), has_screenshot=True)
    for step, args in ((computer._do_click, {"x": 10, "y": 10}), (computer._do_scroll, {"x": 10, "y": 10}),
                       (computer._do_drag, {"x": 1, "y": 1, "to_x": 9, "to_y": 9}),
                       (computer._do_hover, {"x": 10, "y": 10})):
        with pytest.raises(ComputerUseError, match=said):
            step(None, state, args)
    with pytest.raises(ComputerUseError, match="0 of 1 input events"):
        win_send_input._send_key(0x41, False)


def test_a_window_that_closes_on_the_press_took_the_step(monkeypatch):
    class ClosesOnPress:
        open = True

        def PostMessageW(self, hwnd, message, wparam, lparam):
            was_open, self.open = self.open, self.open and message not in (0x0100, 0x0201)  # key and button down
            return was_open

        def MapVirtualKeyW(self, *_args):
            return 0

    computer = windows.WindowsComputer()
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 1400, raising=False)
    monkeypatch.setattr(computer, "_target_child", lambda hwnd, x, y: (7, 1, 1), raising=False)
    monkeypatch.setattr(computer, "_foreground_only", lambda state: False, raising=False)
    monkeypatch.setattr(computer, "_focused", lambda state: None, raising=False)
    monkeypatch.setattr(computer, "_focus_hwnd", lambda state: 7, raising=False)
    state = win_win32.WindowState(pid=1, window_title="", window_id=7, size=(100, 100), has_screenshot=True)
    for step, args in ((computer._do_press_key, {"key": "Return"}), (computer._do_click, {"x": 1, "y": 1}),
                       (computer._do_click, {"x": 1, "y": 1, "click_count": 2})):
        user32 = ClosesOnPress()
        monkeypatch.setattr(win_win32, "_user32", lambda user32=user32: user32)
        assert step(None, state, args) and not user32.open


def test_a_window_of_a_program_run_as_administrator_is_refused_before_anything_is_sent(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import actions
    computer = windows.WindowsComputer()
    levels = {41: 0x3000, 42: 0x2000, 43: None}
    done = []

    def refuse(pid, label):
        from openprogram.programs.tools.computer_use.computer_use.desktop.windows import delivery
        delivery.refuse_higher_privilege(pid, label, lambda each: levels.get(each, 0x2000))

    monkeypatch.setattr(actions, "refuse_higher_privilege", refuse, raising=False)
    monkeypatch.setattr(win_win32, "_uia", lambda: None)
    monkeypatch.setattr(computer, "resolve_app", lambda query, launch=True: win_win32.App(int(query), "regedit", ""),
                        raising=False)
    monkeypatch.setattr(computer, "_do_press_key", lambda app, state, args: done.append(app.pid) or "pressed",
                        raising=False)
    monkeypatch.setattr(computer, "_do_wait", lambda app, state, args: "waited", raising=False)
    for pid in (41, 43):
        with pytest.raises(ComputerUseError, match="regedit runs with higher privileges"):
            computer.act("s", "press_key", {"app": str(pid), "key": "a"})
        assert computer.act("s", "wait", {"app": str(pid)}) == "waited"
    assert computer.act("s", "press_key", {"app": "42", "key": "a"}) == "pressed" and done == [42]


@pytest.mark.skipif(sys.platform != "win32", reason="reads a process token")
def test_the_integrity_level_of_this_process_is_read():
    import os
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import delivery
    assert delivery.integrity(os.getpid()) in (0x1000, 0x2000, 0x2100, 0x3000, 0x4000)
    delivery.refuse_higher_privilege(os.getppid(), "the parent", lambda pid: 0x2000)


# -- what a host without UI Automation says ---------------------------------------------------------------------------------

def test_only_a_missing_package_is_answered_with_installing_it(monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    for error, said in ((ImportError("No module named 'comtypes'"), True), (OSError("class not registered"), False)):
        def fails(error=error):
            raise error
        monkeypatch.setattr(win_win32, "_automation", fails)
        state = win_win32.support()
        assert not state["available"] and str(error) in state["reason"]
        assert ("install comtypes" in state["reason"]) is said
        with pytest.raises(ComputerUseError, match="UI Automation is not available"):
            windows.WindowsComputer().act("s", "wait", {"app": "x"})


def test_the_whole_screen_setting_names_the_systems_it_runs_on():
    from openprogram.state import settings
    said = next(spec.help for spec in settings.SETTINGS if spec.key == "computer_use.whole_screen")
    assert "Windows" in said and "Linux" in said and "macOS" in said


@pytest.mark.parametrize("multiline_edit", [True, False])
def test_a_line_break_is_typed_as_one_new_line_however_it_is_written(monkeypatch, multiline_edit):
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import keyboard

    posted = []
    monkeypatch.setattr(keyboard, "post", lambda hwnd, message, wparam, lparam, **_: posted.append((message, wparam)))
    monkeypatch.setattr(keyboard, "_is_edit", lambda hwnd: multiline_edit)
    monkeypatch.setattr(win_win32, "_user32", lambda: SimpleNamespace(
        GetWindowLongW=lambda hwnd, index: 0x4, MapVirtualKeyW=lambda vk, kind: 0))
    computer = windows.WindowsComputer()
    for name, answer in (("_focused", None), ("_focus_hwnd", 11), ("_foreground_only", False), ("_refuse_secure", None)):
        monkeypatch.setattr(computer, name, lambda *_args, answer=answer: answer, raising=False)
    computer._do_type_text(None, SimpleNamespace(), {"text": "a\r\nb\rc\nd"})
    new_line = (win_win32.WM_CHAR, 0x0D) if multiline_edit else (win_win32.WM_KEYDOWN, 0x0D)
    assert posted.count(new_line) == 3
    assert [chr(value) for message, value in posted if message == win_win32.WM_CHAR and value != 0x0D] == list("abcd")


@pytest.mark.parametrize("name, operated", [
    ("Paint", None), ("mspaint", None), ("cmd", None),  # the installed application of that name, not a running one
    ("paint.n", "paintdotnet"), ("keepno", "keepnote"), ("9", "keepnote")])
def test_rules_know_the_application_a_name_operates(monkeypatch, name, operated):
    """A name in full is that application's, whatever runs; part of a name is that of the running one it operates."""
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import start_menu
    paint_net = {"name": "Paint.NET", "app_id": "paintdotnet", "program": r"C:\Apps\paint.net\paintdotnet.exe",
                 "arguments": ""}
    git_cmd = {"name": "Git CMD", "app_id": "git-cmd", "program": r"C:\Apps\Git\git-cmd.exe", "arguments": ""}
    monkeypatch.setitem(globals(), "START_MENU", [git_cmd, *START_MENU, paint_net])
    monkeypatch.setattr(start_menu, "known", lambda: START_MENU)
    monkeypatch.setattr(start_menu, "_package_program_name", lambda app_id: "mspaint" if "Paint_" in app_id else "")
    desk = _Desktop(monkeypatch, {8: (paint_net["program"], [11]), 9: (r"D:\portable\keepnote.exe", [12]),
                                  10: (r"D:\portable\mspainter.exe", [13]), 11: (r"D:\portable\cmder.exe", [14])})
    named = provider.AppProvider(machines.local_machine({}), system="Windows")
    monkeypatch.setattr(named, "_computer", lambda: desk.computer)
    monkeypatch.setattr(provider, "_rule_names", {})
    app = desk.computer._running_match(name)
    keys = set(desk.computer._keys(app or desk.computer._installed_match(name)))
    assert (app and app.also[0]) == operated
    assert {key.lower() for key in keys if key} <= set(named._names(name))
    if operated is None:
        assert not {"paint.net", "keepnote", "mspainter", "cmder", "git cmd"} & set(named._names(name))


def test_an_application_is_known_under_all_its_names(monkeypatch):
    """What the deny and ask rules of ``runtime/permissions`` are matched against."""
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import start_menu
    paint = "Microsoft.Paint_8wekyb3d8bbwe!App"
    desk = _Desktop(monkeypatch, {1: (CHROME, [11]), 2: (r"C:\Apps\mspaint.exe", [12])}, packaged={2: paint})
    monkeypatch.setattr(start_menu, "known", lambda: [*START_MENU, WEB_APP])
    monkeypatch.setattr(win_win32, "_package_program", lambda app_id: r"C:\Apps\mspaint.exe" if app_id == paint else "")
    start_menu._package_program_name.cache_clear()
    named = provider.AppProvider(machines.local_machine({}), system="Windows")
    monkeypatch.setattr(named, "_computer", lambda: desk.computer)
    monkeypatch.setattr(provider, "_rule_names", {})
    try:
        for name, first in (("Paint", "paint"), ("mspaint", "mspaint"), ("2", "mspaint"), (paint, paint.lower())):
            asked = named.approval({"app": name}, [("click", {"element": 1})])
            assert asked.rule == f"window {first}"
            assert {asked.rule, *asked.also} == {"window paint", "window mspaint", f"window {paint.lower()}"}, name
        for name in ("Google Chrome", "1", CHROME):
            assert named._names(name)[0] == "chrome" and "google chrome" in named._names(name)
        # A web app opens in the browser; the browser is not that web app.
        assert "chrome" in named._names("Meet") and "meet" not in named._names("chrome")
        # Another entry that starts the same program is another application.
        assert "anaconda prompt" not in named._names("cmd") and "command prompt" in named._names("cmd")
        # The prompt with a set-up script opens a window of cmd, so a rule for cmd holds for it.
        assert {"anaconda prompt", "cmd"} <= set(named._names("Anaconda Prompt"))
        # Part of a name opens the application too, while a full name is only its own.
        assert "paint" in named._names("pain") and named._names("Nowhere") == ("nowhere",)
    finally:
        start_menu._package_program_name.cache_clear()
