"""The HTTP connections to model providers, all on the provider loop.

One owner for the whole process: a connection stays open between requests
whoever sends them, a turn, a tool step, a title or a Program. The managed
transport (``host.security.safe_http``) checks a request and prepares it on
its caller's loop; :meth:`Connections.send` writes it and reads the reply
here.

**Which connection.** Requests share connections when the server, the account
(the credentials the request carries) and the way there (proxy, TLS and
socket settings) are the same. When the way changes, the connections of the
old one are not used again; replies being read on them end normally.

**When one is closed.** Unused for :data:`IDLE_S`, or for less when the server
says so (``Keep-Alive: timeout``); more than :data:`IDLE_PER_HOST` unused at one
host; its credential removed or replaced in the credential store. Before a
kept connection carries a request it is checked: not closed by the server, the
computer has not slept, the network is the one it was opened on
(``link.py``). A request is therefore written to a new connection rather than
to a dead one, and nothing here sends a request a second time.

**A reply** is read to its end by its own task, so its connection serves the
next request at once although SDKs stop reading at the last event. A reader
that leaves earlier gets :data:`FINISH_S` for that; then the connection is
closed, which is how the server learns that the request was cancelled.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Coroutine, Iterable
import contextlib
import time
from typing import Any
import weakref

import anyio
import httpcore
import httpx

from openprogram.host.security.safe_http import (
    MAX_CONNECTIONS_PER_HOST,
    ConnectionRoute,
    OutboundHeaders,
    _map_httpcore_exceptions,
)

from ..streams.waiting import WhenWaiting
from .accounts import AccountWatch, account_of
from .link import Link, socket_options
from .provider_loop import ConnectionsClosed, Inbox, ProviderLoop, provider_loop

#: An unused connection is closed after this long. A person who reads an
#: answer and writes the next message finds it open.
IDLE_S = 300.0
#: Unused connections kept at one host, over all accounts.
IDLE_PER_HOST = 8
#: What the end of a body is waited for after its reader has left. It comes
#: with the last event, so this is spent only on a reply that is cut short.
FINISH_S = 0.1
#: A name is resolved again for a new connection when its answer is older.
FRESH_S = 5.0
#: The check of an unused connection counts for this long.
_CHECKED_S = 0.5


class _Stream(httpcore.AsyncNetworkStream):
    """One connection's bytes, and what is known of the connection while no request uses it."""

    def __init__(self, stream: httpcore.AsyncNetworkStream, place: "_Place", link: Link) -> None:
        self._stream = stream
        self._place = place
        self.link = link
        self.idle_s = IDLE_S
        #: When it became unused; None while a request is on it.
        self.unused_since: float | None = None
        self.checked = 0.0
        self.inbox: Inbox | None = None
        self.writes = 0
        self.closed = False
        place.streams.add(self)

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        work = self._stream.read(max_bytes, timeout)
        if self.inbox is None:
            return await work
        # What was read so far goes to the reader before this waits for more.
        return await WhenWaiting(work, self.inbox.flush)

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if self.unused_since is not None and self.unusable():
            # Given up after the pool chose it for this request. Nothing of
            # the request is written yet, and the pool takes another.
            raise httpcore.ConnectionNotAvailable()
        self.unused_since = None
        self.writes += 1
        await self._stream.write(buffer, timeout)

    async def aclose(self) -> None:
        self.closed = True
        self._place.streams.discard(self)
        await self._stream.aclose()

    async def start_tls(self, ssl_context: Any, server_hostname: str | None = None,
                        timeout: float | None = None) -> httpcore.AsyncNetworkStream:
        self._place.streams.discard(self)
        try:
            inner = await self._stream.start_tls(ssl_context, server_hostname, timeout)
        except BaseException:
            # httpcore closes it for an error, not for a cancellation.
            with anyio.CancelScope(shield=True):
                await _closing(self)
            raise
        return _Stream(inner, self._place, self.link)

    def get_extra_info(self, info: str) -> Any:
        # The pool asks this of an unused connection before it gives it a
        # request: data on it can only be the server's end of it.
        if info == "is_readable" and self.unusable():
            return True
        return self._stream.get_extra_info(info)

    def rest(self, headers: OutboundHeaders) -> None:
        """The reply was read to its end."""
        self.inbox = None
        self.link = self.link.confirmed()
        for name, value in headers:
            if name.lower() == b"keep-alive":
                for part in value.split(b","):
                    key, _, seconds = part.strip().partition(b"=")
                    if key.lower() == b"timeout" and seconds.isdigit():
                        self.idle_s = min(IDLE_S, max(0.0, int(seconds) - 1.0))
        self.unused_since = self.checked = time.monotonic()

    def unusable(self) -> bool:
        """Whether an unused connection must not carry another request."""
        if self.closed or self._place.retired:
            return True
        now = time.monotonic()
        if self.unused_since is None:
            return False
        if now - self.unused_since > self.idle_s:
            return True
        if now - self.checked > _CHECKED_S:
            if self.link.broken():
                return True
            self.checked = now
        return False


class _Backend(httpcore.AsyncNetworkBackend):
    """Opens the connections of one place, at the addresses its name has now."""

    def __init__(self, place: "_Place") -> None:
        self._place = place

    async def connect_tcp(self, host: str, port: int, timeout: float | None = None,
                          local_address: str | None = None, socket_options: Any = None) -> httpcore.AsyncNetworkStream:
        place = self._place
        began = time.monotonic()
        if began - place.resolved > FRESH_S:
            # A kept connection was expected and is gone.
            route = await asyncio.to_thread(place.route.again)
            place.take_route(route)
        route = place.route
        network = route.network(route.first_hop)
        addresses = max(1, len(route.first_hop.resolved_ips))
        for left in range(addresses, 0, -1):
            # Each address gets its share, so a dead one leaves time for the next.
            share = None if timeout is None else max(0.001, (timeout - (time.monotonic() - began)) / left)
            try:
                stream = await self._connected(network.connect_tcp(
                    host, port, share, local_address, socket_options or place.socket_options))
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                if left == 1:
                    raise
                continue
            return _Stream(stream, place, Link.of(stream.get_extra_info("socket"), proxied=route.proxied))
        raise httpcore.ConnectError("no address to connect to")

    async def _connected(self, connecting: Coroutine[Any, Any, httpcore.AsyncNetworkStream]) -> httpcore.AsyncNetworkStream:
        # A cancellation that meets the moment the connection is there would
        # lose it open. It is made to its end and closed then.
        making = self._place.loop.start(connecting)
        try:
            return await asyncio.shield(making)
        except asyncio.CancelledError:
            making.add_done_callback(self._not_wanted)
            raise

    def _not_wanted(self, making: asyncio.Task) -> None:
        if not making.cancelled() and making.exception() is None:
            self._place.loop.start(_closing(making.result()))

    async def connect_unix_socket(self, path: str, timeout: float | None = None,
                                  socket_options: Any = None) -> httpcore.AsyncNetworkStream:
        raise httpcore.UnsupportedProtocol("a provider is reached over TCP")

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class _Place:
    """The connections to one server for one account."""

    def __init__(self, route: ConnectionRoute, loop: ProviderLoop) -> None:
        self.loop = loop
        self.streams: set[_Stream] = set()
        self.running: set[asyncio.Task] = set()
        #: Replies whose reader has left and whose end is still being read.
        self.ending: set[asyncio.Task] = set()
        self.retired = False
        #: When the names of ``route`` were resolved. Not for the first
        #: request when it counted on a connection of a place that is gone.
        self.resolved = float("-inf")
        self.socket_options = socket_options()
        self.take_route(route)
        self.pool = route.build(_Backend(self))

    def take_route(self, route: ConnectionRoute) -> None:
        self.route = route
        if route.fresh:
            self.resolved = time.monotonic()

    def unused(self) -> list[_Stream]:
        return [stream for stream in self.streams if stream.unused_since is not None]


class _Exchange:
    """One request and its reply, on the loop."""

    def __init__(self, owner: "Connections") -> None:
        self.owner = owner
        self.inbox = Inbox()
        self.task: asyncio.Task | None = None
        #: Ends the request. httpcore shields what it does to close or give
        #: back a connection from a scope, not from ``Task.cancel()``, which
        #: could leave a connection open that nobody uses again.
        self.scope: anyio.CancelScope | None = None
        self.place: _Place | None = None
        self.answered = False
        self.left = False

    def leave(self) -> None:
        """The reader has gone. From any thread."""
        if not self.left and not self.inbox.ended:
            self.left = True
            with contextlib.suppress(ConnectionsClosed):
                self.owner.loop.soon(self._finish)

    def _finish(self) -> None:
        task, scope, place = self.task, self.scope, self.place
        if task is None or task.done():
            return
        if scope is None or place is None:
            task.cancel()  # it has not begun
            return
        if not self.answered:
            scope.cancel()
            return
        place.ending.add(task)
        task.add_done_callback(place.ending.discard)
        self.owner.loop.loop.call_later(FINISH_S, scope.cancel)
        self.inbox.discard()


class Reply(httpx.AsyncByteStream):
    """A reply's body on its caller's loop."""

    def __init__(self, exchange: _Exchange, status: int, headers: OutboundHeaders, extensions: dict) -> None:
        self.status = status
        self.headers = headers
        self.extensions = extensions
        self._inbox = exchange.inbox
        self._leave = exchange.leave
        # A reader whose loop ended without closing leaves no request behind.
        weakref.finalize(self, exchange.leave).atexit = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            with _map_httpcore_exceptions():
                while chunks := await self._inbox.take():
                    yield b"".join(chunks)
        finally:
            self._leave()

    async def aclose(self) -> None:
        self._leave()


class Connections:
    """Every HTTP connection to a provider of this process."""

    def __init__(self, loop: ProviderLoop) -> None:
        self.loop = loop
        self._places: dict[tuple[str, frozenset[str]], _Place] = {}
        # Retired places no longer accept requests, but their running set
        # still counts both the requests in flight and those waiting for a slot.
        self._retiring: set[_Place] = set()
        self._slots: dict[str, asyncio.Semaphore] = {}
        self._sweep: asyncio.TimerHandle | None = None
        loop.part(AccountWatch).add(self)

    # -- from the caller's thread ---------------------------------------------------

    def known(self, origin: str, way: Any, headers: OutboundHeaders) -> Any:
        """The addresses a kept connection for this request was opened with; None without one.

        A request that goes out on an open connection needs no name resolution.
        """
        place = self._places.get((origin, account_of(headers)))
        if place is None or place.route.way != way:
            return None
        if not any(stream.unused_since is not None and not stream.closed for stream in tuple(place.streams)):
            return None
        return place.route.answers

    async def send(self, route: ConnectionRoute, *, method: str, url: str, headers: OutboundHeaders,
                   content: bytes, extensions: dict[str, Any], on_new: bool = False) -> Reply:
        """Send one request and return its reply once the head of it is there.

        ``on_new``: on a connection opened for it, not on a kept one.
        """
        exchange = _Exchange(self)
        request = httpcore.Request(method=method, url=url, headers=headers, content=content, extensions=extensions)

        def begin() -> None:
            exchange.task = self.loop.start(self._carry(exchange, route, request, on_new))

        self.loop.soon(begin)
        try:
            head = await exchange.inbox.take()
        except BaseException:
            exchange.leave()
            raise
        response = head.pop(0)
        if head:
            exchange.inbox.give_back(head)
        return Reply(exchange, response.status, response.headers, dict(response.extensions))

    # -- on the loop -------------------------------------------------------------------

    def _place(self, route: ConnectionRoute, headers: OutboundHeaders) -> _Place:
        key = (route.origin, account_of(headers))
        place = self._places.get(key)
        if place is not None and place.route.way != route.way:
            self._retire(key)
            place = None
        if place is None:
            place = self._places[key] = _Place(route, self.loop)
        else:
            place.take_route(route)
        return place

    def _retire(self, key: tuple[str, frozenset[str]]) -> None:
        place = self._places.pop(key)
        place.retired = True
        if place.running:
            self._retiring.add(place)
        self._close(place.unused())

    async def _carry(self, exchange: _Exchange, route: ConnectionRoute, request: httpcore.Request,
                     on_new: bool) -> None:
        inbox, task = exchange.inbox, asyncio.current_task()
        assert task is not None
        error: BaseException | None = httpcore.NetworkError("the request was ended with its connection")
        try:
            with anyio.CancelScope() as exchange.scope:
                place = exchange.place = self._place(route, request.headers)
                place.running.add(task)
                async with self._slot(route.origin, request):
                    await self._exchange(exchange, place, request, on_new)
                error = None
        except asyncio.CancelledError:
            pass  # the loop ends
        except BaseException as failure:
            error = failure
        finally:
            if exchange.place is not None:
                exchange.place.running.discard(task)
                if not exchange.place.running:
                    self._retiring.discard(exchange.place)
            self._tidy()
            if not self.loop.exiting:
                inbox.end(error)

    async def _exchange(self, exchange: _Exchange, place: _Place, request: httpcore.Request, on_new: bool) -> None:
        """Write the request and read its reply to the end."""
        inbox = exchange.inbox
        if on_new:
            self._close(place.unused())
        elif place.ending and not place.unused():
            # The connection of a reply that is just ending is there in a moment.
            await asyncio.wait(set(place.ending), timeout=FINISH_S, return_when=asyncio.FIRST_COMPLETED)
        response = await place.pool.handle_async_request(request)
        stream = response.extensions.get("network_stream")
        exchange.answered = True
        inbox.put(response, 0)
        written = 0
        if isinstance(stream, _Stream):
            stream.inbox, written = inbox, stream.writes
        try:
            async for chunk in response.stream:  # type: ignore[union-attr]
                inbox.put(chunk, len(chunk))
                await inbox.room()
        finally:
            await response.stream.aclose()  # type: ignore[union-attr]
        # Given back, it may be another request's already.
        if isinstance(stream, _Stream) and not stream.closed and stream.writes == written:
            stream.rest(response.headers)

    @contextlib.asynccontextmanager
    async def _slot(self, origin: str, request: httpcore.Request) -> AsyncIterator[None]:
        """One of the host's requests at a time, over all accounts."""
        slots = self._slots.setdefault(origin, asyncio.Semaphore(MAX_CONNECTIONS_PER_HOST))
        try:
            async with asyncio.timeout((request.extensions.get("timeout") or {}).get("pool")):
                await slots.acquire()
        except TimeoutError:
            raise httpcore.PoolTimeout(f"{MAX_CONNECTIONS_PER_HOST} requests are open at {origin}") from None
        try:
            yield
        finally:
            slots.release()

    def _close(self, streams: Iterable[_Stream]) -> None:
        for stream in streams:
            stream.closed = True
            self.loop.start(_closing(stream))

    def _tidy(self) -> None:
        """Close what must not stay open and look again when the next one is due."""
        if self._sweep is not None:
            self._sweep.cancel()
            self._sweep = None
        due: list[float] = []
        by_host: dict[str, list[_Stream]] = {place.route.origin: [] for place in self._retiring}
        for key, place in tuple(self._places.items()):
            unused = place.unused()
            self._close(stream for stream in unused if stream.unusable())
            kept = [stream for stream in unused if not stream.closed]
            if not place.running and all(stream.closed for stream in place.streams):
                del self._places[key]
            else:
                by_host.setdefault(key[0], []).extend(kept)
        for origin in self._slots.keys() - by_host.keys():
            del self._slots[origin]
        for kept in by_host.values():
            kept.sort(key=lambda stream: stream.unused_since or 0.0, reverse=True)
            self._close(kept[IDLE_PER_HOST:])
            due += [(stream.unused_since or 0.0) + stream.idle_s for stream in kept[:IDLE_PER_HOST]]
        if due:
            self._sweep = self.loop.loop.call_at(min(due) + 0.01, self._tidy)

    def keep_accounts(self, stored: frozenset[str]) -> None:
        """Use no connection again whose account has none of the ``stored`` credentials."""
        for key in tuple(self._places):
            if key[1] and not key[1] & stored:
                self._retire(key)
        self._tidy()

    async def close(self) -> None:
        if self._sweep is not None:
            self._sweep.cancel()
        streams = [stream for place in self._places.values() for stream in place.streams]
        self._places.clear()
        self._retiring.clear()
        self._slots.clear()
        await asyncio.gather(*(_closing(stream) for stream in streams))


class NewConnections:
    """Sends each request on a connection opened for it.

    For a retry: what cut the previous reply short may be on the way to the
    server, and a kept connection would take the same way again.
    """

    def __init__(self, owner: Connections) -> None:
        self._owner = owner

    def known(self, origin: str, way: Any, headers: OutboundHeaders) -> None:
        return None

    async def send(self, route: ConnectionRoute, **request: Any) -> Reply:
        return await self._owner.send(route, **request, on_new=True)


async def _closing(stream: httpcore.AsyncNetworkStream) -> None:
    with contextlib.suppress(Exception):  # it is given up either way
        await stream.aclose()


def connections() -> Connections:
    """The connections of the process's provider loop."""
    return provider_loop().part(Connections)


__all__ = ["Connections", "NewConnections", "IDLE_PER_HOST", "IDLE_S", "Reply", "connections"]
