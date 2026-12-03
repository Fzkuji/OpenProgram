"""Running apps on Windows, through the Win32 API: listing an executable's
processes, asking them to close, whether one still shows a window, ending
one with its tree, opening an app again.

After yetone/magpie ``internal/agent/apprestart_windows.go`` (MIT License,
Copyright (c) yetone). Processes are read from a Toolhelp snapshot, no child
process and no WMI: each one's image path, start, command line
(``NtQueryInformationProcess``'s ProcessCommandLineInformation) and, for a
packaged app, its AppUserModelID. One whose image can't be read (another
user's) is left out. Only ``running.py`` calls this, on Windows.
"""
from __future__ import annotations

import ctypes
import os
import subprocess
from ctypes import wintypes

TH32CS_SNAPPROCESS = 0x2
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_COMMAND_LINE_INFORMATION = 60
STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
#: Seconds between 1601-01-01 (FILETIME's start) and 1970-01-01.
EPOCH_DIFF = 11644473600
CREATE_NO_WINDOW = 0x08000000


class _ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260),
    ]


class _UnicodeString(ctypes.Structure):
    _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", ctypes.c_void_p)]


def _kernel32():
    return ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]


def procs(exe: str) -> list:
    """The processes named ``exe``, case aside."""
    from .running import WinProc
    if not exe:
        return []
    kernel32 = _kernel32()
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        return []
    out = []
    try:
        entry = _ProcessEntry()
        entry.dwSize = ctypes.sizeof(_ProcessEntry)
        more = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while more:
            if entry.th32ProcessID and entry.szExeFile.lower() == exe.lower():
                read = _read(kernel32, entry.th32ProcessID)
                if read is not None:
                    image, cmd, start, aumid = read
                    out.append(WinProc(entry.th32ProcessID, entry.th32ParentProcessID, image, cmd, start, aumid))
            more = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return out


def _read(kernel32, pid: int):
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        image = buf.value
        start = 0.0
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                    ctypes.byref(kernel), ctypes.byref(user)):
            ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
            start = ticks / 1e7 - EPOCH_DIFF
        aumid = ""
        getter = getattr(kernel32, "GetApplicationUserModelId", None)
        if getter is not None:
            length = wintypes.UINT(256)
            name = ctypes.create_unicode_buffer(length.value)
            if getter(handle, ctypes.byref(length), name) == 0:
                aumid = name.value
        return image, _command_line(handle), start, aumid
    finally:
        kernel32.CloseHandle(handle)


def _command_line(handle) -> str:
    """The process's command line, ``""`` when it can't be read."""
    try:
        ntdll = ctypes.WinDLL("ntdll")  # type: ignore[attr-defined]
    except OSError:
        return ""
    query = ntdll.NtQueryInformationProcess
    query.restype = ctypes.c_ulong
    needed = wintypes.ULONG(0)
    size = 4096
    for _ in range(3):
        buf = ctypes.create_string_buffer(size)
        status = query(handle, PROCESS_COMMAND_LINE_INFORMATION, buf, size, ctypes.byref(needed))
        if status == STATUS_INFO_LENGTH_MISMATCH and needed.value > size:
            size = needed.value
            continue
        if status != 0:
            return ""
        text = _UnicodeString.from_buffer(buf)
        if not text.Buffer or not text.Length:
            return ""
        return ctypes.wstring_at(text.Buffer, text.Length // 2)
    return ""


def close(pids: list[int]) -> None:
    """Ask the processes to close as their windows' close does (taskkill
    without /F posts WM_CLOSE); one with no window ignores it."""
    if not pids:
        return
    args = ["taskkill"]
    for pid in pids:
        args += ["/PID", str(pid)]
    subprocess.run(args, capture_output=True, timeout=30, creationflags=CREATE_NO_WINDOW)


def shown(pids: list[int]) -> bool:
    """Whether any of ``pids`` has a visible top-level window; True when the
    windows can't be listed. An Electron app closed to the tray hides its
    window and keeps running."""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
    except OSError:
        return True
    wanted = set(pids)
    seen = [False]
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)  # type: ignore[attr-defined]

    def visit(hwnd, _param):
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in wanted and user32.IsWindowVisible(hwnd):
            seen[0] = True
            return False
        return True

    if not user32.EnumWindows(callback_type(visit), 0) and not seen[0]:
        # a callback that stops the walk makes it return False too; any other
        # failure leaves it unknown
        return True
    return seen[0]


def end(pid: int) -> None:
    """End ``pid`` and every process under it; ``OSError`` when it wasn't."""
    done = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, text=True,
                          timeout=30, creationflags=CREATE_NO_WINDOW)
    if done.returncode != 0:
        raise OSError((done.stdout + done.stderr).strip() or f"taskkill exited {done.returncode}")


def launch(file: str, arguments: str = "") -> None:
    """Open ``file`` through the shell, as a double click does."""
    if file.lower() != "explorer.exe" and not os.path.isfile(file):
        raise FileNotFoundError(file)
    os.startfile(file, arguments=arguments) if arguments else os.startfile(file)  # type: ignore[attr-defined]
