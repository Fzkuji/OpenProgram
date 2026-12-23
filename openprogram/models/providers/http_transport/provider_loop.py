"""The event loop that owns this process's connections to model providers.

A connection belongs to the event loop that opened it. A turn, a title, a
compaction and each model call of a Program run on loops of their own, so a
connection opened there ends with it, and the next request pays for another
TCP and TLS handshake. One loop on a thread of its own owns every connection
instead: the HTTP connections (``connections.py``) and the WebSockets
(``sockets.py``). They stay open between requests, whoever sends them.

What runs where:

* **This loop**: input and output only. It writes a request that is ready,
  reads what the network brings and hands it on. Nothing here parses a reply,
  builds a request or calls code of a caller, so no stream delays another.
* **The caller's loop**: everything else, the adapter and its SDK included.
  The credentials, the retry policy, the idle bound and the usage record stay
  where they are read, and a nested ``Runtime.exec`` cannot block this loop.

:class:`Inbox` joins the two.
"""
from __future__ import annotations

import asyncio
import atexit
from collections.abc import Callable, Coroutine
import contextlib
import contextvars
import logging
import os
import threading
from typing import Any, Protocol, TypeVar

from openprogram.host._platform.asyncio import install_asyncio_exception_handler

_log = logging.getLogger(__name__)

#: What ending the loop may take before the process goes on without it.
_STOP_S = 3.0
#: Bytes read ahead of a reader that does not keep up. The connection is not
#: read further until it has taken them, so the server is slowed down by TCP.
READ_AHEAD = 1 << 20


class ConnectionsClosed(ConnectionError):
    """The loop ended with this request open."""


class Inbox:
    """What the provider loop reads, for one reader on another loop.

    :meth:`put` only collects. :meth:`flush` hands everything collected on at
    once and wakes the reader if it waits, so what arrived in one read of the
    network costs the reader one wake-up. The reader may be on another loop
    each time it calls :meth:`take`.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._collected: list[Any] = []
        self._collected_size = 0
        self._ready: list[Any] = []
        self._size = 0
        self._ended = False
        self._error: BaseException | None = None
        self._waiter: tuple[asyncio.AbstractEventLoop, asyncio.Future] | None = None
        self._discards = False
        #: Set on the provider loop while it waits for the reader.
        self._room: tuple[asyncio.AbstractEventLoop, asyncio.Future] | None = None

    # -- the provider loop ------------------------------------------------------

    def put(self, item: Any, size: int) -> None:
        if self._discards:
            return
        self._collected.append(item)
        self._collected_size += size

    def flush(self) -> None:
        if self._collected:
            self._hand_on(ended=False, error=None)

    def end(self, error: BaseException | None = None) -> None:
        """Nothing more comes. A reader sees ``error`` after everything read before it."""
        if not self._ended:
            self._hand_on(ended=True, error=error)

    def _hand_on(self, *, ended: bool, error: BaseException | None) -> None:
        with self._lock:
            self._ready.extend(self._collected)
            self._size += self._collected_size
            if ended:
                self._ended, self._error = True, error
            waiter, self._waiter = self._waiter, None
        self._collected.clear()
        self._collected_size = 0
        _wake(waiter)

    def discard(self) -> None:
        """The reader has gone: keep nothing that still comes."""
        self._discards = True
        with self._lock:
            self._ready, self._size = [], 0
            room, self._room = self._room, None
        self._collected, self._collected_size = [], 0
        _wake(room)

    async def room(self) -> None:
        """Wait while the reader is more than :data:`READ_AHEAD` behind."""
        if self._size + self._collected_size <= READ_AHEAD:
            return
        self.flush()
        loop = asyncio.get_running_loop()
        while True:
            with self._lock:
                if self._size <= READ_AHEAD:
                    return
                waiting = loop.create_future()
                self._room = loop, waiting
            await waiting

    # -- the reader ---------------------------------------------------------------

    @property
    def ended(self) -> bool:
        """Whether nothing more comes and everything was taken."""
        return self._ended and not self._ready

    def give_back(self, items: list[Any]) -> None:
        """Put what :meth:`take` returned and was not used ahead of what comes next."""
        with self._lock:
            self._ready[:0] = items

    async def take(self) -> list[Any]:
        """Everything that has arrived, at least one item; an empty list at the end."""
        while True:
            with self._lock:
                if self._ready:
                    items, self._ready, self._size = self._ready, [], 0
                    room, self._room = self._room, None
                    break
                if self._ended:
                    if self._error is not None:
                        raise self._error
                    return []
                loop = asyncio.get_running_loop()
                waiting = loop.create_future()
                self._waiter = loop, waiting
            await waiting
        _wake(room)
        return items


def _wake(waiter: tuple[asyncio.AbstractEventLoop, asyncio.Future] | None) -> None:
    if waiter is not None:
        loop, future = waiter
        with contextlib.suppress(RuntimeError):  # that loop has closed, and the reader with it
            loop.call_soon_threadsafe(_arrived, future)


def _arrived(future: asyncio.Future) -> None:
    if not future.done():
        future.set_result(None)


class Part(Protocol):
    """Something that lives on the loop and ends with it."""

    async def close(self) -> None: ...


P = TypeVar("P", bound=Part)
T = TypeVar("T")


class ProviderLoop:
    """The loop, its thread, and what lives on it."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        #: The process ends. Only daemon threads can still wait for a reply,
        #: and an error in one of them now would only be printed.
        self.exiting = False
        # Reentrant: a finalizer that ends a request may run while it is held.
        self._lock = threading.RLock()
        self._ended = False
        self._parts: dict[Any, Any] = {}
        self._tasks: set[asyncio.Task] = set()
        self.thread = threading.Thread(target=self._run, name="openprogram-provider-loop", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        install_asyncio_exception_handler(self.loop)
        try:
            self.loop.run_forever()
        finally:
            self.loop.close()

    @property
    def running(self) -> bool:
        return not self._ended and self.thread.is_alive()

    def part(self, make: Callable[["ProviderLoop"], P]) -> P:
        """The one ``make(self)`` of this loop, made when first asked for."""
        with self._lock:
            if make not in self._parts:
                self._parts[make] = make(self)
            return self._parts[make]

    def soon(self, call: Callable[..., Any], *args: Any) -> None:
        """Run ``call(*args)`` on the loop, from any thread."""
        with self._lock:
            if self._ended:
                raise ConnectionsClosed("the provider loop has ended")
            self.loop.call_soon_threadsafe(call, *args, context=contextvars.Context())

    def start(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task:
        """A task on the loop, from the loop; the loop's end cancels it."""
        task = self.loop.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def call(self, work: Callable[[], Coroutine[Any, Any, T]]) -> T:
        """``await work()`` on the loop, from another one. A cancelled caller cancels it."""
        answer: asyncio.Future = asyncio.get_running_loop().create_future()
        caller = asyncio.get_running_loop()
        started: list[asyncio.Task] = []

        def finished(task: asyncio.Task) -> None:
            def tell() -> None:
                if answer.done():
                    return
                if task.cancelled():
                    answer.set_exception(ConnectionsClosed("the provider loop has ended"))
                elif (error := task.exception()) is not None:
                    answer.set_exception(error)
                else:
                    answer.set_result(task.result())

            if not task.cancelled():
                task.exception()  # retrieved, also when the caller has left
            if not self.exiting:
                with contextlib.suppress(RuntimeError):  # the caller's loop has closed
                    caller.call_soon_threadsafe(tell)

        def begin() -> None:
            task = self.start(work())
            started.append(task)
            task.add_done_callback(finished)

        self.soon(begin)
        try:
            return await answer
        except asyncio.CancelledError:
            with contextlib.suppress(ConnectionsClosed):
                self.soon(lambda: started[0].cancel())  # runs after ``begin``, which was queued first
            raise

    async def _wind_down(self) -> None:
        own = asyncio.current_task()
        for task in self._tasks:
            task.cancel()
        for part in tuple(self._parts.values()):
            try:
                async with asyncio.timeout(_STOP_S / 3):
                    await part.close()
            except Exception:
                _log.debug("closing %s failed", type(part).__name__, exc_info=True)
        left = asyncio.all_tasks() - {own}
        for task in left:
            task.cancel()
        if left:
            await asyncio.wait(left, timeout=_STOP_S / 3)
        await self.loop.shutdown_asyncgens()

    def stop(self) -> None:
        """End every request, close the connections and join the thread."""
        with self._lock:
            if self._ended:
                return
            self._ended = True

        async def last() -> None:
            try:
                await self._wind_down()
            except Exception:
                _log.debug("provider loop did not wind down cleanly", exc_info=True)
            finally:
                self.loop.stop()

        with contextlib.suppress(RuntimeError):
            self.loop.call_soon_threadsafe(lambda: self.loop.create_task(last()))
        if threading.current_thread() is not self.thread:
            self.thread.join(_STOP_S)


_lock = threading.Lock()
_current: ProviderLoop | None = None


def provider_loop() -> ProviderLoop:
    """The process's loop, started by the first request."""
    global _current
    with _lock:
        if _current is None or not _current.running:
            _current = ProviderLoop()
        return _current


def shutdown() -> None:
    """End the loop with its connections; a later request starts another."""
    global _current
    with _lock:
        ending, _current = _current, None
    if ending is not None:
        ending.stop()


def _at_exit() -> None:
    if _current is not None:
        _current.exiting = True
    shutdown()


def _forget_after_fork() -> None:
    # A child has neither the thread nor a right to the parent's connections.
    global _current, _lock
    _current, _lock = None, threading.Lock()


# The thread is a daemon: joining it before ``atexit`` runs would wait for ever.
atexit.register(_at_exit)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_after_fork)


__all__ = ["ConnectionsClosed", "Inbox", "Part", "ProviderLoop", "READ_AHEAD", "provider_loop", "shutdown"]
