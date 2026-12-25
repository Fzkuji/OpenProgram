"""Stdio MCP integration and deferred-tool catalog discovery tests for ``App``."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


def test_examples_sdk_app_stdio_mcp_roundtrip_and_schema_parity(tmp_path: Path) -> None:
    doc = tmp_path / "paper.md"
    doc.write_text("OpenProgram App generates CLI flags and MCP tools from one schema.", encoding="utf-8")

    cli_proc = subprocess.run(
        [sys.executable, "-m", "examples.sdk_app.app", "schema"],
        capture_output=True,
        text=True,
        check=True,
    )
    cli_schema = json.loads(cli_proc.stdout)
    cli_tools_by_name = {entry["name"]: entry for entry in cli_schema["commands"]}
    assert set(cli_tools_by_name) == {"summarize", "keyword_stats"}

    async def _run() -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "examples.sdk_app.app", "serve-mcp"],
            env=dict(os.environ),
        )
        async with stdio_client(server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                listed = await session.list_tools()
                mcp_by_name = {tool.name: tool for tool in listed.tools}
                assert set(mcp_by_name) == {"summarize", "keyword_stats"}

                for name, cli_entry in cli_tools_by_name.items():
                    mcp_tool = mcp_by_name[name]
                    assert mcp_tool.inputSchema == cli_entry["inputSchema"]
                    assert mcp_tool.description == cli_entry["description"]
                    assert mcp_tool.meta == cli_entry["_meta"]
                    assert "anthropic/searchHint" in (mcp_tool.meta or {})

                res = await session.call_tool(
                    "keyword_stats",
                    {"path": str(doc), "keywords": ["CLI", "MCP"], "case_sensitive": True},
                )
                assert res.isError is False
                expected_payload = {
                    "path": str(doc),
                    "counts": {"CLI": 1, "MCP": 1},
                    "total_matches": 2,
                }
                assert json.loads(res.content[0].text) == expected_payload
                if hasattr(res, "structuredContent") and res.structuredContent is not None:
                    assert res.structuredContent == expected_payload

                bad = await session.call_tool("keyword_stats", {"path": str(doc)})
                assert bad.isError is True

    asyncio.run(_run())


def test_examples_sdk_app_mcp_agent_command_with_script_roles(tmp_path: Path) -> None:
    doc = tmp_path / "draft.txt"
    doc.write_text("Single-source CLI and MCP tools reduce boilerplate.", encoding="utf-8")

    expected = {
        "summary": "Reduces boilerplate with one schema.",
        "key_points": ["Single source of truth"],
    }
    runner_code = (
        "import json, os\n"
        "from openprogram import script_roles\n"
        "import examples.sdk_app.app as mod\n"
        "payload = json.loads(os.environ['TEST_SCRIPTED_REPLY'])\n"
        "with script_roles({mod.writer: [payload]}):\n"
        "    raise SystemExit(mod.app.main(['serve-mcp']))\n"
    )
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    env["TEST_SCRIPTED_REPLY"] = json.dumps(expected)

    async def _run() -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-c", runner_code],
            env=env,
        )
        async with stdio_client(server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                res = await session.call_tool(
                    "summarize",
                    {"path": str(doc), "max_words": 40},
                )
                assert res.isError is False
                assert json.loads(res.content[0].text) == expected
                if hasattr(res, "structuredContent") and res.structuredContent is not None:
                    assert res.structuredContent == expected

    asyncio.run(_run())


def test_mcp_client_cancellation_stops_cooperative_command(tmp_path: Path) -> None:
    started_marker = tmp_path / "started.txt"
    marker = tmp_path / "cancelled.txt"
    server_script = tmp_path / "cancel_mcp_server.py"
    server_script.write_text(
        "import pathlib, time\n"
        "from openprogram import Cancelled, check_cancelled\n"
        "from openprogram.interfaces.sdk import App\n"
        "app = App('cancel_mcp')\n"
        "@app.command\n"
        "def wait_until_cancelled(started_path: str, marker_path: str) -> str:\n"
        "    '''Wait cooperatively until cancelled.'''\n"
        "    pathlib.Path(started_path).write_text('started', encoding='utf-8')\n"
        "    try:\n"
        "        while True:\n"
        "            check_cancelled()\n"
        "            time.sleep(0.01)\n"
        "    except Cancelled:\n"
        "        pathlib.Path(marker_path).write_text('cancelled', encoding='utf-8')\n"
        "        raise\n"
        "if __name__ == '__main__':\n"
        "    app.run()\n",
        encoding="utf-8",
    )

    async def _run() -> None:
        import mcp.types as mcp_types
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.shared.exceptions import McpError

        server_params = StdioServerParameters(
            command=sys.executable,
            args=[str(server_script), "serve-mcp"],
            env=dict(os.environ),
        )
        async with stdio_client(server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                req_id = session._request_id
                call_task = asyncio.create_task(
                    session.call_tool(
                        "wait_until_cancelled",
                        {
                            "started_path": str(started_marker),
                            "marker_path": str(marker),
                        },
                    )
                )
                for _ in range(100):
                    if started_marker.is_file():
                        break
                    await asyncio.sleep(0.02)
                assert started_marker.is_file()

                await session.send_notification(
                    mcp_types.ClientNotification(
                        mcp_types.CancelledNotification(
                            params=mcp_types.CancelledNotificationParams(
                                requestId=req_id,
                                reason="User cancelled",
                            )
                        )
                    )
                )

                with pytest.raises(McpError):
                    await asyncio.wait_for(call_task, timeout=5.0)

                for _ in range(100):
                    # The file is there, empty, before the word is in it.
                    if marker.is_file() and marker.read_text(encoding="utf-8"):
                        break
                    await asyncio.sleep(0.02)
                assert marker.read_text(encoding="utf-8") == "cancelled"

    asyncio.run(_run())


def test_e2e_worker_mcp_catalog_registers_deferred_and_tool_search_finds(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / ".openprogram"
    state_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state_dir)

    cfg_path = state_dir / "mcp_servers.json"
    cfg_path.write_text(
        json.dumps(
            {
                "servers": {
                    "paper_tools": {
                        "type": "local",
                        "command": [sys.executable, "-m", "examples.sdk_app.app", "serve-mcp"],
                        "enabled": True,
                        "timeout_seconds": 15,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    from openprogram.extensions.mcp import (
        load_mcp_servers,
        registry as mcp_registry,
        shutdown_mcp_servers,
    )
    from openprogram.programs._host.runtime import Tier, _registry, tool_tier
    from openprogram.programs._host.tool_search import (
        _allowed_tool_names,
        _tool_search_execute,
        install_turn_tools,
        tool_search,
    )

    mcp_registry._loaded = False
    mcp_registry._clients.clear()
    mcp_registry._registered_tool_names.clear()
    before = set(_registry.keys())

    async def _run() -> None:
        await load_mcp_servers()
        try:
            new_names = set(_registry.keys()) - before
            assert {"paper_tools__summarize", "paper_tools__keyword_stats"} <= new_names

            summarize_tool = _registry["paper_tools__summarize"]
            stats_tool = _registry["paper_tools__keyword_stats"]
            assert tool_tier(summarize_tool) is Tier.DEFERRED
            assert tool_tier(stats_tool) is Tier.DEFERRED
            assert getattr(summarize_tool, "_search_hint", "") == "Summarize a local text or markdown document."
            assert getattr(stats_tool, "_search_hint", "") == "Count keyword occurrences in a local text file."

            token = install_turn_tools([summarize_tool, stats_tool, tool_search])
            try:
                res = await _tool_search_execute(
                    "call-search-1",
                    {"select": "summarize document"},
                    None,
                    None,
                )
                assert "paper_tools__summarize" in res.content[0].text
                loaded1 = {entry["name"] for entry in res.details.get("loads", [])}
                assert "paper_tools__summarize" in loaded1

                res2 = await _tool_search_execute(
                    "call-search-2",
                    {"select": "keyword occurrences"},
                    None,
                    None,
                )
                assert "paper_tools__keyword_stats" in res2.content[0].text
                loaded2 = {entry["name"] for entry in res2.details.get("loads", [])}
                assert "paper_tools__keyword_stats" in loaded2
            finally:
                _allowed_tool_names.reset(token)
        finally:
            await shutdown_mcp_servers()
            for name in ("paper_tools__summarize", "paper_tools__keyword_stats"):
                _registry.pop(name, None)
            mcp_registry._loaded = False
            mcp_registry._clients.clear()
            mcp_registry._registered_tool_names.clear()

    asyncio.run(_run())
