"""A tool's blocking work, in a thread that hears when nobody waits for it any more."""
from __future__ import annotations

import asyncio
import contextvars
from typing import Any, Callable

from openprogram.host.cancellation import cancel_scope


async def run_in_thread(work: Callable[[], Any], *, timeout: float | None = None) -> Any:
    """Return ``work()``, run in a thread with the caller's context.

    Cancelling a task, or the end of its time limit, ends the wait for a
    thread and not the thread. The work is then stopped the way a script's
    ``cancel_scope`` stops what is inside it: ``check_cancelled`` raises
    there, and a wait it registered with ``on_cancel`` wakes.
    """
    given_up = asyncio.Event()
    with cancel_scope(given_up):
        context = contextvars.copy_context()

    def run() -> Any:
        from openprogram.runtime.tool_calls.resources import hold_in_worker

        with hold_in_worker():
            return work()

    running = asyncio.get_running_loop().run_in_executor(None, context.run, run)
    try:
        return await (running if timeout is None else asyncio.wait_for(running, timeout=timeout))
    finally:
        if running.cancelled():  # the wait ended, not the work
            from openprogram.runtime.execution.run_control.wakeups import set_and_fire
            set_and_fire(given_up)


__all__ = ["run_in_thread"]
