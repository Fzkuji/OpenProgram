"""Text spoken or rewritten with the App's dictation box, written at the cursor of the window in front.

:func:`target` says where the user is and what is selected there, before the
box records. :func:`insert` types one line as Unicode key events, and pastes
text with line breaks, where a typed Return could send a message or run a
command. The clipboard gets its content back afterwards.

Nothing is typed into a password field, into a program with higher privileges
than this one, or where the focus is a control that takes no text. A focus that
cannot be read counts as one of these: the answer then names the reason, and
the App leaves the text on the clipboard.
"""
from __future__ import annotations

import contextlib
import ctypes
import struct
import time
from typing import Any

from ..cross_platform.base import ComputerUseError, NotDispatched
from . import front_window, win32
from .clipboard import _set_clipboard
from .delivery import refuse_higher_privilege
from .send_input import _INPUT, _Forward, _send, _send_key

#: How long a program may take to answer what has the focus: before recording, and before the text is written.
TARGET_SECONDS = 0.7
#: How long the first use may take to load UI Automation, before either limit counts.
LOAD_SECONDS = 2.0
FOCUS_SECONDS = 1.5
#: How long the keys of the shortcut may stay down: typed text would combine with them.
RELEASE_SECONDS = 3.0
MAX_TEXT_CHARS = 100_000

# A Windows Terminal pane is of the type "text" and takes typing.
_NOT_TYPED_INTO = (win32._NOT_TEXT_ROLES - {"text"}) | {"list", "tree", "tab"}
# Browsers build their UI Automation tree when it is first asked for. Until then the focus is the bare window,
# which does not say whether a password field has the caret.
_BROWSER_CLASSES = frozenset({"Chrome_WidgetWin_1", "MozillaWindowClass"})
_MODIFIERS = (0x10, 0x11, 0x12, 0x5B, 0x5C)  # Shift, Ctrl, Alt, both Windows keys

# Clipboard formats that are GDI handles or belong to their owner, not memory that can be copied.
_NOT_MEMORY = frozenset({2, 3, 9, 14, 0x80, 0x82, 0x83, 0x8E})
# OLE writes the owner's window handle and its own bookkeeping here; restored, they would name an owner that is gone.
_OLE_FORMATS = frozenset({"DataObject", "Ole Private Data"})


def _front() -> int:
    return int(win32._user32().GetForegroundWindow() or 0)


def _focus(hwnd: int) -> str:
    """Why the focused element takes no text ("password", "not-text", "unreadable"); "" when it does."""
    automation, module = win32._uia()
    focused = automation.GetFocusedElement()
    if not focused:
        return "unreadable"
    if focused.CurrentIsPassword:
        return "password"
    role = win32.CONTROL_TYPES.get(int(focused.CurrentControlType), "")
    if role in ("window", "pane") and win32._class(hwnd) in _BROWSER_CLASSES:
        return "unreadable"
    if role in _NOT_TYPED_INTO:
        return "not-text"
    if role in ("edit", "document"):
        # A web page's own body is a read-only document: letters typed there are its shortcuts.
        value = focused.GetCurrentPattern(win32.VALUE)
        if value and value.QueryInterface(module.IUIAutomationValuePattern).CurrentIsReadOnly:
            return "not-text"
    return ""


def _ask_for_page(hwnd: int) -> None:
    """Ask the page windows inside a Chromium window for their elements, which has Chromium build the page's tree."""
    from ctypes import wintypes
    automation, _ = win32._uia()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(child, _):
        if win32._class(child) == "Chrome_RenderWidgetHostHWND":
            with contextlib.suppress(Exception):  # a page that closes meanwhile
                automation.ElementFromHandle(child)
        return True

    win32._user32().EnumChildWindows(hwnd, visit, 0)


def refusal(hwnd: int, seconds: float) -> str:
    """Why nothing may be typed into the window ``hwnd``; "" when it may."""
    if not hwnd or win32._class(hwnd) in front_window._SHELL_CLASSES:
        return "no-window"
    try:
        refuse_higher_privilege(win32._window_pid(hwnd), "This window")
    except NotDispatched:
        return "elevated"

    def read() -> str:
        until = time.monotonic() + seconds
        found = _focus(hwnd)
        if found == "unreadable" and win32._class(hwnd) == "Chrome_WidgetWin_1":
            _ask_for_page(hwnd)
        while found == "unreadable" and time.monotonic() < until:
            time.sleep(0.1)
            found = _focus(hwnd)
        return found

    found = front_window.within(seconds + 0.2, read)
    return "unreadable" if found is None else found


def target() -> dict[str, Any]:
    """``{window, app, selection, selection_too_long, refused}`` of the window in front.

    ``selection`` keeps its outer whitespace. A selection longer than
    ``MAX_SELECTION_CHARS`` is left out: replacing it with a rewritten part
    would lose the rest.
    """
    hwnd = _front()
    front_window.within(LOAD_SECONDS, lambda: str(win32._uia()))
    refused = refusal(hwnd, TARGET_SECONDS)
    if refused in ("no-window", "elevated", "password"):
        return {"window": hwnd, "app": "", "selection": "", "selection_too_long": False, "refused": refused}
    selected = front_window.within(TARGET_SECONDS, lambda: front_window.selected_text(hwnd)) or ""
    too_long = len(selected) > front_window.MAX_SELECTION_CHARS
    return {"window": hwnd, "app": front_window.app_name(hwnd), "selection": "" if too_long else selected,
            "selection_too_long": too_long, "refused": refused}


def _keys_released(seconds: float) -> bool:
    until = time.monotonic() + seconds
    while any(win32._user32().GetAsyncKeyState(vk) & 0x8000 for vk in _MODIFIERS):
        if time.monotonic() >= until:
            return False
        time.sleep(0.03)
    return True


def _type(text: str) -> None:
    """One line as Unicode key events in a single call, so nothing the user presses falls between them."""
    inputs = []
    for unit in struct.unpack(f"<{len(text.encode('utf-16-le')) // 2}H", text.encode("utf-16-le")):
        for flags in (0x4, 0x4 | 0x2):  # KEYEVENTF_UNICODE, and with KEYEVENTF_KEYUP
            event = _INPUT(type=1)
            event.ki.wScan, event.ki.dwFlags = unit, flags
            inputs.append(event)
    _send(inputs)


def _open_clipboard() -> bool:
    for _ in range(10):
        if win32._user32().OpenClipboard(None):
            return True
        time.sleep(0.05)
    return False


def _format_name(number: int) -> str:
    buffer = ctypes.create_unicode_buffer(256)
    win32._user32().GetClipboardFormatNameW(number, buffer, 256)
    return buffer.value


def _saved_clipboard() -> list[tuple[int, bytes]]:
    """Every format on the clipboard that is memory: text, pictures, files, a program's own data."""
    user32, kernel32 = win32._user32(), win32._STATE["kernel32"]
    if not _open_clipboard():
        raise ComputerUseError("the clipboard is held by another app")
    saved = []
    try:
        number = 0
        while number := int(user32.EnumClipboardFormats(number)):
            if number in _NOT_MEMORY or 0x200 <= number <= 0x3FF or _format_name(number) in _OLE_FORMATS:
                continue
            handle = user32.GetClipboardData(number)
            size = kernel32.GlobalSize(handle) if handle else 0
            pointer = kernel32.GlobalLock(handle) if size else None
            if pointer:
                saved.append((number, ctypes.string_at(pointer, size)))
                kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()
    return saved


def _restore_clipboard(saved: list[tuple[int, bytes]]) -> None:
    user32, kernel32 = win32._user32(), win32._STATE["kernel32"]
    if not _open_clipboard():
        return
    try:
        user32.EmptyClipboard()
        for number, data in saved:
            handle = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
            pointer = kernel32.GlobalLock(handle) if handle else None
            if not pointer:
                continue
            ctypes.memmove(pointer, data, len(data))
            kernel32.GlobalUnlock(handle)
            user32.SetClipboardData(number, handle)
    finally:
        user32.CloseClipboard()


def _paste(text: str) -> None:
    user32 = win32._user32()
    saved = _saved_clipboard()
    _set_clipboard(text.replace("\n", "\r\n"), None)
    written = user32.GetClipboardSequenceNumber()
    try:
        _send_key(0x11, False)
        try:
            _send_key(ord("V"), False)
            _send_key(ord("V"), True)
        finally:
            _send_key(0x11, True)
        time.sleep(0.5)  # the program reads the clipboard after the key arrives
    finally:
        # Something the user copied meanwhile stays.
        if user32.GetClipboardSequenceNumber() == written:
            _restore_clipboard(saved)


def insert(text: str, *, window: int = 0, selection: str = "", paste: bool = False) -> dict[str, Any]:
    """Write ``text`` at the cursor: ``{inserted, reason}``.

    ``window`` is the window the text belongs to; it is brought forward when
    another one is in front. ``selection`` is what must still be selected
    there, since the text replaces it.
    """
    from openprogram.host._platform import front

    text = text.replace("\r\n", "\n").replace("\r", "\n")

    def refused(reason: str) -> dict[str, Any]:
        return {"inserted": False, "reason": reason}

    if not text or len(text) > MAX_TEXT_CHARS:
        return refused("length")
    if not _keys_released(RELEASE_SECONDS):
        return refused("keys-held")
    with front.forward():
        if window and _front() != window:
            if not win32._user32().IsWindow(window):
                return refused("no-window")
            _Forward.restore(window)
            time.sleep(0.15)
        hwnd = _front()
        if window and hwnd != window:
            return refused("no-window")
        if reason := refusal(hwnd, FOCUS_SECONDS):
            return refused(reason)
        if selection and front_window.within(
                FOCUS_SECONDS, lambda: front_window.selected_text(hwnd)) != selection:
            return refused("selection-changed")
        if _front() != hwnd:
            return refused("no-window")
        try:
            if paste or "\n" in text:
                _paste(text)
            else:
                _type(text)
        except ComputerUseError:
            return refused("blocked")
    return {"inserted": True, "reason": ""}


__all__ = ["insert", "refusal", "target"]
