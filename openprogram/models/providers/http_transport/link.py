"""Whether an open connection can still reach its server.

A kept connection can be dead without a sign of it on this end: the computer
slept and the server gave up, or the network changed and the address the
connection was opened from is gone. Nothing arrives then, and a request
written to it waits until TCP gives up. :class:`Link` records what the
connection was opened on and tells, before a request is written, that it
cannot be used any more.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import ipaddress
import os
import socket
import sys
from typing import Any

from openprogram.host._platform.suspension import suspended_s
from openprogram.host.security.remote_access import own_address

from . import timeouts

#: Sleep shorter than this ends no connection.
SLEEP_S = 5.0
#: An address nothing answers at (RFC 5737). The route to it is the one to the
#: Internet, which a proxy on this computer takes too.
_OUTSIDE = "192.0.2.1"


def _is_here(address: str) -> bool:
    try:
        return ipaddress.ip_address(address.partition("%")[0]).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class Link:
    """What one connection was opened on."""

    peer: str
    own: str | None
    outside: str | None
    suspended: float

    @classmethod
    def of(cls, sock: Any, *, proxied: bool = False) -> "Link":
        """The link of a connected socket. ``proxied`` when what it carries goes on from a proxy."""
        try:
            peer = str(sock.getpeername()[0])
        except (OSError, AttributeError, IndexError, TypeError):
            return cls("", None, None, suspended_s())
        # Asked in the same way as later: a VPN or proxy may take TCP another
        # way than the UDP socket that is asked, and the socket's own address
        # would then differ with no change of network.
        outside = own_address(_OUTSIDE) if proxied and _is_here(peer) else None
        return cls(peer, None if _is_here(peer) else own_address(peer), outside, suspended_s())

    def slept(self) -> bool:
        return suspended_s() - self.suspended > SLEEP_S

    def moved(self) -> bool:
        """Whether the computer now sends to the server from another address."""
        if self.own is not None and own_address(self.peer) != self.own:
            return True
        return self.outside is not None and own_address(_OUTSIDE) != self.outside

    def confirmed(self) -> "Link":
        """The same link, on which something has just arrived."""
        return replace(self, suspended=suspended_s())

    def broken(self) -> bool:
        return self.slept() or self.moved()


def socket_options() -> tuple[tuple[int, int, int], ...]:
    """How the system finds out that the other end is gone.

    An idle connection is probed, and data that is not acknowledged for
    ``OPENPROGRAM_TCP_GIVE_UP_S`` ends it: without that limit a request on a
    dead connection waits for the read timeout, which is ten minutes because a
    model may think that long.
    """
    if os.environ.get("OPENPROGRAM_TCP_KEEPALIVE", "1").strip().lower() not in ("1", "true", "yes", "on"):
        return ()
    options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    tcp = socket.IPPROTO_TCP
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
    if idle is not None:
        options.append((tcp, idle, int(timeouts._f("OPENPROGRAM_TCP_KEEPIDLE_S", 30.0))))
    if hasattr(socket, "TCP_KEEPINTVL"):
        options.append((tcp, socket.TCP_KEEPINTVL, int(timeouts._f("OPENPROGRAM_TCP_KEEPINTVL_S", 10.0))))
    if hasattr(socket, "TCP_KEEPCNT"):
        options.append((tcp, socket.TCP_KEEPCNT, int(timeouts._f("OPENPROGRAM_TCP_KEEPCNT", 3.0))))
    give_up = int(timeouts._f("OPENPROGRAM_TCP_GIVE_UP_S", 20.0))
    if give_up > 0:
        if hasattr(socket, "TCP_USER_TIMEOUT"):
            options.append((tcp, socket.TCP_USER_TIMEOUT, give_up * 1000))
        elif sys.platform == "darwin":
            options.append((tcp, 0x80, give_up))  # TCP_RXT_CONNDROPTIME of <netinet/tcp.h>
        elif sys.platform == "win32":
            options.append((tcp, 5, give_up))  # TCP_MAXRT of <ws2ipdef.h>
    return tuple(options)


__all__ = ["Link", "socket_options"]
