"""Ending the tasks a mesh connection started."""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any


async def end_tasks(tasks: Iterable[asyncio.Task[Any] | None], *, timeout: float | None = None) -> None:
    """Cancel these tasks and wait until they have ended, for ``timeout`` seconds at most.

    Whoever waits here can be cancelled too, and that has to go on: awaiting
    a cancelled task and suppressing its ``CancelledError`` takes both for
    one, and the caller then runs for ever.
    """
    going = [task for task in tasks if task is not None and not task.done() and task is not asyncio.current_task()]
    for task in going:
        task.cancel()
    if going:
        await asyncio.wait(going, timeout=timeout)
    for task in going:
        if task.done() and not task.cancelled():
            task.exception()    # retrieved: the connection is closing, nobody else asks


__all__ = ["end_tasks"]
