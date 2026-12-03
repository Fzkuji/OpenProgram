"""WSL under NAT: the Worker also listens on Windows' address on the WSL network.

After yetone/magpie ``internal/gateway/wsl.go`` (``serveWSL``, ``viaPeer``,
``wslWatch``) and ``internal/wslrun/wslrun.go`` (``nets``) (MIT License,
Copyright (c) yetone). A WSL distro in NAT networking (WSL's default)
reaches Windows at the address Windows has on the WSL network
(``vEthernet (WSL)``, 172.17.32.1 for a distro at 172.17.38.240), not at
127.0.0.1, and the gateway writes that address into the distro's agents
(``models/gateway/agents/wsl.py``, ``Distro.base``). The Worker listens on
loopback, so on Windows it also listens on each address Windows has on a
WSL network, looked for again every :data:`WATCH` seconds: WSL's VM, and
its adapter with it, starts with the first distro and goes with
``wsl --shutdown``, often on another address.

What arrives there is let through only when it comes from a WSL network
and asks for the gateway (``/gateway/…``); anything else is refused before
the app sees it. The gateway's own key check applies as on loopback
(``owner_auth.py``): a distro's agent sends the gateway key or its own, and
a container of Docker Desktop's, which shares that network, has neither.
The address's Origin is added to the ones the server answers while it is
listened on and taken back when it goes.

Where a firewall keeps WSL off Windows' address on ``vEthernet (WSL)``, a
distro under NAT is pointed at another of Windows' own addresses, a WSL via
(``models/gateway/agents/wsl_net.py``, after magpie ``internal/gateway/wsl.go``
``WSLVia``, ``SetWSLVia``, ``viaListener``): the Worker listens there too, and
at the addresses being tried for one, while this computer has the address.
Under NAT a distro's connection to it comes from the address itself (Windows
NATs it), and nothing else is let in there. A new via is listened at as soon
as it is set in this process, within :data:`WATCH` from another.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import sys
from typing import Any, Callable, Optional

_log = logging.getLogger(__name__)

#: How often the WSL networks are looked for again (magpie ``wslWatch``).
WATCH = 10.0

#: address -> (uvicorn server, its task, the Origin it was let in under)
_listening: dict[str, tuple[Any, asyncio.Task, str]] = {}
_watcher: Optional[asyncio.Task] = None
_lock = asyncio.Lock()


def on() -> bool:
    """Windows has WSL networks to listen on. Tests replace it."""
    return sys.platform == "win32"


def parse_ipconfig(text: str) -> list[ipaddress.IPv4Interface]:
    """The IPv4 networks of the ``vEthernet (WSL…)`` adapters in ``ipconfig``'s
    output: NAT's ``vEthernet (WSL)`` or ``vEthernet (WSL (Hyper-V
    firewall))``, a bridged switch's ``vEthernet (WSL_Bridge_Switch)``
    (``wsl_net.parse_ipconfig``)."""
    from openprogram.models.gateway.agents import wsl_net
    return wsl_net.parse_ipconfig(text)


def _nets() -> list[ipaddress.IPv4Interface]:
    if not on():
        return []
    from openprogram.models.gateway.agents import wsl_net
    return wsl_net.parse_ipconfig(wsl_net._ipconfig())


#: The networks Windows has an address on that WSL distros reach it
#: through (magpie ``wslrun.Nets``); none off Windows. Tests replace it.
nets: Callable[[], list[ipaddress.IPv4Interface]] = _nets


def _vias() -> list[str]:
    from openprogram.models.gateway.agents import wsl_net
    if not wsl_net.on():
        return []
    found, trying = wsl_net.via()
    return [*found, *trying]


#: The WSL vias and those being tried (magpie ``wslViaAll``). Tests replace it.
vias: Callable[[], list[str]] = _vias


def _own_ip(address: str) -> bool:
    try:
        with socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET) as probe:
            probe.bind((address, 0))
        return True
    except OSError:
        return False


#: This computer has the address on one of its interfaces now (magpie
#: ``ownIP``). Tests replace it.
own_ip: Callable[[str], bool] = _own_ip


def peer_allowed(peer: str, own: str, networks: list[ipaddress.IPv4Interface]) -> bool:
    """A connection from ``peer`` to ``own`` (an address listened at) is a
    WSL distro's: from a WSL network, or from the address itself (magpie
    ``viaPeer``)."""
    try:
        ip = ipaddress.IPv4Address(peer)
    except ValueError:
        return False
    return peer == own or any(ip in n.network for n in networks)


class Gate:
    """The app as a WSL address serves it: the gateway alone, to the WSL
    networks alone."""

    def __init__(self, app: Any, own: str, networks: Callable[[], list[ipaddress.IPv4Interface]]) -> None:
        self.app, self.own, self.networks = app, own, networks

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        peer = (scope.get("client") or ("", 0))[0]
        path = str(scope.get("path") or "")
        if path.startswith("/gateway/") and peer_allowed(peer, self.own, self.networks()):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = b'{"error":"this address serves OpenProgram\'s gateway to WSL alone"}'
        await send({"type": "http.response.start", "status": 403,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


async def _serve(server) -> None:
    # uvicorn ends a failed bind with sys.exit; inside a task that would end the Worker.
    try:
        await server.serve()
    except SystemExit:
        pass


async def _close(address: str, auth) -> None:
    server, task, origin = _listening.pop(address)
    server.should_exit = True
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=3)
    except Exception:  # noqa: BLE001 - stuck or failed: cancelled instead
        task.cancel()
    if auth is not None:
        auth.allow_origins(removed=[origin])


def _server(app: Any, address: str, port: int) -> Any:
    import uvicorn
    config = uvicorn.Config(
        Gate(app, address, nets), host=address, port=port, lifespan="off", log_level="warning",
        access_log=False, ws_max_size=128 * 1024 * 1024, proxy_headers=False, timeout_graceful_shutdown=1.0,
    )
    return uvicorn.Server(config)


#: Makes the server for ``(app, address, port)``; tests stand one in.
make_server: Callable[[Any, str, int], Any] = _server


async def apply(auth, app: Any) -> list[str]:
    """Listen on each address Windows has on a WSL network now, and no longer
    on one that went; the addresses listened on."""
    async with _lock:
        networks = await asyncio.to_thread(nets) if on() else []
        wanted = {str(n.ip) for n in networks}
        if on():
            for address in await asyncio.to_thread(vias):
                if address not in wanted and await asyncio.to_thread(own_ip, address):
                    wanted.add(address)
        for address in [a for a, (_, task, _) in _listening.items() if a not in wanted or task.done()]:
            await _close(address, auth)
        for address in sorted(wanted - set(_listening)):
            origin = f"http://{address}:{auth.port}"
            server = make_server(app, address, auth.port)
            auth.allow_origins(added=[origin])
            task = asyncio.create_task(_serve(server))
            _listening[address] = (server, task, origin)
            for _ in range(40):
                if task.done() or getattr(server, "started", False):
                    break
                await asyncio.sleep(0.05)
            if task.done() or not getattr(server, "started", False):
                # the address is reached already (the Worker listens on every
                # address) or another program holds the port there
                _log.info("not listening for WSL on %s", origin)
                await _close(address, auth)
        return sorted(_listening)


_wake: Optional[asyncio.Event] = None
_loop: Optional[asyncio.AbstractEventLoop] = None


def look_now() -> None:
    """Have the watcher look again now, from any thread (magpie ``wslLook``):
    the vias were set."""
    loop, wake = _loop, _wake
    if loop is None or wake is None or loop.is_closed():
        return
    try:
        loop.call_soon_threadsafe(wake.set)
    except RuntimeError:
        pass  # the loop closed meanwhile


async def _watch(auth, app: Any) -> None:
    while True:
        try:
            await apply(auth, app)
        except Exception:  # noqa: BLE001 - looked for again on the next round
            _log.debug("looking for WSL networks failed", exc_info=True)
        wake = _wake
        if wake is None:
            await asyncio.sleep(WATCH)
            continue
        try:
            await asyncio.wait_for(wake.wait(), timeout=WATCH)
        except asyncio.TimeoutError:
            pass
        wake.clear()


def start(auth, app: Any) -> None:
    """Listen for WSL from now on, on Windows; a no-op elsewhere."""
    global _watcher, _wake, _loop
    if not on() or (_watcher is not None and not _watcher.done()):
        return
    from openprogram.models.gateway.agents import wsl_net
    _loop, _wake = asyncio.get_running_loop(), asyncio.Event()
    if look_now not in wsl_net.watchers:
        wsl_net.watchers.append(look_now)
    _watcher = _loop.create_task(_watch(auth, app))


async def stop(auth) -> None:
    global _watcher
    if _watcher is not None:
        _watcher.cancel()
        _watcher = None
    async with _lock:
        for address in list(_listening):
            await _close(address, auth)


__all__ = ["Gate", "apply", "look_now", "nets", "on", "own_ip", "parse_ipconfig", "peer_allowed", "start", "stop",
           "vias"]
