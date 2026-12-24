"""A paste that a program reads is told apart from one it ignores, on a clipboard of its own.

The clipboard belongs to a window station. Each case runs in a process that
creates a private one, so the clipboard and the windows of the person at this
computer are not involved.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the Windows clipboard")

PRELUDE = """
import ctypes, threading, time
from ctypes import wintypes
user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.CreateWindowStationW.restype = user32.CreateDesktopW.restype = wintypes.HANDLE
user32.CreateWindowStationW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
user32.CreateDesktopW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p]
user32.SetProcessWindowStation.argtypes = user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
station = user32.CreateWindowStationW(None, 0, 0x37F, None)
if not station or not user32.SetProcessWindowStation(station):
    raise SystemExit("SKIP no window station")
desktop = user32.CreateDesktopW("paste", None, None, 0, 0x1FF, None)
if not desktop or not user32.SetThreadDesktop(desktop):
    raise SystemExit("SKIP no desktop")

from openprogram.programs.tools.computer_use.computer_use.desktop.windows import clipboard, dictation, paste_offer
clipboard._set_clipboard("copied before", None)

def read_in_background():
    found = []
    def read():
        user32.SetThreadDesktop(desktop)
        found.append(clipboard._clipboard_text())
    thread = threading.Thread(target=read)
    thread.start()
    return found, thread
"""


def run(body: str) -> str:
    done = subprocess.run([sys.executable, "-c", PRELUDE + textwrap.dedent(body)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120)
    if done.stderr.startswith("SKIP"):
        pytest.skip(done.stderr.strip())
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_a_program_that_reads_the_text_has_pasted_and_the_clipboard_comes_back():
    assert run("""
        reads = []
        took = dictation._paste("one\\ntwo", lambda: reads.append(read_in_background()))
        reads[0][1].join(5)
        print(took, reads[0][0], repr(clipboard._clipboard_text()))
    """).strip() == "True ['one\\r\\ntwo'] 'copied before'"


def test_a_program_that_ignores_the_key_is_reported():
    assert run("""
        dictation.PASTE_SECONDS = 0.3
        print(dictation._paste("text", lambda: None), repr(clipboard._clipboard_text()))
    """).strip() == "False 'copied before'"


def test_what_the_user_copies_meanwhile_stays():
    assert run("""
        dictation.PASTE_SECONDS = 0.3
        def copy():
            def other():
                user32.SetThreadDesktop(desktop)
                clipboard._set_clipboard("copied meanwhile", None)
            thread = threading.Thread(target=other)
            thread.start()
        print(dictation._paste("text", copy), repr(clipboard._clipboard_text()))
    """).strip() == "False 'copied meanwhile'"


def test_a_clipboard_watcher_is_not_taken_for_the_program():
    # The watcher reads before the key is sent and gets nothing; the same read after the key counts.
    assert run("""
        dictation.PASTE_SECONDS = 0.3
        with paste_offer.PasteOffer("text") as offer:
            found, thread = read_in_background()
            offer._pump(0.3, lambda: False)
            thread.join(5)
            print(found, offer.taken(lambda: None, 0.2))
    """).strip() == "[None] False"
