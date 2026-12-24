"""The listeners shared links are opened at.

They exist only while there is a link: one on the local network's address when
a link is for this network, one on the address of the Tailscale app when a link
is for the tailnet. They run in the Worker's process and carry ``ShareApp``
alone, so what a visitor connects to has no way to anything else. The Worker's
own listeners, and Same Wi-Fi (``lan_listener.py``), are not involved.

:func:`apply` brings them in line with the links there are. While there is one,
a task looks every quarter of a minute whether this computer joined another
network, and ends a link when its time is over. Import this module off the
event loop: nothing else needs it while there is no link.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import os
import socket
import time
from dataclasses import dataclass, field
from typing import Any

from openprogram.host.security import remote_access
from openprogram.operations.sharing import reach, records

_log = logging.getLogger(__name__)

#: Added to the Worker's port for the first port tried; a port once used is tried before.
PORT_OFFSET = 90
_PORTS_TRIED = 10
_LOOK_SECONDS = 15.0
#: Connections one listener has at a time; the ones after are refused.
_CONNECTIONS = 128


@dataclass
class _Listener:
    way: str
    address: str
    server: Any
    task: asyncio.Task


@dataclass
class _State:
    lock: asyncio.Lock
    loop: asyncio.AbstractEventLoop
    worker_port: int = 0
    port: int = 0
    listeners: dict[str, _Listener] = field(default_factory=dict)
    follower: asyncio.Task | None = None
    #: The network and the ways the listeners were last brought in line with.
    seen: tuple[object, ...] = ()
    #: Whether links to conversations deleted while no Worker ran have been ended.
    swept: bool = False
    #: Why a way that is wanted has no listener: ``port_taken``.
    problem: str = ""


_state: _State | None = None


def _here() -> _State:
    """The state of the running loop: an application started again in this process runs on a new one."""
    global _state
    loop = asyncio.get_running_loop()
    if _state is None or _state.loop is not loop:
        _state = _State(asyncio.Lock(), loop)
    return _state


def origins() -> dict[str, str]:
    """The address each way answers at now: ``{"lan": "http://192.168.1.20:18190"}``."""
    found = {way: f"http://{held.address}:{_state.port}" for way, held in _state.listeners.items()
             if not held.task.done()} if _state is not None else {}
    if builtin := remote_access.anywhere.tailnet_address().rstrip("/"):
        found[reach.TAILNET] = builtin
    return found


def problem() -> str:
    return _state.problem if _state is not None else ""


def port() -> int:
    return _state.port if _state is not None else 0


def _server(way: str, address: str, number: int) -> Any:
    """A server for one way, made off the event loop: it imports what serves."""
    from openprogram.interfaces.server.share_app import ShareApp
    from openprogram.interfaces.server.ws_protocol import listener, listener_config

    config = listener_config(ShareApp(way), address, number, lifespan="off")
    config.limit_concurrency = _CONNECTIONS
    server = listener(config)
    # The Worker's first listener handles signals. One that starts and ends in between must not put back older handlers.
    server.capture_signals = contextlib.nullcontext
    return server


def _bound(address: str, number: int) -> socket.socket:
    made = socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            made.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            made.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        made.bind((address, number))
        return made
    except OSError:
        made.close()
        raise


def _sockets(addresses: list[str], number: int) -> list[socket.socket] | None:
    """A socket for each address at one port, or ``None`` when another program has it on one of them."""
    made: list[socket.socket] = []
    try:
        for address in addresses:
            made.append(_bound(address, number))
    except OSError as exc:
        for held in made:
            held.close()
        if exc.errno in (errno.EADDRINUSE, errno.EACCES, getattr(errno, "WSAEADDRINUSE", None), getattr(errno, "WSAEACCES", None)):
            return None
        raise
    return made


async def _serve(server: Any, held: socket.socket) -> None:
    # uvicorn ends a failed start with sys.exit; inside a task that would end the Worker.
    try:
        await server.serve(sockets=[held])
    except SystemExit:
        pass
    finally:
        held.close()


async def _stop(state: _State, ways: list[str]) -> None:
    gone = [state.listeners.pop(way) for way in ways]
    for held in gone:
        held.server.should_exit = True
    for held in gone:
        try:
            await asyncio.wait_for(asyncio.shield(held.task), timeout=3)
        except Exception:  # noqa: BLE001 — a connection that will not end is cut
            held.task.cancel()


async def apply(worker_port: int = 0) -> None:
    """Listen where the links there are can be opened, and nowhere when there is none."""
    state = _here()
    async with state.lock:
        state.worker_port = worker_port or state.worker_port
        if not state.swept:
            state.swept = True
            await asyncio.to_thread(_end_deleted)
        links = await asyncio.to_thread(_links) if records.any_kept() else []
        wanted: dict[str, str] = {}
        if links:
            ways = {way for link in links for way in link.ways}
            state.seen = await asyncio.to_thread(_look, links)
            now = await asyncio.to_thread(reach.here)
            wanted = {way: address for way, address in ((reach.LAN, now.lan), (reach.TAILNET, now.tailnet))
                      if way in ways and address}
        await _stop(state, [way for way, held in state.listeners.items()
                            if held.task.done() or wanted.get(way) != held.address])
        before, state.problem = state.problem, ""
        new = {way: address for way, address in wanted.items() if way not in state.listeners}
        if new and not await _listen(state, new):
            # The port the other listener has is taken here: both move, so a link has one port.
            new = dict(wanted)
            await _stop(state, list(state.listeners))
            if not await _listen(state, new):
                state.problem = "port_taken"
            if state.problem and not before:
                _log.warning("shared links cannot be opened: no port is free on %s", ", ".join(new.values()))
        if links and (state.follower is None or state.follower.done()):
            state.follower = asyncio.create_task(_follow(state))
        elif not links and state.follower is not None and state.follower is not asyncio.current_task():
            state.follower.cancel()
            state.follower = None


async def _listen(state: _State, new: dict[str, str]) -> bool:
    if state.listeners:
        ports = [state.port]
    else:
        first = (state.worker_port or 18100) + PORT_OFFSET
        kept = await asyncio.to_thread(records.port)
        ports = [*([kept] if kept else []), *range(first, first + _PORTS_TRIED)]
    for number in ports:
        try:
            made = _sockets(list(new.values()), number)
        except OSError as exc:
            # The address went away meanwhile; the next look finds the one this computer has then.
            _log.debug("shared links: %s", exc)
            state.seen = ()  # looked for again in a moment
            return True
        if made is None:
            continue
        state.port = number
        await asyncio.to_thread(records.remember_port, number)
        for (way, address), held in zip(new.items(), made, strict=True):
            server = await asyncio.to_thread(_server, way, address, number)
            state.listeners[way] = _Listener(way, address, server, asyncio.create_task(_serve(server, held)))
        return True
    return False


def _links() -> list[records.Share]:
    links = records.active()
    records.sweep()
    return links


def _look(links: list[records.Share]) -> tuple[object, ...]:
    return reach.signature(), frozenset(way for link in links for way in link.ways)


def _end_deleted() -> None:
    """End the links to conversations that were deleted while no Worker ran."""
    if records.any_kept():
        from openprogram.interfaces.server.server import _session_deleted

        named = {str(link.source.get("session_id")) for link in records.active() if link.kind == records.CONVERSATION}
        records.end_of_conversations(session_id for session_id in named if _session_deleted(session_id))


async def _follow(state: _State) -> None:
    while True:
        try:
            wait = await _followed(state)
        except Exception:  # noqa: BLE001 — such as a full disk; the next look tries again
            _log.warning("the shared links could not be brought in line with the network", exc_info=True)
            wait = _LOOK_SECONDS
        if wait is None:
            return
        await asyncio.sleep(wait)


async def _followed(state: _State) -> float | None:
    """One look; how long until the next, or ``None`` when there is no link any more."""
    links = await asyncio.to_thread(records.active)
    if not links:
        await apply()
        # One may have been made meanwhile.
        return 0.0 if await asyncio.to_thread(records.active) else None
    if (await asyncio.to_thread(_look, links) != state.seen or state.problem
            or any(held.task.done() for held in state.listeners.values())):
        await apply()
    ends = min((link.expires_at for link in links if link.expires_at is not None), default=float("inf"))
    return max(0.05, min(_LOOK_SECONDS, ends - time.time()))


def _end_of(session_ids: tuple[str, ...]) -> list[str]:
    return records.end_of_conversations(session_ids)


async def conversations_deleted(*session_ids: str) -> None:
    """End the links to deleted conversations. Their deletion stands whatever happens here."""
    try:
        if await asyncio.to_thread(_end_of, session_ids):
            await apply()
    except Exception:  # noqa: BLE001
        _log.warning("the links to deleted conversations were not ended", exc_info=True)


async def stop() -> None:
    """Called as the Worker stops. The links stay, and open again with the next one."""
    if _state is None or _state.loop is not asyncio.get_running_loop():
        return
    state = _state
    async with state.lock:
        if state.follower is not None:
            state.follower.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await state.follower
            state.follower = None
        await _stop(state, list(state.listeners))


__all__ = ["apply", "conversations_deleted", "origins", "port", "problem", "stop"]
