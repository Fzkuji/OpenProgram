"""The Windows computer_use backend against Windows itself: hidden controls of this process, COM and the shell.

Nothing here takes the pointer, the keyboard or the foreground.
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
import time

import pytest

from openprogram.programs.tools.computer_use.computer_use.desktop.windows import (computer as windows,
    win32 as win_win32)

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")


class _Control:
    """A hidden control of its own thread with an ordinary message loop, which translates keys to characters."""

    def __init__(self, window_class: str, library: str = "", delay: float = 0.0) -> None:
        from ctypes import wintypes
        self.user32 = ctypes.WinDLL("user32")
        self.delay = delay  # the program's own work for each character
        if library:
            ctypes.WinDLL(library)
        self.user32.CreateWindowExW.restype = ctypes.c_void_p
        self.user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                                *[ctypes.c_int] * 4, *[ctypes.c_void_p] * 4]
        self.user32.SendMessageW.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.WPARAM, ctypes.c_void_p]
        self.user32.PostMessageW.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.hwnd, self.ready = 0, threading.Event()
        self.thread = threading.Thread(target=self._run, args=(window_class,), daemon=True)
        self.thread.start()
        self.ready.wait(10)
        if not self.hwnd:
            pytest.skip(f"no {window_class} control in this session")

    def _run(self, window_class: str) -> None:
        from ctypes import wintypes
        ctypes.WinDLL("ole32").OleInitialize(None)  # a rich edit fails as it closes on a thread without OLE
        # ES_MULTILINE | ES_AUTOVSCROLL | ES_WANTRETURN, without WS_VISIBLE.
        self.hwnd = self.user32.CreateWindowExW(0, window_class, "", 0x4 | 0x40 | 0x1000, 0, 0, 400, 400,
                                                None, None, None, None) or 0
        self.ready.set()
        message = wintypes.MSG()
        while self.hwnd and self.user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            if message.message == 0x0102:  # WM_CHAR
                time.sleep(self.delay)
            self.user32.TranslateMessage(ctypes.byref(message))
            self.user32.DispatchMessageW(ctypes.byref(message))
        if self.hwnd:
            self.user32.DestroyWindow(ctypes.c_void_p(self.hwnd))

    def text(self) -> str:
        buffer = ctypes.create_unicode_buffer(400)
        self.user32.SendMessageW(self.hwnd, 0x000D, 400, ctypes.cast(buffer, ctypes.c_void_p))  # WM_GETTEXT
        return buffer.value.replace("\r\n", "\n").replace("\r", "\n")

    def settled(self, length: int) -> str:
        deadline = time.monotonic() + 5
        while len(self.text()) < length and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.2)
        return self.text()

    def clear(self) -> None:
        self.user32.SendMessageW(self.hwnd, 0x000C, 0, None)  # WM_SETTEXT

    def close(self) -> None:
        self.user32.PostThreadMessageW(self.thread.native_id, 0x0012, 0, 0)  # WM_QUIT
        self.thread.join(5)


@pytest.mark.parametrize("window_class, library", [("EDIT", ""), ("RICHEDIT50W", "Msftedit.dll")])
def test_a_control_receives_each_character_and_new_line_once(monkeypatch, window_class, library):
    control = _Control(window_class, library)
    try:
        computer = windows.WindowsComputer()
        state = win_win32.WindowState(pid=1, window_title="", window_id=control.hwnd)
        monkeypatch.setattr(computer, "_focused", lambda state: None, raising=False)
        monkeypatch.setattr(computer, "_focus_hwnd", lambda state: control.hwnd, raising=False)
        computer._do_type_text(None, state, {"text": "line1\nline2\n\u4e2d\U0001f600"})
        assert control.settled(14) == "line1\nline2\n\u4e2d\U0001f600"
        control.clear()
        computer._do_type_text(None, state, {"text": "a\r\nb\rc\n\nd"})
        assert control.settled(8) == "a\nb\nc\n\nd"
        for key, wanted in (("a", "a"), ("5", "5"), ("A", "A"), ("exclam", "!"), ("/", "/"), ("Return", "\n"),
                            ("space", " "), ("\u0444", "\u0444")):
            control.clear()
            computer._do_press_key(None, state, {"key": key})
            assert control.settled(1) == wanted, key
    finally:
        control.close()


def _register_edit(name: str) -> None:
    """A class of its own over the system's Edit, as Windows Forms, Delphi and Visual Basic text boxes are."""
    from ctypes import wintypes

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", ctypes.c_void_p),
                    ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", ctypes.c_void_p),
                    ("hIcon", ctypes.c_void_p), ("hCursor", ctypes.c_void_p), ("hbrBackground", ctypes.c_void_p),
                    ("lpszMenuName", ctypes.c_wchar_p), ("lpszClassName", ctypes.c_wchar_p),
                    ("hIconSm", ctypes.c_void_p)]

    user32, kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    kernel32.GetModuleHandleW.restype, kernel32.GetModuleHandleW.argtypes = ctypes.c_void_p, [ctypes.c_wchar_p]
    window_class = WNDCLASSEXW(ctypes.sizeof(WNDCLASSEXW))
    assert user32.GetClassInfoExW(None, "EDIT", ctypes.byref(window_class))
    window_class.hInstance, window_class.lpszClassName = kernel32.GetModuleHandleW(None), name
    window_class.style &= ~0x4000  # CS_GLOBALCLASS
    user32.RegisterClassExW(ctypes.byref(window_class))  # fails when an earlier test registered it


@pytest.mark.parametrize("window_class", ["EDIT", "WindowsForms10.EDIT.app.0.test", "TMemo"])
def test_new_lines_keep_their_place_in_a_text_box_slower_than_the_typing(monkeypatch, window_class):
    if window_class != "EDIT":
        _register_edit(window_class)
    control = _Control(window_class, delay=0.01)
    try:
        computer = windows.WindowsComputer()
        state = win_win32.WindowState(pid=1, window_title="", window_id=control.hwnd)
        monkeypatch.setattr(computer, "_focused", lambda state: None, raising=False)
        monkeypatch.setattr(computer, "_focus_hwnd", lambda state: control.hwnd, raising=False)
        text = "first line of the text\nsecond line\nthird"
        computer._do_type_text(None, state, {"text": text})
        assert control.settled(len(text)) == text
    finally:
        control.close()


@pytest.mark.parametrize("before", ["", "import ctypes; ctypes.WinDLL('ole32').CoInitializeEx(None, 2)"],
                         ids=["the first import", "a single-threaded apartment"])
def test_ui_automation_is_available_on_the_thread_that_first_asks(before):
    pytest.importorskip("comtypes")
    code = f"""
import threading
from openprogram.programs.tools.computer_use.computer_use.desktop.windows import win32
def ask():
    {before or 'pass'}
    print([win32.support() for _ in range(2)], win32._uia()[0].GetRootElement() is not None)
thread = threading.Thread(target=ask); thread.start(); thread.join()
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, encoding="utf-8", timeout=120)
    assert done.stdout.strip() == f"{[{'available': True, 'reason': ''}] * 2} True", done.stderr


def test_the_shell_lists_start_menu_entries():
    pytest.importorskip("comtypes")
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import start_menu
    rows, why = start_menu._load()
    if why == "the shell listed none":
        pytest.skip("this account has no Start menu")
    assert why == "" and all(row["name"] and row["app_id"] for row in rows)
    # Each program is found under an entry that starts it, whatever other entries share its file name.
    for row in rows:
        if row["program"].lower().endswith(".exe"):
            assert start_menu.entry_for(rows, row["program"])["program"].lower() == row["program"].lower()


def test_console_programs_are_told_from_windowed_ones():
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import start_menu
    system = os.path.join(os.environ["SystemRoot"], "System32")
    for file, console in (("cmd.exe", True), ("mstsc.exe", False)):
        if os.path.exists(os.path.join(system, file)):
            row = {"name": file, "app_id": file, "program": os.path.join(system, file), "arguments": ""}
            assert start_menu._is_console(row) is console, file


@pytest.mark.parametrize("app_id, program", [("Microsoft.WindowsTerminal_8wekyb3d8bbwe!App", "windowsterminal.exe"),
                                             ("Microsoft.WindowsNotepad_8wekyb3d8bbwe!App", "notepad.exe")])
def test_the_program_of_a_package_comes_from_its_manifest(app_id, program):
    found = win_win32._package_program(app_id)
    if not found:
        pytest.skip(f"{app_id} is not installed")
    assert os.path.basename(found).lower() == program and os.path.exists(found)
    assert win_win32._package_program("Nobody.Nothing_8wekyb3d8bbwe!App") == ""


# Lowers its own token, then runs the next argument: a new process takes the level of the token it starts with.
_LOWERED = """
import ctypes, subprocess, sys
from ctypes import wintypes
advapi32, kernel32 = ctypes.WinDLL("advapi32"), ctypes.WinDLL("kernel32")
class Label(ctypes.Structure):
    _fields_ = [("sid", ctypes.c_void_p), ("attributes", wintypes.DWORD)]
token, label = ctypes.c_void_p(), Label(None, 0x20)
kernel32.GetCurrentProcess.restype = ctypes.c_void_p
assert advapi32.OpenProcessToken(ctypes.c_void_p(kernel32.GetCurrentProcess()), 0x88, ctypes.byref(token))
assert advapi32.ConvertStringSidToSidW("S-1-16-4096", ctypes.byref(label))
assert advapi32.SetTokenInformation(token, 25, ctypes.byref(label), ctypes.sizeof(label))
sys.exit(subprocess.run([sys.executable, "-c", *sys.argv[1:]]).returncode)
"""
_TYPES = """
import os, sys
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import NotDispatched
from openprogram.programs.tools.computer_use.computer_use.desktop.windows import computer, delivery, win32
hwnd, pid = map(int, sys.argv[1:])
def refused(step):
    try:
        return step()
    except NotDispatched as exc:
        return "higher privileges" in str(exc)
driver = computer.WindowsComputer()
driver._focused = lambda state: None
driver._focus_hwnd = lambda state: hwnd
state = win32.WindowState(pid=pid, window_title="", window_id=hwnd)
print(hex(delivery.integrity(os.getpid())),
      refused(lambda: driver._do_type_text(None, state, {"text": "x"})),
      refused(lambda: driver._do_press_key(None, state, {"key": "Return"})),
      refused(lambda: delivery.refuse_higher_privilege(pid, "this test")))
"""


def test_input_to_a_window_of_higher_integrity_is_refused_and_not_reported_as_sent():
    """A process of low integrity stands to this one as an ordinary process to one run as administrator."""
    control = _Control("EDIT")
    try:
        done = subprocess.run([sys.executable, "-c", _LOWERED, _TYPES, str(control.hwnd), str(os.getpid())],
                              capture_output=True, encoding="utf-8", timeout=120)
        assert done.stdout.split() == ["0x1000", "True", "True", "True"], done.stderr
        assert control.text() == ""
    finally:
        control.close()
