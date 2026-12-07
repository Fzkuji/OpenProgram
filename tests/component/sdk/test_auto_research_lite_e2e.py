"""Stdio MCP round-trip and deferred-catalog E2E tests for ``examples/auto_research_lite``."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


def test_auto_research_lite_stdio_mcp_list_tools_and_schema_parity() -> None:
    cli_proc = subprocess.run(
        [sys.executable, "-m", "examples.auto_research_lite.app", "schema"],
        capture_output=True,
        text=True,
        check=True,
    )
    cli_schema = json.loads(cli_proc.stdout)
    cli_by_name = {entry["name"]: entry for entry in cli_schema["commands"]}
    assert set(cli_by_name) == {"search_papers", "build_outline", "check_citations"}

    async def _run() -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "examples.auto_research_lite.app", "serve-mcp"],
            env=dict(os.environ),
        )
        async with stdio_client(server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                listed = await session.list_tools()
                mcp_by_name = {tool.name: tool for tool in listed.tools}
                assert set(mcp_by_name) == {"search_papers", "build_outline", "check_citations"}

                for name, cli_entry in cli_by_name.items():
                    mcp_tool = mcp_by_name[name]
                    assert mcp_tool.inputSchema == cli_entry["inputSchema"]
                    assert mcp_tool.description == cli_entry["description"]
                    assert mcp_tool.meta == cli_entry["_meta"]
                    assert "anthropic/searchHint" in (mcp_tool.meta or {})

                res = await session.call_tool(
                    "search_papers",
                    {"query": "retrieval", "source": "local", "max_results": 2},
                )
                assert res.isError is False
                payload = json.loads(res.content[0].text)
                assert payload["source"] == "local"
                assert payload["count"] >= 1
                assert any(p["id"] == "2005.11401" for p in payload["papers"])
                if hasattr(res, "structuredContent") and res.structuredContent is not None:
                    assert res.structuredContent == payload

                bad = await session.call_tool("search_papers", {})
                assert bad.isError is True

    asyncio.run(_run())


def test_auto_research_lite_three_step_mcp_workflow(tmp_path: Path) -> None:
    papers_file = tmp_path / "searched_papers.json"
    draft_md = tmp_path / "survey_outline.md"

    scripted_outline = {
        "title": "Survey on Tool-Augmented Reasoning",
        "thesis": "Combining reasoning traces with external tool APIs reduces errors.",
        "sections": [
            {
                "heading": "Tool Learning",
                "summary": "Self-supervised demonstrations teach models when to call APIs.",
                "citations": ["2302.04761"],
            },
            {
                "heading": "Reasoning and Acting",
                "summary": "Interleaved reasoning and acting traces improve planning.",
                "citations": ["2210.03629"],
            },
        ],
    }
    scripted_claims = {
        "supported_claims": [
            "Self-supervised demonstrations teach models when to call APIs.",
            "Interleaved reasoning and acting traces improve planning.",
        ],
        "unsupported_claims": [],
    }

    runner_code = (
        "import json, os\n"
        "from openprogram import script_roles\n"
        "import examples.auto_research_lite.app as mod\n"
        "outline = json.loads(os.environ['TEST_OUTLINE_REPLY'])\n"
        "claims = json.loads(os.environ['TEST_CLAIMS_REPLY'])\n"
        "with script_roles({mod.outline_agent: [outline], mod.claim_verifier: [claims]}):\n"
        "    raise SystemExit(mod.app.main(['serve-mcp']))\n"
    )
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    env["TEST_OUTLINE_REPLY"] = json.dumps(scripted_outline)
    env["TEST_CLAIMS_REPLY"] = json.dumps(scripted_claims)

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

                # Step 1: search_papers (local corpus -> saved JSON)
                step1 = await session.call_tool(
                    "search_papers",
                    {
                        "query": "tool reasoning",
                        "max_results": 4,
                        "source": "local",
                        "save_to": str(papers_file),
                    },
                )
                assert step1.isError is False
                search_res = json.loads(step1.content[0].text)
                assert search_res["count"] >= 2
                assert papers_file.is_file()

                # Step 2: build_outline (consumes papers_file -> saved MD + JSON)
                step2 = await session.call_tool(
                    "build_outline",
                    {
                        "topic": "Tool-augmented reasoning",
                        "papers_path": str(papers_file),
                        "max_sections": 3,
                        "save_to": str(draft_md),
                    },
                )
                assert step2.isError is False
                outline_res = json.loads(step2.content[0].text)
                assert outline_res["title"] == scripted_outline["title"]
                assert draft_md.is_file()
                assert draft_md.with_suffix(".json").is_file()

                # Step 3: check_citations (verifies citations + claims against saved papers)
                step3 = await session.call_tool(
                    "check_citations",
                    {
                        "draft_path": str(draft_md),
                        "papers_path": str(papers_file),
                        "verify_claims": True,
                    },
                )
                assert step3.isError is False
                check_res = json.loads(step3.content[0].text)
                assert check_res["passed"] is True
                assert check_res["valid_citations"] == ["2302.04761", "2210.03629"]
                assert check_res["missing_citations"] == []
                assert check_res["claim_verification"] == scripted_claims

    asyncio.run(_run())


def test_auto_research_lite_deferred_catalog_tool_search_and_invoke(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / ".openprogram"
    state_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state_dir)

    scripted_outline = {
        "title": "Tool-Use Mini Survey",
        "thesis": "Tool use expands LLM capabilities.",
        "sections": [
            {
                "heading": "API Invocation",
                "summary": "Gorilla and Toolformer train LMs for API calls.",
                "citations": ["2302.04761", "2305.15334"],
            }
        ],
    }
    runner_code = (
        "import json, os\n"
        "from openprogram import script_roles\n"
        "import examples.auto_research_lite.app as mod\n"
        "outline = json.loads(os.environ['TEST_OUTLINE_REPLY'])\n"
        "with script_roles({mod.outline_agent: [outline]}):\n"
        "    raise SystemExit(mod.app.main(['serve-mcp']))\n"
    )
    cfg_path = state_dir / "mcp_servers.json"
    cfg_path.write_text(
        json.dumps(
            {
                "servers": {
                    "auto_research_lite": {
                        "type": "local",
                        "command": [sys.executable, "-c", runner_code],
                        "env": {
                            "PYTHONPATH": os.getcwd(),
                            "HOME": str(tmp_path),
                            "TEST_OUTLINE_REPLY": json.dumps(scripted_outline),
                        },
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

    expected_names = (
        "auto_research_lite__search_papers",
        "auto_research_lite__build_outline",
        "auto_research_lite__check_citations",
    )
    mcp_registry._loaded = False
    mcp_registry._clients.clear()
    mcp_registry._registered_tool_names.clear()
    before = set(_registry.keys())

    papers_file = tmp_path / "catalog_papers.json"
    outline_file = tmp_path / "catalog_outline.md"

    async def _run() -> None:
        await load_mcp_servers()
        try:
            new_names = set(_registry.keys()) - before
            assert set(expected_names) <= new_names

            search_tool = _registry["auto_research_lite__search_papers"]
            outline_tool = _registry["auto_research_lite__build_outline"]
            check_tool = _registry["auto_research_lite__check_citations"]
            for t in (search_tool, outline_tool, check_tool):
                assert tool_tier(t) is Tier.DEFERRED
                assert getattr(t, "_search_hint", "")

            token = install_turn_tools([search_tool, outline_tool, check_tool, tool_search])
            try:
                res1 = await _tool_search_execute(
                    "search-1",
                    {"select": "search academic papers arxiv"},
                    None,
                    None,
                )
                assert "auto_research_lite__search_papers" in res1.content[0].text
                assert "auto_research_lite__search_papers" in {
                    entry["name"] for entry in res1.details.get("loads", [])
                }

                res2 = await _tool_search_execute(
                    "search-2",
                    {"select": "survey outline"},
                    None,
                    None,
                )
                assert "auto_research_lite__build_outline" in res2.content[0].text
                assert "auto_research_lite__build_outline" in {
                    entry["name"] for entry in res2.details.get("loads", [])
                }

                res3 = await _tool_search_execute(
                    "search-3",
                    {"select": "verify citations"},
                    None,
                    None,
                )
                assert "auto_research_lite__check_citations" in res3.content[0].text
                assert "auto_research_lite__check_citations" in {
                    entry["name"] for entry in res3.details.get("loads", [])
                }

                # Invoke the discovered tools via AgentTool.execute in workflow order.
                exec1 = await search_tool.execute(
                    "invoke-1",
                    {
                        "query": "tool APIs",
                        "max_results": 3,
                        "source": "local",
                        "save_to": str(papers_file),
                    },
                    None,
                    None,
                )
                assert exec1.is_error is False
                assert json.loads(exec1.content[0].text)["count"] >= 2

                exec2 = await outline_tool.execute(
                    "invoke-2",
                    {
                        "topic": "Tool-use LMs",
                        "papers_path": str(papers_file),
                        "max_sections": 2,
                        "save_to": str(outline_file),
                    },
                    None,
                    None,
                )
                assert exec2.is_error is False
                assert json.loads(exec2.content[0].text)["title"] == scripted_outline["title"]

                exec3 = await check_tool.execute(
                    "invoke-3",
                    {
                        "draft_path": str(outline_file),
                        "papers_path": str(papers_file),
                        "verify_claims": False,
                    },
                    None,
                    None,
                )
                assert exec3.is_error is False
                check_payload = json.loads(exec3.content[0].text)
                assert check_payload["passed"] is True
                assert check_payload["valid_citations"] == ["2302.04761", "2305.15334"]
            finally:
                _allowed_tool_names.reset(token)
        finally:
            await shutdown_mcp_servers()
            for name in expected_names:
                _registry.pop(name, None)
            mcp_registry._loaded = False
            mcp_registry._clients.clear()
            mcp_registry._registered_tool_names.clear()

    asyncio.run(_run())
