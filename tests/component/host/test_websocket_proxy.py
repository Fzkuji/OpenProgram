"""A WebSocket dial through a proxy that gives up fails, and logs no error of its own.

The remote-computer link redials for as long as the other computer is away,
so an error per failed dial fills the Worker's log.
"""
from __future__ import annotations

import asyncio

import pytest

from openprogram.host.security import http_proxy


async def _remote_computer(_proxy: str):
    from openprogram.interfaces.server.remote_machines import links

    return await links.open_socket("https://machine.test", "token")


async def _mesh_relay(proxy: str):
    from openprogram.operations.mesh.relay_client import OutboundMeshRelayClient

    return await OutboundMeshRelayClient._default_connector("wss://machine.test/relay", {}, proxy=proxy)


async def _realtime(_proxy: str):
    from openprogram.models.gateway import realtime

    return await realtime.dial("wss://machine.test/v1/realtime", {}, [])


@pytest.mark.parametrize("dial", [_remote_computer, _mesh_relay, _realtime])
def test_a_tunnel_lost_during_its_tls_handshake_only_fails_the_dial(monkeypatch, dial):
    errors: list = []

    async def main():
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: errors.append(context))

        async def proxy(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            # The ClientHello arrives; the tunnel ends instead of an answer.
            await reader.read(1)
            writer.close()

        server = await asyncio.start_server(proxy, "127.0.0.1", 0)
        address = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        monkeypatch.setattr(http_proxy, "proxy_for_url", lambda _url: address)
        async with server:
            with pytest.raises(Exception) as failed:
                await dial(address)
            assert "ConnectionResetError" in (type(failed.value).__name__, type(failed.value.__cause__).__name__)
            await asyncio.sleep(0.1)

    asyncio.run(main())
    assert errors == []
