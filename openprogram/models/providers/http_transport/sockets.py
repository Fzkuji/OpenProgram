"""WebSockets to model providers, open between the turns of a conversation.

They live on the provider loop like the HTTP connections (``connections.py``),
so a conversation's socket outlives the turn that opened it and its next turn
goes as only what is new. A socket is read all the time: one the server closes
between two turns is noticed then, not when a turn is written to it.
"""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
import contextlib
import logging
import ssl
import threading
import time
from typing import Any
import weakref

from ..streams.waiting import WhenWaiting
from .accounts import AccountWatch
from .link import Link, socket_options
from .provider_loop import ConnectionsClosed, Inbox, ProviderLoop, provider_loop

_log = logging.getLogger(__name__)


class Socket:
    """One WebSocket, used from any loop by one turn at a time."""

    def __init__(self, owner: ProviderLoop, connection: Any, *, proxied: bool) -> None:
        self._owner = owner
        self._connection = connection
        self._inbox = Inbox()
        self._frames: deque[Any] = deque()
        self._reader = owner.start(_read(connection, self._inbox))
        self.link = Link.of(connection.transport.get_extra_info("socket"), proxied=proxied)
        #: Called on the provider loop once nothing more comes.
        self.on_end: Callable[[], None] | None = None
        self._reader.add_done_callback(_told(weakref.ref(self)))
        # A turn that was abandoned with its loop leaves no socket open.
        weakref.finalize(self, _give_up, owner, connection).atexit = False

    @property
    def response(self) -> Any:
        """The server's answer to the handshake."""
        return self._connection.response

    @property
    def dialled(self) -> Any:
        """The connection as its ``create_connection`` class left it."""
        return self._connection

    @property
    def close_code(self) -> int | None:
        """The code it was closed with; None while it is open."""
        return self._connection.close_code

    async def send(self, message: str) -> None:
        await self._owner.call(lambda: self._connection.send(message))

    async def recv(self) -> Any:
        """The next frame; the connection's own error once it is closed."""
        if not self._frames:
            self._frames.extend(await self._inbox.take())
            if not self._frames:
                raise ConnectionsClosed("the WebSocket has ended")
        return self._frames.popleft()

    async def close(self) -> None:
        """Close it and wait for the server's answer."""
        with contextlib.suppress(ConnectionsClosed):
            await self._owner.call(lambda: _close(self._connection))

    def close_soon(self) -> None:
        """Send the close now and do not wait for the answer. From any thread."""
        _give_up(self._owner, self._connection)


async def _read(connection: Any, inbox: Inbox) -> None:
    error: BaseException | None = None
    try:
        while True:
            frame = await WhenWaiting(connection.recv(), inbox.flush)
            inbox.put(frame, len(frame))
            await inbox.room()
    except asyncio.CancelledError:
        error = ConnectionsClosed("the WebSocket was ended with the process's connections")
    except Exception as failure:
        error = failure
    finally:
        inbox.end(error)


def _told(socket: "weakref.ref[Socket]") -> Callable[[asyncio.Task], None]:
    def ended(_task: asyncio.Task) -> None:
        kept = socket()
        if kept is not None and kept.on_end is not None:
            kept.on_end()

    return ended


async def _close(connection: Any) -> None:
    try:
        await connection.close()
    except Exception:
        _log.debug("closing a WebSocket failed", exc_info=True)


def _give_up(owner: ProviderLoop, connection: Any) -> None:
    if connection.close_code is None:
        with contextlib.suppress(ConnectionsClosed):
            owner.soon(lambda: owner.start(_close(connection)))


async def open_socket(dial: Callable[[], Awaitable[Any]], *, proxied: bool) -> Socket:
    """The socket of the connection ``dial()`` makes, on the provider loop."""
    owner = provider_loop()

    async def make() -> Socket:
        connection = await dial()
        raw = connection.transport.get_extra_info("socket")
        for option in socket_options():
            with contextlib.suppress(OSError, AttributeError):  # refused by this system: its default stays
                raw.setsockopt(*option)
        return Socket(owner, connection, proxied=proxied)

    return await owner.call(make)


async def tls_options(url: str) -> dict[str, Any]:
    """``connect`` options with the certificates to trust already read.

    ``connect`` would read them on the provider loop, which takes 10 to 30 ms
    in which no other stream is served.
    """
    return {"ssl": await asyncio.to_thread(ssl.create_default_context)} if url.startswith("wss:") else {}


def compression() -> dict[str, Any]:
    """``connect`` options for a message compressed in little time.

    A whole conversation is one message of megabytes, and every other stream
    waits while it is compressed. The fastest level takes 10 ms per MB and
    leaves 34 % of a conversation's size, the default one 35 ms and 28 %.
    """
    from websockets.extensions.permessage_deflate import ClientPerMessageDeflateFactory

    return {"compression": None, "extensions": [
        ClientPerMessageDeflateFactory(client_max_window_bits=True, compress_settings={"memLevel": 5, "level": 1})]}


class SocketPool:
    """The sockets kept for conversations, by key.

    A kept entry has ``connection`` (a :class:`Socket`), ``key``, ``opened``,
    ``used`` and ``account`` (:func:`accounts.account_of`).
    """

    def __init__(self, owner: ProviderLoop, *, idle_s: float, age_s: float, maximum: int) -> None:
        self._owner = owner
        self._idle_s, self._age_s, self._maximum = idle_s, age_s, maximum
        self._kept: dict[str, Any] = {}
        self._lock = threading.RLock()
        self._sweep: asyncio.TimerHandle | None = None
        owner.part(AccountWatch).add(self)

    def _over(self, entry: Any, now: float) -> bool:
        return now - entry.used >= self._idle_s or now - entry.opened >= self._age_s

    def take(self, key: str) -> Any:
        """The conversation's socket if it can still carry a turn; None otherwise."""
        with self._lock:
            entry = self._kept.pop(key, None) if key else None
        if entry is None:
            return None
        socket = entry.connection
        if socket.close_code is not None or self._over(entry, time.monotonic()) or socket.link.broken():
            socket.close_soon()
            return None
        return entry

    def put(self, entry: Any) -> None:
        """Keep ``entry`` after a turn that ended well."""
        now = time.monotonic()
        socket = entry.connection
        if not entry.key or now - entry.opened >= self._age_s:
            socket.close_soon()
            return
        entry.used = now
        socket.link = socket.link.confirmed()
        socket.on_end = lambda: self._forget(entry)
        with self._lock:
            leaving = [self._kept.pop(entry.key, None)]
            self._kept[entry.key] = entry
            while len(self._kept) > self._maximum:
                leaving.append(self._kept.pop(min(self._kept, key=lambda key: self._kept[key].used)))
        for left in leaving:
            if left is not None and left is not entry:
                left.connection.close_soon()
        if socket.close_code is not None:
            self._forget(entry)  # it ended before ``on_end`` was set
        with contextlib.suppress(ConnectionsClosed):
            self._owner.soon(self._tidy)

    def _forget(self, entry: Any) -> None:
        with self._lock:
            if self._kept.get(entry.key) is entry:
                del self._kept[entry.key]

    def _tidy(self) -> None:
        """Close what is over and look again when the next one is."""
        if self._sweep is not None:
            self._sweep.cancel()
            self._sweep = None
        now = time.monotonic()
        with self._lock:
            over = [self._kept.pop(key) for key, entry in tuple(self._kept.items())
                    if self._over(entry, now) or entry.connection.link.broken()]
            due = [min(entry.used + self._idle_s, entry.opened + self._age_s) for entry in self._kept.values()]
        for entry in over:
            entry.connection.close_soon()
        if due:
            self._sweep = self._owner.loop.call_at(min(due) + 0.01, self._tidy)

    def keep_accounts(self, stored: frozenset[str]) -> None:
        """Close the sockets whose account has none of the ``stored`` credentials."""
        with self._lock:
            gone = [self._kept.pop(key) for key, entry in tuple(self._kept.items())
                    if entry.account and not entry.account & stored]
        for entry in gone:
            entry.connection.close_soon()

    async def close(self) -> None:
        """Close every kept socket and wait for it. On the provider loop."""
        if self._sweep is not None:
            self._sweep.cancel()
            self._sweep = None
        with self._lock:
            kept = list(self._kept.values())
            self._kept.clear()
        await asyncio.gather(*(_close(entry.connection.dialled) for entry in kept))


__all__ = ["Socket", "SocketPool", "compression", "open_socket", "tls_options"]
