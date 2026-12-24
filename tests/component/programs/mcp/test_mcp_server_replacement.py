"""One name has one MCP server at a time, whatever requests for it arrive while a former one stops."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from mcp.types import Tool
import pytest

from openprogram.extensions.mcp import registry, tool_cache
from openprogram.extensions.mcp.client import MCPClient
from openprogram.extensions.mcp.config import MCPServerConfig, save_configs

CONFIG = MCPServerConfig(name="files", command=["uvx", "files"])


@pytest.fixture
def servers(tmp_path, monkeypatch):
    """The registry over clients without a process: ``running`` are those
    started and not stopped, ``together`` the most that ran at once. A stop takes a moment."""
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr(tool_cache, "_written", {})
    for name in ("_clients", "_registered_tool_names", "_ending"):
        monkeypatch.setattr(registry, name, {})
    world = SimpleNamespace(running=[], together=0, ended=[])

    async def start(client):
        world.running.append(client)
        world.together = max(world.together, len(world.running))
        client._session = object()
        client._ready.set()

    async def stop(client):
        await asyncio.sleep(0.05)
        if client in world.running:
            world.running.remove(client)

    async def end_calls(client, reason):
        world.ended.append(reason)

    async def nothing():
        return None

    monkeypatch.setattr(MCPClient, "start", start)
    monkeypatch.setattr(MCPClient, "stop", stop)
    monkeypatch.setattr(registry.background, "end_calls", end_calls)
    monkeypatch.setattr(registry, "_sync_prompts", nothing)
    save_configs([CONFIG])
    return world


def test_a_reloaded_plugin_keeps_the_tools_of_its_server(servers):
    from openprogram.programs._host.runtime import _registry

    tool_cache.save(SimpleNamespace(
        config=CONFIG, is_ready=True, instructions="", prompts=[], serves_tasks=False,
        tools=[Tool(name="read", inputSchema={"type": "object"})]))

    async def run():
        await registry.add_server(CONFIG, from_cache=True)
        # As programs/_host/context.py schedules the two for a reload.
        await asyncio.gather(registry.remove_server("files"), registry.add_server(CONFIG, from_cache=True))
        (status,) = registry.server_status()
        assert status["standby"] and status["registered_tool_names"] == ["files__read"]
        assert "files__read" in _registry
        assert await registry.remove_server("files") and "files__read" not in _registry

    asyncio.run(run())


def test_restarts_at_the_same_time_leave_one_server(servers):
    async def run():
        await registry.restart_server("files")
        await asyncio.gather(*(registry.restart_server("files") for _ in range(3)))
        assert servers.running == registry.list_clients() and servers.together == 1
        await registry.remove_server("files")
        assert servers.running == [] and registry._ending == {}

    asyncio.run(run())


def test_a_server_removed_while_it_restarts_stays_away(servers):
    async def run():
        await registry.restart_server("files")
        restart = asyncio.create_task(registry.restart_server("files"))
        await asyncio.sleep(0)
        assert await registry.remove_server("files")
        with pytest.raises(KeyError):
            await restart
        assert servers.running == [] and registry.list_clients() == []

    asyncio.run(run())


def test_a_cancelled_request_and_the_end_of_openprogram_leave_no_server(servers):
    async def run():
        await registry.restart_server("files")
        assert servers.ended == []
        restart = asyncio.create_task(registry.restart_server("files"))
        await asyncio.sleep(0.01)
        restart.cancel()
        await asyncio.gather(restart, return_exceptions=True)
        await registry.shutdown_mcp_servers()
        assert servers.running == [] and registry.list_clients() == [] and registry._ending == {}
        assert servers.ended == ["the MCP server was restarted while this call ran"], "shutdown ends no call"

    asyncio.run(run())
