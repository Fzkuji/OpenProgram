"""Waiting for the next piece of a stream, and for what may end that wait.

A streamed reply is read through several layers: the adapter that notices a
Stop, the bound on silence, the agent loop that takes a steering message.
Each has to wait for the next event *or* something else. A task and an
``asyncio.wait`` per event did that before, and cost several turns of the
event loop for every token. Two ways here cost none when the piece is
already there:

* :func:`read_while` for a layer that ends its own read: the read runs in the
  caller's task and is cancelled when a check says so.
* :class:`Read` for a layer that must leave while the read still unwinds: the
  read is a task, started at once, that wakes its reader with its last step.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Generator
from typing import Any


class WhenWaiting:
    """``await WhenWaiting(work, before)`` is ``await work``, with ``before()``
    called once, just before the first suspension of ``work``."""

    __slots__ = ("_work", "_before")

    def __init__(self, work: Awaitable[Any], before: Callable[[], None]) -> None:
        self._work = work
        self._before = before

    def __await__(self) -> Generator[Any, Any, Any]:
        steps = self._work.__await__()
        try:
            waiting = next(steps)
        except StopIteration as done:
            return done.value
        self._before()
        while True:
            try:
                sent = yield waiting
            except GeneratorExit:
                close = getattr(steps, "close", None)
                if close is not None:
                    close()
                raise
            except BaseException as error:
                throw = getattr(steps, "throw", None)
                if throw is None:
                    raise
                try:
                    waiting = throw(error)
                except StopIteration as done:
                    return done.value
            else:
                try:
                    waiting = next(steps) if sent is None else steps.send(sent)
                except StopIteration as done:
                    return done.value


async def read_while(work: Awaitable[Any], check: Callable[[], float]) -> Any:
    """Await ``work`` in this task for as long as ``check`` allows.

    ``check()`` returns the seconds until it wants to be asked again, or
    raises what the wait has to end with; ``work`` is then cancelled and has
    ended before the error is raised. It is asked only while ``work`` waits.
    """
    loop = asyncio.get_running_loop()
    limit = asyncio.timeout(None)
    timer: asyncio.TimerHandle | None = None
    failure: Exception | None = None

    def look() -> None:
        nonlocal timer, failure
        try:
            timer = loop.call_later(max(0.0, check()), look)
        except Exception as error:
            failure, timer = error, None
            limit.reschedule(loop.time())

    try:
        async with limit:
            return await WhenWaiting(work, look)
    except TimeoutError:
        if failure is None:
            raise
        raise failure from None
    finally:
        if timer is not None:
            timer.cancel()


class Read:
    """One read in flight, run at once as far as it goes without waiting.

    The reader may leave it: :attr:`task` then belongs to whoever finishes it.
    """

    __slots__ = ("task", "_waiter")

    def __init__(self, work: Awaitable[Any]) -> None:
        self._waiter: asyncio.Future | None = None
        self.task: asyncio.Task = asyncio.Task(self._run(work), loop=asyncio.get_running_loop(), eager_start=True)

    async def _run(self, work: Awaitable[Any]) -> Any:
        try:
            return await work
        finally:
            # In the read's last step, not by a callback of the task: the
            # callback would cost every event one more turn of the loop.
            self._wake()

    def _wake(self, _ended: Any = None) -> None:
        if self._waiter is not None and not self._waiter.done():
            self._waiter.set_result(None)

    async def wait(self, timeout: float | None, *, other: asyncio.Future | None = None) -> bool:
        """Wait until the read has ended, ``other`` has or ``timeout`` is over; whether the read has."""
        if self.task.done():
            return True
        if (timeout is not None and timeout <= 0) or (other is not None and other.done()):
            await asyncio.sleep(0)
            return self.task.done()
        loop = asyncio.get_running_loop()
        self._waiter = loop.create_future()
        timer = None if timeout is None or timeout == float("inf") else loop.call_later(timeout, self._wake)
        if other is not None:
            other.add_done_callback(self._wake)
        try:
            await self._waiter
        finally:
            self._waiter = None
            if timer is not None:
                timer.cancel()
            if other is not None:
                other.remove_done_callback(self._wake)
        return self.task.done()


__all__ = ["Read", "WhenWaiting", "read_while"]
