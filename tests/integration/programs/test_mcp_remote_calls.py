"""A call to a remote server is limited by its own limit, not by the HTTP
client's, and a server started again behind its address is noticed."""
from __future__ import annotations

import asyncio
import contextlib
import math
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
import pytest

from openprogram.extensions.mcp import client as mcp_client
from openprogram.extensions.mcp.client import MCPCallUnanswered, MCPClient
from openprogram.extensions.mcp.config import MCPServerConfig

SERVER = Path(__file__).parent / "_mcp_remote_server.py"


class _Server:
    def __init__(self, mode: str) -> None:
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        self.mode = mode
        self.start()

    def start(self) -> None:
        self.process = subprocess.Popen([sys.executable, str(SERVER), str(self.port), self.mode],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 60
        while True:
            try:
                socket.create_connection(("127.0.0.1", self.port), 1).close()
                return
            except OSError:
                assert time.monotonic() < deadline and self.process.poll() is None
                time.sleep(0.05)

    def end(self) -> None:
        self.process.kill()
        self.process.wait()


@contextlib.asynccontextmanager
async def _connected(mode: str, **limits):
    server = await asyncio.to_thread(_Server, mode)
    path, kind = ("sse", "sse") if mode == "sse" else ("mcp", "http")
    client = MCPClient(MCPServerConfig(name="remote", type=kind, url=f"http://127.0.0.1:{server.port}/{path}", **limits),
                       reconnect_backoff_s=0.05)
    try:
        await client.start()
        assert client.is_ready, client._last_error
        yield client, server
    finally:
        await client.stop()
        server.end()


@pytest.mark.parametrize("mode", ["json", "stream", "sse"])
def test_a_silent_remote_call_may_last_longer_than_a_start(mode):
    async def body():
        async with _connected(mode, timeout_seconds=3) as (client, _server):
            result = await client.call_tool("work", {"seconds": 4.5})
            assert result.content[0].text == "done"
            assert client._session_generation == 1, "the connection was cut under the call"
    asyncio.run(body())


@pytest.mark.parametrize("kind", ["http", "sse"])
def test_the_http_client_sets_no_deadline_of_its_own(kind):
    client = MCPClient(MCPServerConfig(name="remote", type=kind, url="http://127.0.0.1:9/mcp"))
    made = client._managed_http_client_factory()(timeout=httpx.Timeout(30.0, read=300.0))
    try:
        assert made._overall_timeout == math.inf
        assert (made.timeout.connect, made.timeout.read) == (30.0, None)
    finally:
        asyncio.run(made.aclose())


def test_a_call_ends_when_its_server_was_started_again(monkeypatch):
    monkeypatch.setattr(mcp_client, "_PING_SECONDS", 0.3)

    async def body():
        async with _connected("stream") as (client, server):
            call = asyncio.create_task(client.call_tool("work", {"seconds": 60}))
            await asyncio.sleep(1)
            assert not call.done(), "pings beside a running call leave it alone"
            server.end()
            await asyncio.to_thread(server.start)
            started = time.monotonic()
            with pytest.raises(MCPCallUnanswered, match="ended before it answered"):
                await call
            assert time.monotonic() - started < 15
            assert (await client.call_tool("work", {"seconds": 0})).content[0].text == "done"
    asyncio.run(body())


def test_a_listing_does_not_wait_for_running_calls():
    async def body():
        async with _connected("stream") as (client, _server):
            calls = [asyncio.create_task(client.call_tool("work", {"seconds": 60})) for _ in range(4)]
            await asyncio.sleep(0.5)
            assert client._call_sem.locked()
            assert len(await asyncio.wait_for(client.refresh_tools(), 10)) == 1
            for call in calls:
                call.cancel()
            await asyncio.gather(*calls, return_exceptions=True)
    asyncio.run(body())
