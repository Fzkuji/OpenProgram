"""The processor time each live thread of this process has used, asked from the system.

Python reads only the current thread's. Whoever wants to know which thread
kept the process busy asks here, by ``Thread.native_id``.
"""
from __future__ import annotations

import ctypes
import os
import sys
from collections.abc import Iterable


class _ProcThreadInfo(ctypes.Structure):
    """``struct proc_threadinfo`` of <sys/proc_info.h>."""

    _fields_ = [("user", ctypes.c_uint64), ("system", ctypes.c_uint64), ("numbers", ctypes.c_int32 * 8),
                ("name", ctypes.c_char * 64)]


_PROC_PIDTHREADID64INFO = 15


def _darwin(threads: Iterable[int]) -> dict[int, float]:
    ask = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
    ask.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    info = _ProcThreadInfo()
    times = {}
    for thread in threads:
        if ask(os.getpid(), _PROC_PIDTHREADID64INFO, thread, ctypes.byref(info), ctypes.sizeof(info)) > 0:
            times[thread] = (info.user + info.system) / 1e9
    return times


def _linux(threads: Iterable[int]) -> dict[int, float]:
    tick = os.sysconf("SC_CLK_TCK")
    times = {}
    for thread in threads:
        try:
            with open(f"/proc/self/task/{thread}/stat", encoding="ascii", errors="replace") as handle:
                fields = handle.read().rsplit(")", 1)[1].split()
        except OSError:
            continue  # It has ended.
        times[thread] = (int(fields[11]) + int(fields[12])) / tick
    return times


def _windows(threads: Iterable[int]) -> dict[int, float]:
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel.OpenThread.restype = wintypes.HANDLE
    kernel.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.GetThreadTimes.argtypes = [wintypes.HANDLE, *[ctypes.POINTER(ctypes.c_uint64)] * 4]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    times = {}
    for thread in threads:
        handle = kernel.OpenThread(0x0800, False, thread)  # THREAD_QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        made, ended, system, user = (ctypes.c_uint64() for _ in range(4))
        if kernel.GetThreadTimes(handle, *(ctypes.byref(value) for value in (made, ended, system, user))):
            times[thread] = (system.value + user.value) / 1e7
        kernel.CloseHandle(handle)
    return times


def thread_times(threads: Iterable[int]) -> dict[int, float]:
    """Seconds by thread; one that has ended, or that the system does not tell of, is missing."""
    try:
        if sys.platform == "darwin":
            return _darwin(threads)
        if sys.platform.startswith("linux"):
            return _linux(threads)
        if sys.platform == "win32":
            return _windows(threads)
    except (AttributeError, OSError, ValueError):
        pass
    return {}
