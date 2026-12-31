"""Contract tests for explicit host-declared tool defaults (WP1).

Every host entry point (Worker conversation turns via ``TurnBindings``,
Program entries via ``bind_entry``/``bind_site`` and the ``program`` tool,
CLI REPL and ``programs run``, MCP ``prompt_send`` and ``tool_call``, and
``session_context``) explicitly declares its default toolset via
``host_tool_default`` so internal calls resolve ``> 0`` tools.

Standalone embedded scripts (including after accessing ``TurnResult`` or
``ChatAgent``, or inside ``execution_scope`` / ``create_runtime``) never bind
a host default and always resolve ``0`` tools unless ``tools=`` or
``toolset=`` is passed explicitly.
"""
from __future__ import annotations

import asyncio
import io
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import openprogram
from openprogram import Agent, Runtime, create_runtime
from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    EventDone,
    EventStart,
    EventTextEnd,
    EventTextStart,
    Model,
    TextContent,
)
from openprogram.runtime.agent import engine_link
from openprogram.runtime.agent.runtime.shared import _current_instructions, _current_stream_fn
from openprogram.runtime.agent.scopes.runtime import execution_scope, runtime_scope
from openprogram.runtime.agent.scopes.site import bind_entry, bind_site
from openprogram.runtime.agent.tool_defaults import _host_default_toolset, host_tool_default
from openprogram.runtime.agent.turns.request import (
    TurnRequest,
    reset_turn_request,
    set_turn_request,
)
from openprogram.runtime.context.scope import CallSite, SiteFrame
from openprogram.runtime.context.session_database import SessionDB
from openprogram.state.store import SessionStore, _current_turn_id, session_scope


def _fake_model() -> Model:
    return Model(
        id="fake",
        name="fake",
        api="completion",
        provider="callable",
        base_url="",
    )


def _fake_runtime() -> Runtime:
    runtime = Runtime(model="default")
    runtime.api_model = _fake_model()
    return runtime


def _stream_capturing(seen_tools: list[list[str]]):
    async def stream_fn(model, context, options=None):
        seen_tools.append([t.name for t in (context.tools or ())])
        final = AssistantMessage(
            content=[TextContent(text="ok")],
            api="completion",
            provider="callable",
            model="fake",
            stop_reason="stop",
            timestamp=int(time.time() * 1000),
        )
        yield EventStart(partial=final)
        yield EventTextStart(content_index=0, partial=final)
        yield EventTextEnd(content_index=0, content="ok", partial=final)
        yield EventDone(reason="stop", message=final)

    return stream_fn


def test_standalone_scripts_resolve_zero_tools_even_after_engine_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openprogram.runtime.conversation import ChatAgent, TurnResult
    assert TurnResult is not None
    assert ChatAgent is not None
    assert engine_link.current() is not None
    assert _host_default_toolset.get() is None

    monkeypatch.setattr(
        "openprogram.models.providers.get_model",
        lambda _p, _m: _fake_model(),
    )
    created = create_runtime(provider="callable", model="fake")
    runtime = _fake_runtime()
    store = SessionStore(root_path=str(tmp_path / "sessions"))
    store.create_session("standalone-s", agent_id="standalone")
    seen_tools: list[list[str]] = []
    try:
        assert created._resolve_request_tools(created.api_model)[0] is None
        assert runtime._resolve_request_tools(runtime.api_model)[0] is None

        Agent(instructions="Standalone.", runtime=runtime)(
            "hello", stream_fn=_stream_capturing(seen_tools)
        )
        assert seen_tools == [[]]

        with execution_scope(runtime=runtime):
            assert runtime._resolve_request_tools(runtime.api_model)[0] is None
        with runtime_scope(runtime=runtime):
            assert runtime._resolve_request_tools(runtime.api_model)[0] is None
        with session_scope(store, "standalone-s"):
            assert runtime._resolve_request_tools(runtime.api_model)[0] is None

        # Bare TurnRequest or _current_turn_id without a host binding does not guess tools.
        req_tok = set_turn_request(
            TurnRequest(session_id="s", user_text="u", agent_id="main", source="web")
        )
        try:
            assert runtime._resolve_request_tools(runtime.api_model)[0] is None
        finally:
            reset_turn_request(req_tok)

        tid_tok = _current_turn_id.set("turn-bare")
        try:
            assert runtime._resolve_request_tools(runtime.api_model)[0] is None
        finally:
            _current_turn_id.reset(tid_tok)
    finally:
        store.close()
        runtime.close()
        created.close()


def test_worker_turn_bindings_grants_default_tools_and_resets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openprogram.runtime.conversation.turn_runtime.turn_context import TurnBindings
    from openprogram.runtime.permissions.authority import local_owner_authority

    db = SessionDB(tmp_path / "sessions.sqlite")
    db.create_session("worker-s", "main")
    monkeypatch.setattr(
        "openprogram.runtime.conversation.turn_runtime._load_agent_profile",
        lambda _aid: {"id": "main", "model": "callable/fake"},
    )
    monkeypatch.setattr(
        "openprogram.runtime.conversation.session_settings.session_model.ensure_session_chat_model",
        lambda _sid, _aid: ("callable", "fake"),
    )
    monkeypatch.setattr(
        "openprogram.runtime.conversation.turn_runtime._resolve_model",
        lambda _p, _o: _fake_model(),
    )

    runtime = _fake_runtime()
    try:
        req = TurnRequest(
            session_id="worker-s",
            user_text="hi",
            agent_id="main",
            source="web",
            **local_owner_authority(),
        )
        bindings = TurnBindings.bind(
            req=req,
            assistant_msg_id="m_reply",
            db=db,
            snapshot_project_baseline=False,
        )
        try:
            assert _host_default_toolset.get() == "full"
            resolved, _ = runtime._resolve_request_tools(runtime.api_model)
            assert resolved is not None and len(resolved) > 0

            seen_tools: list[list[str]] = []
            Agent(instructions="Worker.", runtime=runtime)(
                "ping", stream_fn=_stream_capturing(seen_tools)
            )
            assert len(seen_tools[0]) > 0

            # Its own instructions are its whole prompt, which names the tools it can load.
            offered, _ = runtime._resolve_request_tools(runtime.api_model)
            instructions = _current_instructions.set("Worker.")
            try:
                with runtime_scope(runtime), bind_site(CallSite((SiteFrame("f", "doc", "m"),))):
                    _role, prompt = runtime._compose_system_prompt(offered)
            finally:
                _current_instructions.reset(instructions)
            assert prompt.startswith("Worker.\n\n") and "web_fetch" in prompt

            # Explicit opt-out still wins inside a host binding.
            Agent(instructions="Text only.", tools=[], runtime=runtime)(
                "ping", stream_fn=_stream_capturing(seen_tools)
            )
            assert seen_tools[1] == []
        finally:
            bindings.release()

        assert _host_default_toolset.get() is None
        assert runtime._resolve_request_tools(runtime.api_model)[0] is None
    finally:
        runtime.close()


def test_program_entry_and_site_bindings_grant_default_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.programs.tools.runtime import program as program_tool

    runtime = _fake_runtime()
    try:
        def _entry():
            return None

        with bind_entry(_entry):
            assert _host_default_toolset.get() == "full"
            tools, _ = runtime._resolve_request_tools(runtime.api_model)
            assert tools is not None and len(tools) > 0

        assert _host_default_toolset.get() is None

        # Non-None CallSite binds host default; None CallSite leaves standalone 0 tools.
        site = CallSite(
            frames=(SiteFrame(name="f", doc="doc", module="m", function=_entry),),
            entry=None,
        )
        with bind_site(site):
            assert _host_default_toolset.get() == "full"
            tools, _ = runtime._resolve_request_tools(runtime.api_model)
            assert tools is not None and len(tools) > 0
        assert _host_default_toolset.get() is None

        with bind_site(None):
            assert _host_default_toolset.get() is None
            assert runtime._resolve_request_tools(runtime.api_model)[0] is None

        # Respect explicit "none" host binding inside bind_site.
        with host_tool_default("none"), bind_site(site):
            assert _host_default_toolset.get() == "none"
            assert runtime._resolve_request_tools(runtime.api_model)[0] is None

        # `packages._bound_entry` wraps registered Program entries with bind_entry.
        from openprogram.programs._host.packages import _bound_entry

        bound_counts: list[int] = []

        def _pkg_fn():
            tools, _ = runtime._resolve_request_tools(runtime.api_model)
            bound_counts.append(len(tools or ()))
            return "pkg-ok"

        assert _bound_entry(_pkg_fn, _pkg_fn, owner="test.pkg")() == "pkg-ok"
        assert bound_counts and bound_counts[0] > 0
        assert _host_default_toolset.get() is None

        # `program` tool execution also enters with host_tool_default("full").
        observed_inside_program: list[int] = []

        async def _fake_program_execute(call_id, args, cancel, on_update):
            tools, _ = runtime._resolve_request_tools(runtime.api_model)
            observed_inside_program.append(len(tools or ()))
            return AgentToolResult(content=[TextContent(text="program-ok")])

        fake_entry_tool = AgentTool(
            name="demo_prog",
            label="demo_prog",
            description="demo program",
            parameters={"type": "object", "properties": {}},
            execute=_fake_program_execute,
        )
        monkeypatch.setattr(
            program_tool, "_program_entries", lambda: {"demo_prog": fake_entry_tool}
        )
        result = asyncio.run(program_tool.execute(program="demo_prog"))
        assert result.content[0].text == "program-ok"
        assert observed_inside_program and observed_inside_program[0] > 0
        assert _host_default_toolset.get() is None
    finally:
        runtime.close()


def test_cli_repl_and_programs_run_bind_host_tool_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rich.console import Console

    from openprogram.interfaces.cli.commands.capabilities.programs import _cmd_run
    from openprogram.interfaces.cli.repl.turn import _run_turn_with_history

    db = SessionDB(tmp_path / "sessions.sqlite")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(
        "openprogram.runtime.context.prompt_assembly.components.build_system_prompt",
        lambda _agent: "",
    )
    monkeypatch.setattr(
        "openprogram.models.providers.streaming.background_llm.build_background_llm",
        lambda: None,
    )

    seen_tools: list[list[str]] = []
    observed_host_default: list[str | None] = []
    rt = _fake_runtime()
    monkeypatch.setattr(
        "openprogram.runtime.agent_registry.runtime_registry.get_runtime_for",
        lambda _agent: rt,
    )

    async def capture_stream(model, context, options=None):
        observed_host_default.append(_host_default_toolset.get())
        async for ev in _stream_capturing(seen_tools)(model, context, options):
            yield ev

    token = _current_stream_fn.set(capture_stream)
    try:
        _run_turn_with_history(SimpleNamespace(id="main"), "cli-1", "hi")
        console = Console(file=io.StringIO(), force_terminal=False)
        _run_turn_with_history(SimpleNamespace(id="main"), "cli-2", "hi", console=console)
        _run_turn_with_history(
            SimpleNamespace(id="chat-only", tools={"mode": "none"}), "cli-3", "hi"
        )
    finally:
        _current_stream_fn.reset(token)
        rt.close()

    assert observed_host_default == ["full", "full", "none"]
    assert len(seen_tools[0]) > 0
    assert len(seen_tools[1]) > 0
    assert seen_tools[2] == []
    assert _host_default_toolset.get() is None

    # CLI `openprogram programs run <name>` binds host_tool_default("full").
    cli_prog_tools: list[int] = []
    rt2 = _fake_runtime()

    def _cli_entry():
        tools, _ = rt2._resolve_request_tools(rt2.api_model)
        cli_prog_tools.append(len(tools or ()))
        return "cli-prog-ok"

    monkeypatch.setattr(
        "openprogram.interfaces.cli.commands.capabilities.programs._get_runtime",
        lambda _p, _m: rt2,
    )
    monkeypatch.setattr(
        "openprogram.programs.resolve_function_module",
        lambda _name: SimpleNamespace(sample_cli_prog=_cli_entry),
    )
    try:
        _cmd_run("sample_cli_prog", [])
    finally:
        rt2.close()

    assert cli_prog_tools and cli_prog_tools[0] > 0
    assert _host_default_toolset.get() is None


def test_mcp_server_prompt_send_and_tool_call_bind_host_tool_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.interfaces.mcp_server.service import MCPClientContext, MCPService
    from openprogram.runtime.conversation.turn_runtime import TurnResult
    from openprogram.runtime.events import create_event_bus
    from openprogram.runtime.permissions.authority import mcp_client_authority

    runtime = _fake_runtime()
    prompt_tools: list[int] = []
    direct_tool_counts: list[int] = []

    class FakeSessionDB:
        def __init__(self) -> None:
            self.sessions = {"s1": {"id": "s1", "agent_id": "main"}}

        def get_session(self, sid):
            return self.sessions.get(sid)

        def create_session(self, sid, aid, **_kwargs):
            self.sessions[sid] = {"id": sid, "agent_id": aid}

    def fake_process_user_turn(req, *, cancel_event=None):
        tools, _ = runtime._resolve_request_tools(runtime.api_model)
        prompt_tools.append(len(tools or ()))
        return TurnResult("ok", req.user_msg_id or "u1", "a1", failed=False)

    async def exposed_exec(call_id, args, cancel, on_update):
        tools, _ = runtime._resolve_request_tools(runtime.api_model)
        direct_tool_counts.append(len(tools or ()))
        return AgentToolResult(content=[TextContent(text="tool-ok")])

    exposed_tool = AgentTool(
        name="sample_tool",
        label="sample_tool",
        description="Sample exposed tool",
        parameters={"type": "object", "properties": {}},
        execute=exposed_exec,
    )
    monkeypatch.setattr(
        "openprogram.runtime.permissions.approvals.approval.wrap_with_approval",
        lambda tool, *_a, **_kw: tool,
    )
    client_id = "0123456789abcdef"
    service = MCPService(
        MCPClientContext(client_id, mcp_client_authority(client_id)),
        session_db=FakeSessionDB(),
        config_getter=lambda: {"mcp_server": {"exposed_tools": ["sample_tool"]}},
        registry_get=lambda name: exposed_tool if name == "sample_tool" else None,
        registry_exposed_names=lambda: {"sample_tool"},
        process_user_turn=fake_process_user_turn,
        question_registry_getter=lambda: SimpleNamespace(list_pending=lambda _s: []),
        event_bus_getter=create_event_bus,
    )
    try:
        res_prompt = asyncio.run(
            service.prompt_send("hello", session_id="s1", request_id="req-1")
        )
        assert res_prompt.is_error is False
        assert prompt_tools and prompt_tools[0] > 0

        res_tool = asyncio.run(
            service.tool_call(
                "sample_tool",
                {},
                call_id="call-1",
                cancel_event=asyncio.Event(),
                on_progress=None,
            )
        )
        assert res_tool.is_error is False
        assert direct_tool_counts and direct_tool_counts[0] > 0
        assert _host_default_toolset.get() is None
    finally:
        service.close()
        runtime.close()


def test_session_context_and_background_turn_bind_host_tool_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openprogram.runtime.conversation.session_context import session_context
    from openprogram.state.store.session import session_store as ss

    monkeypatch.setattr(ss.shared, "_default_store", None, raising=False)
    monkeypatch.setattr(ss.shared, "_default_root", lambda: tmp_path / "sessions", raising=False)

    runtime = _fake_runtime()
    try:
        with session_context(create_runtime_if_none=False):
            assert _host_default_toolset.get() == "full"
            tools, _ = runtime._resolve_request_tools(runtime.api_model)
            assert tools is not None and len(tools) > 0
        assert _host_default_toolset.get() is None

        # Background job / sub-agent / scheduler / channel turn sources all enter
        # through TurnBindings.bind and resolve > 0 default tools.
        from openprogram.runtime.conversation.turn_runtime.turn_context import TurnBindings
        from openprogram.runtime.permissions.authority import local_owner_authority

        db = SessionDB(tmp_path / "bg_sessions.sqlite")
        monkeypatch.setattr(
            "openprogram.runtime.conversation.turn_runtime._load_agent_profile",
            lambda _aid: {"id": "main", "model": "callable/fake"},
        )
        monkeypatch.setattr(
            "openprogram.runtime.conversation.session_settings.session_model.ensure_session_chat_model",
            lambda _sid, _aid: ("callable", "fake"),
        )
        monkeypatch.setattr(
            "openprogram.runtime.conversation.turn_runtime._resolve_model",
            lambda _p, _o: _fake_model(),
        )
        for source in ("agent_spawn", "job_followup", "scheduler", "wechat"):
            sid = f"bg-{source}"
            db.create_session(sid, "main")
            req = TurnRequest(
                session_id=sid,
                user_text="run",
                agent_id="main",
                source=source,
                **local_owner_authority(),
            )
            bindings = TurnBindings.bind(
                req=req,
                assistant_msg_id=f"{sid}_reply",
                db=db,
                snapshot_project_baseline=False,
            )
            try:
                assert _host_default_toolset.get() == "full"
                tools, _ = runtime._resolve_request_tools(runtime.api_model)
                assert tools is not None and len(tools) > 0
            finally:
                bindings.release()
            assert _host_default_toolset.get() is None
    finally:
        runtime.close()


def test_bind_entry_does_not_overwrite_existing_host_tool_default() -> None:
    from openprogram.runtime.agent.scopes.site import bind_entry
    from openprogram.runtime.agent.tool_defaults import host_tool_default

    def _entry_fn():
        return None

    runtime = _fake_runtime()
    try:
        with host_tool_default("none"):
            with bind_entry(_entry_fn):
                assert _host_default_toolset.get() == "none"
                tools, _ = runtime._resolve_request_tools(runtime.api_model)
                assert tools is None
            assert _host_default_toolset.get() == "none"

        with host_tool_default("default"):
            with bind_entry(_entry_fn):
                assert _host_default_toolset.get() == "default"
                tools, _ = runtime._resolve_request_tools(runtime.api_model)
                assert tools is not None and len(tools) > 0
                assert any(t.name == "read" for t in tools)
            assert _host_default_toolset.get() == "default"

        assert _host_default_toolset.get() is None
    finally:
        runtime.close()
