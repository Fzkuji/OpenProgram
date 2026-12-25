"""Text offered on the clipboard for one paste, and whether a program took it.

Windows does not report whether a program accepted Ctrl+V. It does ask the
owner of the clipboard for a format that was announced without its data
(delayed rendering, ``WM_RENDERFORMAT``) at the moment a program reads it. So the
text is announced, the paste key is sent, and a request for the text within
the time allowed means that the program pasted; no request means that it
ignored the key.

Programs that watch the clipboard read it as soon as it changes, before the
key is sent. Such a program gets nothing and is not counted as the one that
pasted. The clipboard history and cloud clipboard of Windows are asked to
leave the text out.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import threading
import time
from typing import Callable

from ..cross_platform.base import ComputerUseError

CF_UNICODETEXT = 13
_WM_RENDERFORMAT, _WM_RENDERALLFORMATS = 0x0305, 0x0306
_MESSAGE_ONLY = -3  # HWND_MESSAGE
_CLASS = "OpenProgramPasteOffer"
#: How long programs that watch the clipboard get to read the change before the key is sent.
WATCH_SECONDS = 0.08
#: How long the program may take to finish its paste after it asked for the text.
SETTLE_SECONDS = 0.25

_LRESULT = ctypes.c_ssize_t
_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM) \
    if hasattr(ctypes, "WINFUNCTYPE") else None
_LOCK = threading.Lock()
_LIBRARIES: dict[str, object] = {}


class _WindowClass(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", ctypes.c_void_p), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HANDLE),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE), ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR)]


def _load():
    """user32 and kernel32 with the signatures used here, and the window class registered once."""
    with _LOCK:
        if "user32" in _LIBRARIES:
            return _LIBRARIES["user32"], _LIBRARIES["kernel32"]
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle, window = wintypes.HANDLE, wintypes.HWND
        user32.DefWindowProcW.argtypes = [window, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.DefWindowProcW.restype = _LRESULT
        user32.RegisterClassW.argtypes, user32.RegisterClassW.restype = [ctypes.c_void_p], wintypes.ATOM
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, window, handle, handle, ctypes.c_void_p]
        user32.CreateWindowExW.restype = window
        user32.DestroyWindow.argtypes = [window]
        user32.OpenClipboard.argtypes = [window]
        user32.SetClipboardData.argtypes, user32.SetClipboardData.restype = [wintypes.UINT, handle], handle
        user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
        user32.RegisterClipboardFormatW.restype = wintypes.UINT
        user32.GetClipboardOwner.argtypes, user32.GetClipboardOwner.restype = [], window
        user32.GetOpenClipboardWindow.argtypes, user32.GetOpenClipboardWindow.restype = [], window
        user32.GetWindowThreadProcessId.argtypes = [window, ctypes.POINTER(wintypes.DWORD)]
        user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), window, wintypes.UINT, wintypes.UINT, wintypes.UINT]
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.restype = _LRESULT
        user32.MsgWaitForMultipleObjects.argtypes = [
            wintypes.DWORD, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, wintypes.DWORD]
        kernel32.GetModuleHandleW.argtypes, kernel32.GetModuleHandleW.restype = [wintypes.LPCWSTR], handle
        kernel32.GlobalAlloc.argtypes, kernel32.GlobalAlloc.restype = [wintypes.UINT, ctypes.c_size_t], handle
        kernel32.GlobalLock.argtypes, kernel32.GlobalLock.restype = [handle], ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [handle]
        # The class keeps its procedure for the life of the process, so the callback is kept as well.
        procedure = _WNDPROC(_procedure)
        description = _WindowClass(lpfnWndProc=ctypes.cast(procedure, ctypes.c_void_p).value,
                                   hInstance=kernel32.GetModuleHandleW(None), lpszClassName=_CLASS)
        if not user32.RegisterClassW(ctypes.byref(description)):
            raise ComputerUseError("the clipboard window could not be created")
        _LIBRARIES.update(user32=user32, kernel32=kernel32, procedure=procedure)
        return user32, kernel32


#: The offer each clipboard window belongs to.
_OFFERS: dict[int, "PasteOffer"] = {}


def _procedure(window, message, wparam, lparam):
    offer = _OFFERS.get(int(window or 0))
    if offer is not None and message == _WM_RENDERFORMAT and wparam == CF_UNICODETEXT:
        offer._requested()
        return 0
    if message == _WM_RENDERALLFORMATS:
        return 0  # the offer ends with its window: nothing of it stays on the clipboard
    return _LIBRARIES["user32"].DefWindowProcW(window, message, wparam, lparam)


class PasteOffer:
    """``with PasteOffer(text) as offer``: press the paste key, then ask :meth:`taken`.

    Everything runs on one thread, which owns the window that Windows asks for
    the text. ``owned`` says at the end whether the clipboard still holds the
    offer; something the user copied meanwhile ends that.
    """

    def __init__(self, text: str) -> None:
        self._data = text.encode("utf-16-le") + b"\x00\x00"
        self._window = 0
        self._key_sent = False
        self._watchers: set[int] = set()
        self._given = False

    def __enter__(self) -> "PasteOffer":
        user32, kernel32 = _load()
        self._window = int(user32.CreateWindowExW(
            0, _CLASS, None, 0, 0, 0, 0, 0, wintypes.HWND(_MESSAGE_ONLY), None, kernel32.GetModuleHandleW(None), None) or 0)
        if not self._window:
            raise ComputerUseError("the clipboard window could not be created")
        _OFFERS[self._window] = self
        try:
            self._announce()
        except BaseException:
            self.__exit__()
            raise
        self._pump(WATCH_SECONDS, lambda: False)
        return self

    def __exit__(self, *_exc) -> None:
        _OFFERS.pop(self._window, None)
        _load()[0].DestroyWindow(self._window)

    def _announce(self) -> None:
        user32, _ = _load()
        for _ in range(10):
            if user32.OpenClipboard(self._window):
                break
            time.sleep(0.05)
        else:
            raise ComputerUseError("the clipboard is held by another app")
        try:
            user32.EmptyClipboard()
            for name in ("ExcludeClipboardContentFromMonitorProcessing", "CanIncludeInClipboardHistory",
                         "CanUploadToCloudClipboard"):
                self._put(user32.RegisterClipboardFormatW(name), b"\x00\x00\x00\x00")
            user32.SetClipboardData(CF_UNICODETEXT, None)
        finally:
            user32.CloseClipboard()

    @staticmethod
    def _put(number: int, data: bytes) -> bool:
        user32, kernel32 = _load()
        memory = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        pointer = kernel32.GlobalLock(memory) if memory else None
        if not pointer:
            return False
        ctypes.memmove(pointer, data, len(data))
        kernel32.GlobalUnlock(memory)
        return bool(user32.SetClipboardData(number, memory))

    def _requested(self) -> None:
        """A program reads the text. The clipboard is open for it, so it is not opened here."""
        user32, _ = _load()
        reader, process = user32.GetOpenClipboardWindow(), wintypes.DWORD()
        if reader:
            user32.GetWindowThreadProcessId(reader, ctypes.byref(process))
        if not self._key_sent:
            if process.value:
                self._watchers.add(process.value)
            return
        if process.value in self._watchers:
            return
        self._given = self._put(CF_UNICODETEXT, self._data)

    def _pump(self, seconds: float, done: Callable[[], bool]) -> None:
        user32, _ = _load()
        until = time.monotonic() + seconds
        message = wintypes.MSG()
        while not done():
            left = until - time.monotonic()
            if left <= 0:
                return
            user32.MsgWaitForMultipleObjects(0, None, False, max(1, int(left * 1000)), 0x04FF)  # QS_ALLINPUT
            while user32.PeekMessageW(ctypes.byref(message), self._window, 0, 0, 1):  # PM_REMOVE
                user32.DispatchMessageW(ctypes.byref(message))

    def taken(self, press: Callable[[], None], seconds: float) -> bool:
        """Send the paste key with ``press`` and wait up to ``seconds`` for a program to read the text."""
        self._key_sent = True
        press()
        self._pump(seconds, lambda: self._given)
        if self._given:
            self._pump(SETTLE_SECONDS, lambda: False)
        return self._given

    @property
    def owned(self) -> bool:
        return int(_load()[0].GetClipboardOwner() or 0) == self._window


__all__ = ["PasteOffer"]
