"""The kept tool list of a local server stands for the configuration that gave it."""
from __future__ import annotations

import json
from types import SimpleNamespace

from mcp.types import Tool, ToolAnnotations, ToolExecution
import pytest

from openprogram.extensions.mcp import tool_cache
from openprogram.extensions.mcp.config import MCPServerConfig, config_to_catalog_dict, parse_entry


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr(tool_cache, "_written", {})
    return tmp_path


TOOL = Tool(name="read", inputSchema={"type": "object", "properties": {"path": {"type": "string"}}},
            annotations=ToolAnnotations(readOnlyHint=True), execution=ToolExecution(taskSupport="optional"),
            _meta={"anthropic/searchHint": "files"})


def _client(**config):
    return SimpleNamespace(config=MCPServerConfig(**{"name": "files", "command": ["uvx", "files"], **config}),
                           is_ready=True, tools=[TOOL], instructions="Read first.", prompts=[{"name": "p"}],
                           serves_tasks=True)


def test_what_was_kept_is_what_the_server_listed():
    client = _client()
    tool_cache.save(client)
    known = tool_cache.load(client.config)
    assert known.tools == [TOOL] and known.tools[0].meta == {"anthropic/searchHint": "files"}
    assert (known.instructions, known.prompts, known.serves_tasks) == ("Read first.", [{"name": "p"}], True)


def test_another_configuration_or_an_old_or_broken_entry_is_not_used(state, monkeypatch):
    client = _client()
    tool_cache.save(client)
    assert tool_cache.load(_client(env={"A": "1"}).config) is None
    assert tool_cache.load(_client(command=["uvx", "files", "/other"]).config) is None
    assert tool_cache.load(_client(always_load=True, timeout_seconds=5.0).config) is not None
    (path,) = (state / "mcp" / "tools").glob("*.json")
    entry = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**entry, "saved_at": entry["saved_at"] - tool_cache.MAX_AGE_SECONDS - 1}))
    assert tool_cache.load(client.config) is None
    path.write_text("{")
    assert tool_cache.load(client.config) is None


def test_only_a_connected_local_server_is_kept_and_a_removed_one_is_forgotten(state):
    remote = _client(type="http", url="https://mcp.example/mcp", command=[])
    tool_cache.save(remote)
    waiting = _client()
    waiting.is_ready = False
    tool_cache.save(waiting)
    assert not (state / "mcp").exists()
    tool_cache.save(_client())
    tool_cache.forget("files")
    assert tool_cache.load(_client().config) is None


def test_keep_running_is_stored_and_is_no_part_of_the_catalog_entry():
    config = parse_entry("files", {"command": ["uvx", "files"], "keep_running": True})
    assert config.keep_running and config.to_storage_dict()["keep_running"] is True
    assert "keep_running" not in config_to_catalog_dict(config)
    assert "keep_running" not in parse_entry("files", {"command": ["uvx", "files"]}).to_storage_dict()


def test_a_server_whose_start_failed_is_started_again_by_the_next_request():
    import asyncio

    from openprogram.extensions.mcp.client import MCPClient, available

    async def run():
        client = MCPClient(MCPServerConfig(name="gone", command=["no-such-mcp-server"], sandbox=False))
        client.enter_standby([])
        assert client.standby and available(client)
        for _ in range(2):
            with pytest.raises(RuntimeError, match="mcp_server_unavailable"):
                await client.call_tool("t", {})
            assert not client.standby and available(client)
        await client.stop()
        assert not available(client)

    asyncio.run(run())


def test_a_background_call_leaves_its_place_to_other_calls():
    import asyncio
    from types import SimpleNamespace

    from mcp.types import CallToolResult, TextContent
    from openprogram.extensions.mcp import background

    async def run():
        places, answered = asyncio.Semaphore(1), asyncio.Event()

        async def call():
            async with places:
                await answered.wait()
                return CallToolResult(content=[TextContent(type="text", text="done")])

        future = asyncio.run_coroutine_threadsafe(call(), asyncio.get_running_loop())
        await asyncio.sleep(0.05)
        assert places.locked()
        ended = []
        running = SimpleNamespace(
            client=SimpleNamespace(_call_sem=places, config=SimpleNamespace(name="s")),
            task_id=None, future=future, tool_name="t")
        follow = asyncio.create_task(background._Supervisor._until_its_end(
            SimpleNamespace(_end=lambda *said: ended.append(said)), "record", running))
        await asyncio.sleep(0.05)
        assert not places.locked()
        answered.set()
        await follow
        assert ended == [("record", "exited", 0, "done")]
        await places.acquire()
        assert places.locked()

    asyncio.run(run())
