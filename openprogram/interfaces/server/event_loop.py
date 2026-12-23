"""The Worker's event loop keeps the interpreter between its steps.

asyncio asks the operating system for new events before every round of
callbacks, also when callbacks are ready and it does not mean to wait. That
system call releases the interpreter lock, and beside a busy thread the loop
gets it back only after a switch interval, so a coroutine of 40 steps waits 40
times. The selector here leaves out such a question when it asked less than
:data:`POLL_SECONDS` ago.

What this can delay is input from outside, by at most that long while callbacks
keep arriving. A callback handed over by another thread is in the loop's own
queue before the loop is woken, so it is not delayed; a wait for events is
never left out.
"""
from __future__ import annotations

import asyncio
import selectors
import sys
from time import perf_counter
from typing import Any

from openprogram.host._platform import background_passes

#: Between two questions for events that would not wait.
POLL_SECONDS = 0.001


class PacedSelector(selectors.DefaultSelector):  # type: ignore[valid-type,misc]
    """The platform's selector, asked for what is ready at most once a millisecond."""

    _asked = float("-inf")

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        # perf_counter, because monotonic moves in steps of 16 ms on Windows
        # before Python 3.13.
        if timeout is not None and timeout <= 0 and perf_counter() - self._asked < POLL_SECONDS:
            return []
        events = super().select(timeout)
        self._asked = perf_counter()
        return events


def _proactor() -> Any:
    """The same rule for Windows' completion port."""

    class PacedProactor(asyncio.IocpProactor):  # type: ignore[name-defined,misc]
        _asked = float("-inf")

        def select(self, timeout: float | None = None) -> list[Any]:
            # Completions already collected are handed over at once.
            if (timeout is not None and timeout <= 0 and not self._results
                    and perf_counter() - self._asked < POLL_SECONDS):
                return []
            events = super().select(timeout)
            self._asked = perf_counter()
            return events

    return PacedProactor()


def new_event_loop() -> asyncio.AbstractEventLoop:
    """The platform's usual event loop, with the selector above."""
    loop: asyncio.AbstractEventLoop
    if sys.platform == "win32":
        loop = asyncio.ProactorEventLoop(_proactor())
    else:
        loop = asyncio.SelectorEventLoop(PacedSelector())
    # What a background loop does in ``asyncio.to_thread`` counts as its own.
    loop.set_default_executor(background_passes.Executor(thread_name_prefix="asyncio"))
    return loop


__all__ = ["POLL_SECONDS", "PacedSelector", "new_event_loop"]
