"""How long the computer has been suspended, on every system."""
from __future__ import annotations

import sys
import time


def suspended_s() -> float:
    """Seconds the computer has slept since it started; only differences mean something.

    ``time.monotonic()`` stands still during sleep on macOS and Linux, so a
    limit measured with it does not see that hours have passed. Two clocks
    that differ in nothing but sleep tell it.
    """
    if sys.platform == "darwin":
        return time.clock_gettime(time.CLOCK_MONOTONIC_RAW) - time.clock_gettime(time.CLOCK_UPTIME_RAW)
    if sys.platform == "win32":
        import ctypes

        biased, unbiased = ctypes.c_ulonglong(), ctypes.c_ulonglong()
        try:
            ctypes.WinDLL("api-ms-win-core-realtime-l1-1-1").QueryInterruptTimePrecise(ctypes.byref(biased))
            ctypes.WinDLL("kernel32").QueryUnbiasedInterruptTime(ctypes.byref(unbiased))
        except (OSError, AttributeError):  # Windows before 10
            return 0.0
        return (biased.value - unbiased.value) / 1e7
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME) - time.clock_gettime(time.CLOCK_MONOTONIC)
    return 0.0


__all__ = ["suspended_s"]
