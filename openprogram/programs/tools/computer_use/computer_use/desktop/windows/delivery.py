"""Whether input reaches a window: the privilege of its process, and what Windows answers when input is sent."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import os
import threading
from typing import Callable, Iterator

from ..cross_platform.base import ComputerUseError, NotDispatched
from . import win32

HIGHER_PRIVILEGE = ("{label} runs with higher privileges than OpenProgram (as administrator). Windows drops input "
                    "sent to it without reporting an error, so nothing was sent. Ask the user to do this step.")
_ACCESS_DENIED = 5
_INVALID_WINDOW_HANDLE = 1400
_THREAD = threading.local()


class InputStopped(ComputerUseError):
    """The user stopped the input before all of it was sent."""


@contextmanager
def until(stopped: Callable[[], bool]) -> Iterator[None]:
    """Ask ``stopped`` before each press this thread sends in the block; the first True ends the input.

    What releases a key or a button is sent in any case, so nothing stays pressed.
    """
    before, _THREAD.stopped = getattr(_THREAD, "stopped", None), stopped
    try:
        yield
    finally:
        _THREAD.stopped = before


def check_stopped() -> None:
    stopped = getattr(_THREAD, "stopped", None)
    if stopped is not None and stopped():
        raise InputStopped("stopped")


def integrity(pid: int) -> int | None:
    """The mandatory integrity level of a process (0x2000 medium, 0x3000 high); None when it cannot be read."""
    from ctypes import wintypes
    win32._user32()
    kernel32, advapi32 = win32._STATE["kernel32"], win32._STATE["advapi32"]
    process = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return None
    token = ctypes.c_void_p()
    try:
        if not advapi32.OpenProcessToken(process, 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
            return None
        try:
            size = wintypes.DWORD()
            advapi32.GetTokenInformation(token, 25, None, 0, ctypes.byref(size))  # TokenIntegrityLevel
            if not size.value:
                return None
            buffer = ctypes.create_string_buffer(size.value)
            if not advapi32.GetTokenInformation(token, 25, buffer, size, ctypes.byref(size)):
                return None
            sid = ctypes.c_void_p.from_buffer(buffer).value  # TOKEN_MANDATORY_LABEL.Label.Sid
            count = ctypes.c_ubyte.from_address(advapi32.GetSidSubAuthorityCount(sid)).value
            return int(wintypes.DWORD.from_address(advapi32.GetSidSubAuthority(sid, count - 1)).value)
        finally:
            kernel32.CloseHandle(token)
    finally:
        kernel32.CloseHandle(process)


def refuse_higher_privilege(pid: int, label: str, read: Callable[[int], int | None] = integrity) -> None:
    """Refuse input to a process with higher integrity than this one: Windows would drop it silently."""
    if not pid or pid == os.getpid():
        return
    mine, theirs = read(os.getpid()), read(pid)
    # A token this process cannot read belongs to an elevated or protected process.
    if theirs is None or (mine is not None and theirs > mine):
        raise NotDispatched(HIGHER_PRIVILEGE.format(label=label))


def post(hwnd: int, message: int, wparam: int, lparam: int, *, release: bool = False) -> None:
    """``PostMessageW``, with an error when Windows does not take the message.

    ``release`` marks the message that ends a press the window already took. A
    window that closed on the press, as a dialog does on Return, needs none.
    """
    if not release:
        check_stopped()
    if win32._user32().PostMessageW(hwnd, message, wparam, lparam):
        return
    code = ctypes.get_last_error()
    if code == _ACCESS_DENIED:
        raise NotDispatched(HIGHER_PRIVILEGE.format(label="This window"))
    if release and code == _INVALID_WINDOW_HANDLE:
        return
    raise ComputerUseError(f"Windows did not deliver the input to the window (error {code}); it may have closed. "
                           "Call get_state.")


def check_accepted(sent: int, total: int) -> None:
    """Raise when ``SendInput`` took fewer events than it was given."""
    if sent != total:
        raise ComputerUseError(f"Windows accepted {sent} of {total} input events (another program or a "
                               "secure desktop blocks input)")


__all__ = ["HIGHER_PRIVILEGE", "InputStopped", "check_accepted", "check_stopped", "integrity", "post",
           "refuse_higher_privilege", "until"]
