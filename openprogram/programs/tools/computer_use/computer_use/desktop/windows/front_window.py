"""The window the user is in and the text selected there: what the App's Quick Entry box asks before it opens.

Read-only: the foreground window from Win32, the selection from the focused
element's UI Automation text pattern. No key is sent and the clipboard is
not touched, so an application without a text pattern reports no selection.
"""
from __future__ import annotations

import contextlib
import ctypes
from pathlib import PureWindowsPath
import threading
from typing import Any, Callable

from . import win32

#: How long a busy application may take to answer about its selection.
SELECTION_SECONDS = 0.7
MAX_SELECTION_CHARS = 20_000

# The desktop, the taskbar and the Start menu: in front when no application is.
_SHELL_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
                            "XamlExplorerHostIslandWindow"})


def _description(exe: str) -> str:
    """The product's own name from the program's version resource ("Google Chrome"); "" without one."""
    from ctypes import wintypes
    version = ctypes.WinDLL("version")
    version.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p]
    version.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    version.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    version.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
                                       ctypes.POINTER(wintypes.UINT)]
    size = version.GetFileVersionInfoSizeW(exe, None)
    if not size:
        return ""
    data = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(exe, 0, size, data):
        return ""
    value, length = ctypes.c_void_p(), wintypes.UINT()
    if not version.VerQueryValueW(data, "\\VarFileInfo\\Translation", ctypes.byref(value), ctypes.byref(length)) \
            or length.value < 4:
        return ""
    language, codepage = (ctypes.c_uint16 * 2).from_address(value.value)
    name = f"\\StringFileInfo\\{language:04x}{codepage:04x}\\FileDescription"
    if not version.VerQueryValueW(data, name, ctypes.byref(value), ctypes.byref(length)) or not length.value:
        return ""
    return ctypes.wstring_at(value.value, length.value).split("\0", 1)[0].strip()


def _selected_ranges(hwnd: int) -> list[Any]:
    """The text ranges selected in the focused element, while ``hwnd`` is still the window in front."""
    automation, module = win32._uia()
    focused = automation.GetFocusedElement()
    if not focused or focused.CurrentIsPassword or int(win32._user32().GetForegroundWindow() or 0) != hwnd:
        return []
    pattern = None
    # A caret inside a document can put the focus on an element whose ancestor holds the text.
    for _ in range(6):
        raw = focused.GetCurrentPattern(win32.TEXT)
        if raw:
            pattern = raw.QueryInterface(module.IUIAutomationTextPattern)
            break
        focused = win32._THREAD.walker.GetParentElement(focused)
        if not focused:
            break
    if pattern is None:
        return []
    ranges = pattern.GetSelection()
    return [ranges.GetElement(i) for i in range(ranges.Length)]


def selected_text(hwnd: int) -> str:
    """The text selected in the focused element as it stands there, while ``hwnd`` is still the window in front.

    One character more than ``MAX_SELECTION_CHARS`` marks a longer selection.
    """
    parts = [str(each.GetText(MAX_SELECTION_CHARS + 1) or "") for each in _selected_ranges(hwnd)]
    text = "\n".join(part for part in parts if part).replace("\r\n", "\n").replace("\r", "\n")
    return text[:MAX_SELECTION_CHARS + 1]


def selection_boxes(hwnd: int) -> list[tuple[float, ...]]:
    """Where the visible lines of the selection are on the screen, each as ``(x, y, width, height)``."""
    numbers = [float(n) for each in _selected_ranges(hwnd) for n in (each.GetBoundingRectangles() or ())]
    return [tuple(numbers[i:i + 4]) for i in range(0, len(numbers) - 3, 4)]


def _selection(hwnd: int) -> str:
    text = selected_text(hwnd).strip()
    return text if len(text) <= MAX_SELECTION_CHARS else text[:MAX_SELECTION_CHARS] + "\n…"


def within(timeout: float, read: Callable[[], Any]) -> Any:
    """What ``read`` finds out about another application; ``None`` when it fails or takes longer than ``timeout``."""
    found: list[Any] = []

    def run() -> None:
        # An element that went away, or an application without UI Automation, has nothing to answer.
        with contextlib.suppress(Exception):
            found.append(read())

    # A thread of its own: a hung application blocks the call, not the box.
    reader = threading.Thread(target=run, name="front-window-selection", daemon=True)
    reader.start()
    reader.join(timeout)
    return found[0] if found else None


def selection(hwnd: int, timeout: float = SELECTION_SECONDS) -> str:
    """The selected text, or "" when there is none or the application does not answer in time."""
    return within(timeout, lambda: _selection(hwnd)) or ""


def app_name(hwnd: int) -> str:
    """The name of the program a window belongs to; the window's title when the program cannot be read."""
    exe = win32._exe(win32._window_pid(hwnd))
    return (_description(exe) if exe else "") or PureWindowsPath(exe).stem or win32._text(hwnd)


def front_window(exclude_pid: int = 0) -> dict[str, Any] | None:
    """``{id, pid, app, title, selection}`` of the window in front; ``None`` for the shell or ``exclude_pid``."""
    hwnd = int(win32._user32().GetForegroundWindow() or 0)
    if not hwnd or win32._class(hwnd) in _SHELL_CLASSES:
        return None
    pid = win32._window_pid(hwnd)
    if not pid or pid == exclude_pid:
        return None
    return {"id": hwnd, "pid": pid, "app": app_name(hwnd), "title": win32._text(hwnd), "selection": selection(hwnd)}


__all__ = ["app_name", "front_window", "selected_text", "selection", "selection_boxes", "within"]
