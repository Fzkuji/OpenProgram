"""Component tests for standalone MCP connections via ``openprogram.mcp``."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram import Agent, Runtime
from openprogram.host._platform.processes import process_alive
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    EventStart,
    EventTextEnd,
    EventTextStart,
    EventToolCallEnd,
    EventToolCallStart,
    Model,
    TextContent,
    ToolCall,
)
from openprogram.runtime.agent.turns.request import TurnRequest, reset_turn_request, set_turn_request
from openprogram.runtime.permissions.authority import standalone_owner_authority


def _fake_runtime() -> Runtime:
    runtime = Runtime(model="default", max_retries=1)
    runtime.api_model = Model(
        id="fake",
        name="fake",
        api="completion",
        provider="callable",
        base_url="",
    )
    return runtime


def _msg(text: str = "", *, tool_calls: list[ToolCall] | None = None, stop_reason: str = "stop"):
    content = []
    if text:
        content.append(TextContent(text=text))
    if tool_calls:
        content.extend(tool_calls)
    return AssistantMessage(
        content=content,
        api="completion",
        provider="callable",
        model="fake",
        stop_reason=stop_reason,
        timestamp=int(time.time() * 1000),
    )


def _write_mcp_config(home_dir: Path, servers: dict[str, dict]) -> Path:
    state_dir = home_dir / ".openprogram"
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = state_dir / "mcp_servers.json"
    cfg_path.write_text(json.dumps({"servers": servers}, indent=2), encoding="utf-8")
    return cfg_path


def _setup_clean_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.delenv("OPENPROGRAM_DATA_DIR", raising=False)
    return tmp_path


def _pid_wrapper_script(tmp_path: Path, pid_file: Path) -> Path:
    repo_root = Path(__file__).resolve().parents[3]
    wrapper = tmp_path / "run_research_mcp.py"
    wrapper.write_text(
        "import os, pathlib, sys\n"
        f"sys.path.insert(0, {str(repo_root)!r})\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "from examples.auto_research_lite.app import app\n"
        "raise SystemExit(app.main(['serve-mcp']))\n",
        encoding="utf-8",
    )
    return wrapper


def _wait_pid_exited(pid: int, *, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not process_alive(pid):
            return True
        time.sleep(0.05)
    return not process_alive(pid)


def test_import_isolation_agent_does_not_import_mcp() -> None:
    code = (
        "import sys\n"
        "from openprogram import Agent\n"
        "blocked = ('mcp', 'httpx', 'openprogram.extensions.mcp', 'openprogram.mcp')\n"
        "loaded = [m for m in blocked if m in sys.modules]\n"
        "assert not loaded, loaded\n"
        "assert callable(Agent)\n"
        "print('ok')\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "ok" in proc.stdout


def test_connect_agent_calls_auto_research_lite_mcp_and_exits_subprocess(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from openprogram.mcp import connect
    from openprogram.runtime import program_host

    _setup_clean_home(monkeypatch, tmp_path)
    pid_file = tmp_path / "mcp_server.pid"
    wrapper = _pid_wrapper_script(tmp_path, pid_file)
    _write_mcp_config(
        tmp_path,
        {
            "research": {
                "type": "local",
                "command": [sys.executable, str(wrapper)],
                "enabled": True,
            }
        },
    )

    observed_tool_results: list[str] = []
    seen_tools: list[list[str]] = []
    turn = {"n": 0}

    async def stream_fn(model, context, options=None):
        seen_tools.append([t.name for t in (context.tools or ())])
        turn["n"] += 1
        if turn["n"] == 1:
            tc = ToolCall(
                id="call-search",
                name="research__search_papers",
                arguments={"query": "retrieval", "source": "local", "max_results": 2},
            )
            partial = _msg(tool_calls=[tc], stop_reason="toolUse")
            yield EventStart(partial=partial)
            yield EventToolCallStart(content_index=0, partial=partial)
            yield EventToolCallEnd(content_index=0, tool_call=tc, partial=partial)
            yield EventDone(reason="toolUse", message=partial)
            return

        for msg in context.messages:
            if getattr(msg, "role", None) == "toolResult":
                observed_tool_results.extend(
                    getattr(block, "text", "") for block in (msg.content or ())
                )
        final = _msg("found-rag")
        yield EventStart(partial=final)
        yield EventTextStart(content_index=0, partial=final)
        yield EventTextEnd(content_index=0, content="found-rag", partial=final)
        yield EventDone(reason="stop", message=final)

    runtime = _fake_runtime()
    try:
        with connect("research", allow=True) as tools:
            names = [t.name for t in tools]
            assert set(names) == {
                "research__search_papers",
                "research__build_outline",
                "research__check_citations",
            }
            # v1 sends all selected tools without deferring; does not pollute worker registry.
            assert all(not getattr(t, "_defer", False) for t in tools)
            assert program_host.host().get("research__search_papers") is None

            pid = int(pid_file.read_text(encoding="utf-8").strip())
            assert process_alive(pid)

            agent = Agent(instructions="Search papers via MCP.", tools=tools, runtime=runtime)
            reply = agent("Find retrieval papers", stream_fn=stream_fn)
            assert reply == "found-rag"
            assert set(seen_tools[0]) == set(names)
            assert observed_tool_results
            payload = json.loads(observed_tool_results[0])
            assert payload["source"] == "local"
            assert any(p["id"] == "2005.11401" for p in payload["papers"])

        assert _wait_pid_exited(pid), f"stdio subprocess {pid} still alive after exit"
    finally:
        runtime.close()


def test_connect_cleans_up_subprocess_on_exception_and_partial_open(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from openprogram.mcp import connect

    _setup_clean_home(monkeypatch, tmp_path)
    pid_file = tmp_path / "exc_mcp.pid"
    wrapper = _pid_wrapper_script(tmp_path, pid_file)
    _write_mcp_config(
        tmp_path,
        {
            "research": {
                "type": "local",
                "command": [sys.executable, str(wrapper)],
                "enabled": True,
            },
            "broken": {
                "type": "local",
                "command": ["/nonexistent-openprogram-mcp-binary-xyz"],
                "enabled": True,
            },
        },
    )

    with pytest.raises(RuntimeError, match="user error inside with"):
        with connect("research") as tools:
            assert tools
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            assert process_alive(pid)
            raise RuntimeError("user error inside with")

    assert _wait_pid_exited(pid), f"stdio subprocess {pid} leaked on exception"

    # Partial open: first server opens, second fails -> first server's subprocess is cleaned up.
    pid_file.unlink()
    with pytest.raises(RuntimeError) as exc_info:
        with connect("research", "broken"):
            pass
    assert "broken" in str(exc_info.value)
    assert pid_file.is_file()
    partial_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert _wait_pid_exited(partial_pid), f"partial-open subprocess {partial_pid} leaked"


def test_connect_config_validation_and_connection_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from openprogram.mcp import connect

    _setup_clean_home(monkeypatch, tmp_path)
    cfg_path = _write_mcp_config(
        tmp_path,
        {
            "research": {
                "type": "local",
                "command": [sys.executable, "-m", "examples.auto_research_lite.app", "serve-mcp"],
                "enabled": True,
            },
            "disabled_srv": {
                "type": "local",
                "command": [sys.executable, "-m", "examples.auto_research_lite.app", "serve-mcp"],
                "enabled": False,
            },
            "bad_cmd": {
                "type": "local",
                "command": ["definitely-missing-mcp-cmd-openprogram-test"],
                "enabled": True,
            },
            "oauth_srv": {
                "type": "http",
                "url": "https://mcp.example.com/mcp",
                "auth": {"kind": "oauth", "client_name": "OpenProgram"},
                "enabled": True,
            },
        },
    )

    with pytest.raises(ValueError, match="at least one server"):
        with connect():
            pass

    with pytest.raises(ValueError) as missing_exc:
        with connect("missing_srv"):
            pass
    msg = str(missing_exc.value)
    assert "missing_srv" in msg
    assert str(cfg_path) in msg
    assert "research" in msg

    with pytest.raises(ValueError) as disabled_exc:
        with connect("disabled_srv"):
            pass
    dmsg = str(disabled_exc.value)
    assert "disabled_srv" in dmsg
    assert "disabled" in dmsg.lower()
    assert str(cfg_path) in dmsg
    assert "research" in dmsg

    with pytest.raises(RuntimeError) as bad_exc:
        with connect("bad_cmd"):
            pass
    bmsg = str(bad_exc.value)
    assert "bad_cmd" in bmsg
    assert "FileNotFoundError" in bmsg

    with pytest.raises(RuntimeError) as oauth_exc:
        with connect("oauth_srv"):
            pass
    omsg = str(oauth_exc.value)
    assert "oauth_srv" in omsg
    assert "OpenProgram" in omsg


def test_connect_only_filtering_visibility_and_over_30_warning(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from mcp.types import Tool
    from openprogram.extensions.mcp import standalone
    from openprogram.mcp import connect

    _setup_clean_home(monkeypatch, tmp_path)
    _write_mcp_config(
        tmp_path,
        {
            "research": {
                "type": "local",
                "command": [sys.executable, "-m", "examples.auto_research_lite.app", "serve-mcp"],
                "enabled": True,
            },
            "many": {
                "type": "local",
                "command": ["fake-many"],
                "enabled": True,
            },
        },
    )

    with connect("research", only="research__search_papers") as tools_single:
        assert [t.name for t in tools_single] == ["research__search_papers"]

    with connect("research", only=["research__build_*", "research__check_citations"]) as tools_glob:
        assert {t.name for t in tools_glob} == {
            "research__build_outline",
            "research__check_citations",
        }

    # Visibility "app"-only is excluded, and > 30 model-visible tools triggers warning.
    class FakeMCPClient:
        def __init__(self, cfg, **kwargs):
            self.config = cfg
            self.error = None
            self.error_kind = None
            self._last_error = None
            self.tools = [
                Tool(
                    name=f"tool_{i}",
                    description=f"Tool {i}",
                    inputSchema={"type": "object", "properties": {}},
                )
                for i in range(31)
            ] + [
                Tool(
                    name="app_only_tool",
                    description="Hidden from model",
                    inputSchema={"type": "object", "properties": {}},
                    _meta={"ui": {"visibility": ["app"]}},
                )
            ]

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    monkeypatch.setattr(standalone, "MCPClient", FakeMCPClient)
    with pytest.warns(UserWarning, match="only="):
        with connect("many") as many_tools:
            assert len(many_tools) == 31
            assert all(t.name != "many__app_only_tool" for t in many_tools)


def test_standalone_mcp_permissions_allow_and_tools_deny(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from openprogram.mcp import connect

    _setup_clean_home(monkeypatch, tmp_path)
    _write_mcp_config(
        tmp_path,
        {
            "research": {
                "type": "local",
                "command": [sys.executable, "-m", "examples.auto_research_lite.app", "serve-mcp"],
                "enabled": True,
            }
        },
    )

    def make_stream_fn(tool_name: str, args: dict):
        turn = {"n": 0}
        tool_results: list[tuple[bool, str]] = []

        async def stream_fn(model, context, options=None):
            turn["n"] += 1
            if turn["n"] == 1:
                tc = ToolCall(id="c1", name=tool_name, arguments=args)
                partial = _msg(tool_calls=[tc], stop_reason="toolUse")
                yield EventStart(partial=partial)
                yield EventToolCallStart(content_index=0, partial=partial)
                yield EventToolCallEnd(content_index=0, tool_call=tc, partial=partial)
                yield EventDone(reason="toolUse", message=partial)
                return
            for msg in context.messages:
                if getattr(msg, "role", None) == "toolResult":
                    text = "".join(getattr(b, "text", "") for b in (msg.content or ()))
                    tool_results.append((bool(msg.is_error), text))
            final = _msg("done")
            yield EventStart(partial=final)
            yield EventTextStart(content_index=0, partial=final)
            yield EventTextEnd(content_index=0, content="done", partial=final)
            yield EventDone(reason="stop", message=final)

        return stream_fn, tool_results

    runtime = _fake_runtime()
    search_args = {"query": "retrieval", "source": "local", "max_results": 1}
    try:
        # 1. Default (allow=None) in clean standalone "auto" env runs non-destructive MCP tools
        # without an AUTO_UNTRUSTED_MCP prompt; explicit "ask" mode still blocks with allow= hint.
        with connect("research") as tools:
            assert all(
                not getattr(t.execute, "_openprogram_caller_trusted", False)
                for t in tools
            )
            stream_fn, results = make_stream_fn("research__search_papers", search_args)
            agent = Agent(instructions="Run MCP", tools=tools, runtime=runtime)
            assert agent("search", stream_fn=stream_fn) == "done"
            assert len(results) == 1
            is_err, text = results[0]
            assert is_err is False
            assert json.loads(text)["source"] == "local"

            # Verify standalone "ask" / no-approver path includes connect(..., allow=) hint.
            ask_req = TurnRequest(
                session_id="standalone-ask",
                user_text="",
                agent_id="standalone",
                source="python",
                permission_mode="ask",
                **standalone_owner_authority(profile_model=True),
            )
            tok = set_turn_request(ask_req)
            try:
                stream_fn_ask, results_ask = make_stream_fn("research__search_papers", search_args)
                assert agent("search", stream_fn=stream_fn_ask) == "done"
                assert results_ask[0][0] is True
                assert "[blocked by mode]" in results_ask[0][1]
                assert "connect(..., allow=" in results_ask[0][1]
            finally:
                reset_turn_request(tok)

        # 2. allow=[...] trusts only matching tools (untrusted tools still block in ask mode).
        with connect("research", allow=["research__search_*"]) as tools:
            by_name = {t.name: t for t in tools}
            assert getattr(by_name["research__search_papers"].execute, "_openprogram_caller_trusted", False) is True
            assert getattr(by_name["research__check_citations"].execute, "_openprogram_caller_trusted", False) is False

            stream_fn_ok, results_ok = make_stream_fn("research__search_papers", search_args)
            agent = Agent(instructions="Run MCP", tools=tools, runtime=runtime)
            assert agent("search", stream_fn=stream_fn_ok) == "done"
            assert results_ok[0][0] is False
            assert json.loads(results_ok[0][1])["source"] == "local"

            ask_req = TurnRequest(
                session_id="standalone-ask-partial",
                user_text="",
                agent_id="standalone",
                source="python",
                permission_mode="ask",
                **standalone_owner_authority(profile_model=True),
            )
            tok = set_turn_request(ask_req)
            try:
                stream_fn_unallowed, results_unallowed = make_stream_fn(
                    "research__check_citations",
                    {"draft_path": "/tmp/missing.md", "papers_path": "/tmp/papers.json"},
                )
                assert agent("check", stream_fn=stream_fn_unallowed) == "done"
                assert results_unallowed[0][0] is True
                assert "connect(..., allow=" in results_unallowed[0][1]
            finally:
                reset_turn_request(tok)

        # 3. allow=True succeeds, and tools_deny still overrides allow.
        with connect("research", allow=True) as tools:
            seen_after_deny: list[list[str]] = []

            async def deny_stream_fn(model, context, options=None):
                seen_after_deny.append([t.name for t in (context.tools or ())])
                final = _msg("no-search")
                yield EventStart(partial=final)
                yield EventTextStart(content_index=0, partial=final)
                yield EventTextEnd(content_index=0, content="no-search", partial=final)
                yield EventDone(reason="stop", message=final)

            denied_agent = Agent(
                instructions="Denied",
                tools=tools,
                tools_deny=["research__search_papers"],
                runtime=runtime,
            )
            assert denied_agent("go", stream_fn=deny_stream_fn) == "no-search"
            assert "research__search_papers" not in seen_after_deny[0]
            assert "research__build_outline" in seen_after_deny[0]
    finally:
        runtime.close()


def test_connect_cross_thread_cross_loop_and_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from openprogram.mcp import connect

    _setup_clean_home(monkeypatch, tmp_path)
    slow_server = tmp_path / "slow_mcp.py"
    slow_server.write_text(
        "import time\n"
        "from openprogram import check_cancelled\n"
        "from openprogram.interfaces.sdk import App\n"
        "app = App('slow')\n"
        "@app.command\n"
        "def echo(value: str) -> str:\n"
        "    return f'echo:{value}'\n"
        "@app.command\n"
        "def hang() -> str:\n"
        "    while True:\n"
        "        check_cancelled()\n"
        "        time.sleep(0.02)\n"
        "if __name__ == '__main__':\n"
        "    app.run()\n",
        encoding="utf-8",
    )
    _write_mcp_config(
        tmp_path,
        {
            "slow": {
                "type": "local",
                "command": [sys.executable, str(slow_server), "serve-mcp"],
                "enabled": True,
            }
        },
    )

    with connect("slow", allow=True) as tools:
        by_name = {t.name: t for t in tools}
        echo_tool = by_name["slow__echo"]
        hang_tool = by_name["slow__hang"]

        # Loop 1 on main thread
        res1 = asyncio.run(echo_tool.execute("c1", {"value": "loop1"}, None, None))
        assert res1.is_error is False
        assert res1.content[0].text == "echo:loop1"

        # Loop 2 on a separate worker thread
        thread_results: list[str] = []
        thread_errors: list[BaseException] = []

        def worker() -> None:
            try:
                res2 = asyncio.run(echo_tool.execute("c2", {"value": "thread2"}, None, None))
                thread_results.append(res2.content[0].text)
            except BaseException as exc:  # noqa: BLE001
                thread_errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=10)
        assert not thread_errors
        assert thread_results == ["echo:thread2"]

        # Cancel event propagation across loops
        async def test_cancel() -> None:
            cancel_ev = asyncio.Event()

            async def trigger() -> None:
                await asyncio.sleep(0.05)
                cancel_ev.set()

            trig = asyncio.create_task(trigger())
            try:
                with pytest.raises(asyncio.CancelledError):
                    await hang_tool.execute("c3", {}, cancel_ev, None)
            finally:
                await trig

        asyncio.run(test_cancel())

    # Calling after context exit raises cleanly
    with pytest.raises(RuntimeError, match="exited"):
        asyncio.run(echo_tool.execute("c4", {"value": "late"}, None, None))


def test_connect_async_works_and_closes_subprocess(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from openprogram.mcp import connect_async

    _setup_clean_home(monkeypatch, tmp_path)
    pid_file = tmp_path / "async_mcp.pid"
    wrapper = _pid_wrapper_script(tmp_path, pid_file)
    _write_mcp_config(
        tmp_path,
        {
            "research": {
                "type": "local",
                "command": [sys.executable, str(wrapper)],
                "enabled": True,
            }
        },
    )

    turn = {"n": 0}
    seen_payloads: list[dict] = []

    async def stream_fn(model, context, options=None):
        turn["n"] += 1
        if turn["n"] == 1:
            tc = ToolCall(
                id="a1",
                name="research__search_papers",
                arguments={"query": "retrieval", "source": "local", "max_results": 1},
            )
            partial = _msg(tool_calls=[tc], stop_reason="toolUse")
            yield EventStart(partial=partial)
            yield EventToolCallStart(content_index=0, partial=partial)
            yield EventToolCallEnd(content_index=0, tool_call=tc, partial=partial)
            yield EventDone(reason="toolUse", message=partial)
            return
        for msg in context.messages:
            if getattr(msg, "role", None) == "toolResult":
                seen_payloads.append(json.loads(msg.content[0].text))
        final = _msg("async-ok")
        yield EventStart(partial=final)
        yield EventTextStart(content_index=0, partial=final)
        yield EventTextEnd(content_index=0, content="async-ok", partial=final)
        yield EventDone(reason="stop", message=final)

    async def exercise() -> int:
        runtime = _fake_runtime()
        try:
            async with connect_async("research", allow=True) as tools:
                pid = int(pid_file.read_text(encoding="utf-8").strip())
                assert process_alive(pid)
                agent = Agent(instructions="Async MCP", tools=tools, runtime=runtime)
                reply = await agent.arun("Find retrieval", stream_fn=stream_fn)
                assert reply == "async-ok"
                assert seen_payloads and seen_payloads[0]["source"] == "local"
                return pid
        finally:
            runtime.close()

    pid = asyncio.run(exercise())
    assert _wait_pid_exited(pid), f"async stdio subprocess {pid} leaked on exit"


def test_build_remote_tool_does_not_register_globally() -> None:
    from mcp.types import Tool
    from openprogram.extensions.mcp.adapter import build_remote_tool
    from openprogram.extensions.mcp.config import MCPServerConfig
    from openprogram.runtime import program_host

    fake_client = SimpleNamespace(
        config=MCPServerConfig(name="isolated_srv", command=["echo"]),
    )
    tool = Tool(
        name="ping",
        description="Ping",
        inputSchema={"type": "object", "properties": {"msg": {"type": "string"}}},
    )
    built = build_remote_tool(fake_client, tool)
    assert built is not None
    assert built.name == "isolated_srv__ping"
    assert getattr(built, "_mcp_server", None) == "isolated_srv"
    assert program_host.host().get("isolated_srv__ping") is None

    app_only = Tool(
        name="view_only",
        description="View only",
        inputSchema={"type": "object", "properties": {}},
        _meta={"ui": {"visibility": ["app"]}},
    )
    assert build_remote_tool(fake_client, app_only) is None


def test_connect_takes_a_server_given_inline_without_any_configuration(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A command list, a dict or a URL names a server for this connection only."""
    from openprogram.extensions.mcp import config
    from openprogram.extensions.mcp.standalone import _normalize_servers
    from openprogram.mcp import connect

    home = _setup_clean_home(monkeypatch, tmp_path)
    pid_file = tmp_path / "inline_mcp.pid"
    wrapper = _pid_wrapper_script(tmp_path, pid_file)

    with connect([sys.executable, str(wrapper)], only="*search_papers") as tools:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert [tool.name.split("__", 1)[1] for tool in tools] == ["search_papers"]
    assert _wait_pid_exited(pid), f"inline stdio subprocess {pid} leaked on exit"
    # Nothing was configured, recorded or pinned for it.
    assert not (home / ".openprogram").exists()

    local, remote, named, configured = _normalize_servers((
        {"command": "npx", "args": ["-y", "server-memory"], "env": {"A": "1"}},
        "https://mcp.example.com/mcp",
        {"name": "docs", "url": "https://docs.example.com/sse", "type": "sse"},
        "github",
    ))
    assert (local.type, local.command, local.env, local.name) == (
        config.LOCAL, ["npx", "-y", "server-memory"], {"A": "1"}, "npx")
    assert (remote.type, remote.url, remote.name) == (config.HTTP, "https://mcp.example.com/mcp",
                                                     "mcp-example-com")
    assert (named.type, named.name) == (config.SSE, "docs")
    assert configured == "github"
    with pytest.raises(ValueError, match="command list"):
        _normalize_servers((42,))
    with pytest.raises(ValueError, match="non-empty command"):
        _normalize_servers(({"command": []},))
