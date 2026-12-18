"""Ask Windows for a one-millisecond timer while the Worker runs.

A timed wait on Windows ends on a tick of the system timer, 15.6 ms apart
unless a process asks for a finer one. Python's threads hand the
interpreter over with such a wait: a thread that wants it waits 5 ms and
then asks the running thread to let go. On a 15.6 ms timer that wait takes
up to three times as long, so while one thread computes (reading a long
conversation), every other thread's step (a reply on the event loop, one
file read) waits up to 15.6 ms for its turn instead of 5.

``timeBeginPeriod(1)`` applies to this process's own waits (Windows 10
version 2004 and later) and is undone when the process ends. Other systems
have no such timer and are left alone.
"""
from __future__ import annotations

import ctypes
import logging
import sys
from typing import Any

_log = logging.getLogger(__name__)
PERIOD_MS = 1


def use_fine_timer(platform: str | None = None, winmm: Any = None) -> bool:
    """Ask for the fine timer; whether this process now has it."""
    if (sys.platform if platform is None else platform) != "win32":
        return False
    try:
        if winmm is None:
            winmm = ctypes.WinDLL("winmm")  # type: ignore[attr-defined]
        return winmm.timeBeginPeriod(PERIOD_MS) == 0  # TIMERR_NOERROR
    except Exception:  # noqa: BLE001 - the Worker runs on the coarse timer as before
        _log.debug("the fine system timer was not granted", exc_info=True)
        return False
