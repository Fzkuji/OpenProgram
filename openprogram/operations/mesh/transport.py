"""The connections of the mesh in the Worker, held only while the mesh has to run.

The server runs :meth:`MeshTransport.run` on its event loop. It opens the
relay channel, the direct UDP and TCP transports and the listener of the
local network when ``use.need`` says so, and closes them when it no longer
does; the Worker's control plane, which synchronises over them, is told both
times. A change of the need arrives as ``mesh.use`` from the commit or the
request that made it, so pairing a computer while the Worker runs starts all
of it at once, and revoking the last one ends it.

Loading the mesh (about 130 modules, its cryptography among them) and
reading its database happen in threads: on the loop they would hold up every
request.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from typing import Any, Callable

from openprogram.host._platform import changes
from openprogram.operations.mesh import use

_log = logging.getLogger(__name__)

#: A look at the need even when nothing announced a change of it: another process may have made it.
RESYNC_SECONDS = 300.0
#: The first look after one that failed, for example at a database that is locked; each further one waits twice as long.
RETRY_SECONDS = 5.0


class MeshTransport:
    """The mesh's connections of this process."""

    def __init__(self, *, before_start: Callable[[], None] | None = None,
                 synchronise: Callable[[bool], None] | None = None) -> None:
        #: Called in a thread before the first connection opens.
        self._before_start = before_start
        #: Told ``True`` once the connections are open and ``False`` before they close.
        self._synchronise = synchronise
        self._changing = asyncio.Lock()
        #: The channel whose connections are open, or were being opened or closed when that was cancelled.
        self._channel: Any = None
        self._failures = 0
        self.running = False

    async def run(self) -> None:
        """Hold the connections while they are needed, until cancelled."""
        loop = asyncio.get_running_loop()
        changed = asyncio.Event()

        def announce(_keys: tuple[str, ...]) -> None:
            with contextlib.suppress(RuntimeError):  # the loop is closed
                loop.call_soon_threadsafe(changed.set)

        unsubscribe = changes.subscribe(use.USE_TOPIC, announce)
        try:
            while True:
                changed.clear()
                timeout = await self._follow()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(changed.wait(), timeout)
        finally:
            unsubscribe()

    async def _follow(self) -> float:
        """Open or close to match the need; how long that stands."""
        try:
            need = await asyncio.to_thread(use.need)
            if need.needed:
                await self.start()
            else:
                await self.stop()
        except Exception:  # noqa: BLE001 - tried again at the next change or look
            _log.warning("the mesh's connections could not be brought up to date", exc_info=True)
            self._failures += 1
            return min(RESYNC_SECONDS, RETRY_SECONDS * 2.0 ** min(self._failures - 1, 10))
        self._failures = 0
        return min(RESYNC_SECONDS, max(0.1, need.until - time.time())) if need.until else RESYNC_SECONDS

    async def start(self) -> None:
        """Open the connections; nothing where they are open."""
        async with self._changing:
            if self.running:
                return
            coord, channel = await asyncio.to_thread(self._load)
            self._channel = channel
            channel.start(asyncio.get_running_loop())
            if os.environ.get("OPENPROGRAM_DISABLE_P2P_AUTOSTART") != "1":
                try:
                    await self._open(coord, channel)
                except Exception:  # noqa: BLE001 - the relay carries what a direct connection would
                    _log.warning("the mesh's direct connections did not open", exc_info=True)
            self.running = True
        await asyncio.to_thread(self._tell, True)

    def _load(self) -> tuple[Any, Any]:
        if self._before_start is not None:
            self._before_start()
        from openprogram.operations.mesh.coordinator import get_mesh_coordinator
        from openprogram.operations.mesh.relay_rpc import bootstrap_mesh_relay_rpc

        coord = get_mesh_coordinator()
        # Reads the paired computers' keys too.
        return coord, bootstrap_mesh_relay_rpc(coord, loop=None, register_global_hook=True)

    @staticmethod
    def _direct(channel: Any) -> tuple[Any, Any, Any]:
        """What opens beside the relay, not started: UDP, TCP, and the local network's listener."""
        from openprogram.operations.mesh.lan_discovery import get_mesh_lan_discovery
        from openprogram.operations.mesh.p2p_tcp import build_p2p_tcp_transport
        from openprogram.operations.mesh.p2p_udp import P2PUDPTransport

        udp = channel.get_p2p_transport()
        if udp is None:
            udp = P2PUDPTransport(channel)
            channel.attach_p2p_transport(udp)
        tcp = channel.get_p2p_tcp_transport()
        if tcp is None:
            try:
                tcp = build_p2p_tcp_transport(channel)
                channel.attach_p2p_tcp_transport(tcp)
            except Exception:  # noqa: BLE001 - a refused TCP setting must not keep UDP from starting
                _log.debug("mesh TCP transport not built", exc_info=True)
        return udp, tcp, get_mesh_lan_discovery()

    async def _open(self, coord: Any, channel: Any) -> None:
        *transports, network = await asyncio.to_thread(self._direct, channel)
        for transport in transports:
            if transport is not None:
                await transport.start()
                await asyncio.to_thread(transport.sync_peer_endpoints_from_crdt)
        await network.start(coord)

    def _tell(self, running: bool) -> None:
        if self._synchronise is not None:
            try:
                self._synchronise(running)
            except Exception:  # noqa: BLE001 - the control plane finds out at its next pass
                _log.warning("the mesh's synchronisation was not told", exc_info=True)

    async def stop(self) -> None:
        """Close the connections; nothing where none is open."""
        async with self._changing:
            if self._channel is None:
                return
            self.running = False
            channel = self._channel
            try:
                (await asyncio.to_thread(self._withdraw, channel)).stop()
            except Exception:  # noqa: BLE001 - the connections still close
                _log.warning("the mesh's channel is still known to what sends over it", exc_info=True)
            # QUIC belongs to the control plane's loop, which closed it when it was told.
            for part in (channel.get_p2p_transport(), channel.get_p2p_tcp_transport(), channel):
                if part is not None:
                    try:
                        await part.stop()
                    except Exception:  # noqa: BLE001 - the others still close
                        _log.debug("a mesh connection did not close", exc_info=True)
            self._channel = None

    def _withdraw(self, channel: Any) -> Any:
        """Take the channel from everything that sends over it; the local network's listener."""
        self._tell(False)
        from openprogram.host.backend.mesh import register_mesh_relay_rpc_hook, register_mesh_subagent_runner
        from openprogram.operations.mesh.coordinator import get_mesh_coordinator
        from openprogram.operations.mesh.lan_discovery import get_mesh_lan_discovery

        register_mesh_relay_rpc_hook(None)
        register_mesh_subagent_runner(None)
        coord = get_mesh_coordinator()
        if coord.get_relay_rpc() is channel:
            coord.set_relay_rpc(None)  # A stopped channel takes no more frames: the next start makes one.
        return get_mesh_lan_discovery()


_current: MeshTransport | None = None


def current() -> MeshTransport | None:
    """The transport this process's server runs, if any."""
    return _current


def install(transport: MeshTransport | None) -> None:
    global _current
    _current = transport


async def open_for_pairing() -> bool:
    """Somebody looks for computers or pairs with one here: open the connections now, for as long as
    that takes. Whether they were closed."""
    use.asked()
    if _current is None or _current.running:
        return False
    await _current.start()
    return True


__all__ = ["RESYNC_SECONDS", "MeshTransport", "current", "install", "open_for_pairing"]
