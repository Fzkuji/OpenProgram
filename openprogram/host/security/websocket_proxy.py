"""WebSockets dialled through an HTTP proxy, when the proxy or the far end gives up.

``websockets`` (16) leaves two gaps there, and each puts an error in the
Worker's log for a dial that has already failed. Every asynchronous client
that may go through a proxy passes :func:`client_connection` as its
``create_connection``.
"""
from __future__ import annotations

import asyncio
from typing import Any

_connection_class: Any = None


def client_connection() -> Any:
    """The ``create_connection`` class of a dial that may go through a proxy.

    Through an HTTP proxy websockets hands the tunnel to this connection and
    starts TLS inside it before it calls ``connection_made``; asyncio's TLS
    layer counts the connection as made from the start, so a tunnel that
    ends during that handshake (the far end refuses) calls
    ``connection_lost`` on a connection that never began. The dial has
    already failed with that error and nothing was set up, so there is
    nothing to end.
    """
    global _connection_class
    _install_proxy_protocol()
    if _connection_class is None:
        from websockets.asyncio.client import ClientConnection

        class _Connection(ClientConnection):
            def connection_lost(self, exc: Exception | None) -> None:
                if not hasattr(self, "recv_messages"):
                    return
                super().connection_lost(exc)

        _connection_class = _Connection
    return _connection_class


def _install_proxy_protocol() -> None:
    """Make a given-up CONNECT through an HTTP proxy end cleanly.

    websockets 16 waits for the proxy's answer on a future and closes the
    proxy connection only when that wait raises an ``Exception``. A dial
    cancelled while it waits (the turn stopped, the open timeout) cancels
    the future and leaves the connection open, so the proxy's late
    ``200 Connection established`` sets a result on the cancelled future and
    asyncio logs ``InvalidStateError`` from ``data_received`` and again from
    ``connection_lost``. This protocol closes the connection as soon as
    nothing waits for it and leaves a settled future alone; a proxy that
    refuses, times out or drops the connection while the dial waits still
    fails the dial. The answer's stream is ended once: a proxy that closes
    before answering is seen ending by ``eof_received`` and again by
    ``connection_lost``.
    """
    from websockets.asyncio import client

    if getattr(client.HTTPProxyConnection, "_settles_once", False):
        return

    class _ProxyConnection(client.HTTPProxyConnection):
        _settles_once = True

        def connection_made(self, transport: Any) -> None:
            super().connection_made(transport)
            self.response.add_done_callback(self._given_up)

        def _given_up(self, response: asyncio.Future) -> None:
            if response.cancelled() and not self.transport.is_closing():
                self.transport.close()

        def run_parser(self) -> None:
            if not self.response.done():
                super().run_parser()

        def eof_received(self) -> None:
            if not self.reader.eof:
                self.reader.feed_eof()
            self.run_parser()

        def connection_lost(self, exc: Exception | None) -> None:
            if not self.reader.eof:
                self.reader.feed_eof()
            if exc is not None and not self.response.done():
                self.response.set_exception(exc)

    client.HTTPProxyConnection = _ProxyConnection


__all__ = ["client_connection"]
