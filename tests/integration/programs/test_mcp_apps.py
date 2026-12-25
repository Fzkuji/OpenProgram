"""MCP Apps in the MCP client (extensions/mcp/apps.py), against a real server.

The demo server ``tests/support/mcp_apps/counter_server.py`` runs as a
subprocess: the client advertises the UI extension in ``initialize``, reads
the ``ui://`` view after a call and carries it on the result, keeps app-only
tools away from the model, and runs a view's calls back on its own server.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

SERVER = Path(__file__).resolve().parents[2] / "support/mcp_apps/counter_server.py"


def _client():
    from openprogram.extensions.mcp.client import MCPClient
    from openprogram.extensions.mcp.config import MCPServerConfig

    return MCPClient(MCPServerConfig(
        name="counter", type="local", command=[sys.executable, str(SERVER)],
        enabled=True, timeout_seconds=15.0,
    ))


@pytest.fixture
def registry_snapshot():
    from openprogram.programs._host.runtime import restore_registry, snapshot_registry

    snapshot = snapshot_registry()
    yield
    restore_registry(snapshot)


def test_initialize_advertises_the_ui_extension():
    from openprogram.extensions.mcp.apps import EXTENSION_ID, MIME_TYPE

    async def run():
        client = _client()
        await client.start()
        try:
            assert client.is_ready, client.error
            result = await client.call_tool("client_ui_support", {})
            assert result.structuredContent == {"ui": {"mimeTypes": [MIME_TYPE]}}
            assert EXTENSION_ID == "io.modelcontextprotocol/ui"
        finally:
            await client.stop()

    asyncio.run(run())


def test_a_call_carries_its_view_and_raw_result(registry_snapshot):
    from openprogram.extensions.mcp.adapter import register_remote_tool
    from openprogram.programs._host.runtime import get

    async def run():
        client = _client()
        await client.start()
        try:
            tools = {t.name: t for t in client.tools}
            names = {t: register_remote_tool(client, tool) for t, tool in tools.items()}
            # Tools only a view calls are not offered to the model.
            assert names["show_counter"] == "counter__show_counter"
            assert names["increment"] is None and names["client_ui_support"] is None

            result = await get("counter__show_counter").execute("call-1", {"start": 3}, None, None)
            view = result.details["mcp_app"]
            assert view["server"] == "counter" and view["tool"] == "show_counter"
            assert view["resource_uri"] == "ui://counter/app.html"
            assert "ui/initialize" in view["html"]
            assert view["tool_result"]["structuredContent"] == {"count": 3}
            assert view["tool_result"]["isError"] is False
            assert view["prefers_border"] is True
            assert "csp" not in view, "nothing declared, nothing allowed"
            # The model still reads the ordinary text result.
            assert '"count": 3' in result.content[0].text
        finally:
            await client.stop()

    asyncio.run(run())


def test_a_view_resource_is_left_out_of_the_resource_list():
    async def run():
        client = _client()
        await client.start()
        try:
            assert [r for r in await client.list_resources() if r["uri"].startswith("ui://")] == []
            contents = await client.read_resource("ui://counter/app.html")
            assert contents[0]["mimeType"] == "text/html;profile=mcp-app"
        finally:
            await client.stop()

    asyncio.run(run())


def test_a_view_calls_its_own_server(monkeypatch):
    from types import SimpleNamespace

    from openprogram.extensions.mcp import apps, registry
    from openprogram.runtime.permissions.refusal import Decision

    async def run():
        client = _client()
        await client.start()
        monkeypatch.setitem(registry._clients, "counter", client)
        monkeypatch.setattr(apps, "_request_for", lambda session_id, authority: SimpleNamespace())
        monkeypatch.setattr(apps, "_decide", lambda name, req, args: Decision("allow", "MODE_UNRESTRICTED", "mode"))
        try:
            result = await apps.call_from_app("s1", "counter", "increment", {"count": 4, "by": 2}, authority={})
            assert result["structuredContent"] == {"count": 6}
            label = await apps.read_for_app("counter", "counter://label")
            assert label["contents"][0]["text"] == "count"
            with pytest.raises(apps.AppCallRefused) as refused:
                await apps.read_for_app("counter", "file:///etc/hosts")
            assert refused.value.code == "read_failed"
        finally:
            await client.stop()

    asyncio.run(run())


def test_the_view_arrives_before_a_slow_result(registry_snapshot):
    from openprogram.extensions.mcp.adapter import register_remote_tool
    from openprogram.programs._host.runtime import get

    async def run():
        client = _client()
        await client.start()
        try:
            tool = next(t for t in client.tools if t.name == "show_counter")
            agent_tool = get(register_remote_tool(client, tool))
            updates = []
            result = await agent_tool.execute("call-2", {"start": 1, "delay": 1.0}, None, updates.append)
            assert len(updates) == 1, "the view came as progress while the call ran"
            assert "tool_result" not in updates[0].details["mcp_app"]
            assert result.details["mcp_app"]["tool_result"]["structuredContent"] == {"count": 1}
        finally:
            await client.stop()

    asyncio.run(run())


def _apps():
    from openprogram.extensions.mcp import apps

    return apps


@pytest.mark.parametrize("value, expected", [({"answer": "允许", "scope": "once"}, "allow"), (None, "deny")])
def test_the_approval_is_the_conversations_own_card(monkeypatch, tmp_path, value, expected):
    """A real live wait: shown as ``question.asked`` in the conversation and
    answered through ``execution.wait.answer`` / ``decline``, like a turn's."""
    import threading
    import time

    import openprogram.runtime.events as events
    import openprogram.runtime.execution as execution_module
    from openprogram.runtime.execution import AttemptStore, DriverRegistry, RuntimeControlService, submit_wait_command
    from openprogram.runtime.execution.model import ExecutionStatus
    from openprogram.runtime.execution.store import ExecutionStore
    from openprogram.runtime.permissions.authority import owner_authority

    store = ExecutionStore(tmp_path / "runs.db")
    monkeypatch.setattr(execution_module, "default_store", lambda: store)
    frames = []
    monkeypatch.setattr(events, "emit_ws_frame", frames.append)
    outcome = []
    worker = threading.Thread(target=lambda: outcome.append(
        _apps()._ask_approval("s1", "counter", "counter__increment", {"count": 2})))
    worker.start()
    for _ in range(200):
        if frames:
            break
        time.sleep(0.02)
    [frame] = [f for f in frames if f["type"] == "question.asked"]
    card = frame["data"]
    assert card["session_id"] == "s1" and card["kind"] == "approval"
    assert card["tool"] == "counter__increment" and card["args"] == {"count": 2}
    assert "counter view" in card["reason"]
    actor = {**owner_authority("owner/install/0123456789abcdef"), "project_ids": ["default"], "session_ids": ["s1"]}
    service = RuntimeControlService(store, AttemptStore(store), DriverRegistry())
    asyncio.run(submit_wait_command(
        service, action="execution.wait.answer" if value else "execution.wait.decline",
        command_id="test-answer", execution_id=card["execution_id"], expected_version=card["expected_version"],
        actor=actor, wait_id=card["id"], generation=card["wait_generation"], value=value,
    ))
    worker.join(10)
    assert outcome == [expected]
    assert store.get_execution(card["execution_id"]).status is ExecutionStatus.COMPLETED
