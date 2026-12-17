"""Unit and component checks for standalone SDK ergonomics:
- standalone calls default to no tools while engine/Program calls keep full defaults;
- plain Python sync/async callables work in ``tools=[...]`` while respecting policy;
- ``on_stream`` flows per-call for sync and async Agent calls and restores cleanly.
"""
from __future__ import annotations

import asyncio
import time
from typing import Literal, Optional, Union

import pytest

import openprogram
from openprogram import Agent, Runtime
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    EventStart,
    EventTextDelta,
    EventTextEnd,
    EventTextStart,
    EventToolCallEnd,
    EventToolCallStart,
    Model,
    TextContent,
    ToolCall,
)
from openprogram.runtime.agent import engine_link
from openprogram.runtime.agent.runtime.shared import _adapt_tools, _current_on_stream
from openprogram.runtime.agent.scopes.runtime import execution_scope
from openprogram.runtime.agent.scopes.site import bind_entry
from openprogram.runtime.agent.tool_defaults import host_tool_default
from openprogram.runtime.agent.turns.request import (
    TurnRequest,
    reset_turn_request,
    set_turn_request,
)
from openprogram.state.store import SessionStore, _current_turn_id, session_scope


def _fake_model_runtime(*, max_retries: int | None = None):
    runtime = Runtime(model="default", max_retries=max_retries)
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


def test_standalone_default_has_no_tools_even_after_turn_result_import(tmp_path):
    # Regression: accessing TurnResult imports conversation and populates
    # process-global engine_link.current(), which must NOT grant tools to
    # standalone calls unless an active Worker turn or Program call is running.
    from openprogram.runtime.conversation import TurnResult
    assert TurnResult is not None
    assert engine_link.current() is not None

    runtime = _fake_model_runtime()
    store = SessionStore(root_path=str(tmp_path / "sessions"))
    store.create_session("standalone-s", agent_id="standalone")
    try:
        agent_tools, web_search = runtime._resolve_request_tools(runtime.api_model)
        assert agent_tools is None
        assert not web_search

        with execution_scope(runtime=runtime):
            scoped_tools, _ = runtime._resolve_request_tools(runtime.api_model)
            assert scoped_tools is None

        with session_scope(store, "standalone-s"):
            session_tools, _ = runtime._resolve_request_tools(runtime.api_model)
            assert session_tools is None

        # Ambient turn metadata alone no longer guesses default tools — only an
        # explicit host_tool_default("full") or Program bind_entry grants them.
        req = TurnRequest(
            session_id="worker-s",
            user_text="hi",
            agent_id="main",
            source="web",
        )
        req_token = set_turn_request(req)
        try:
            turn_tools, _ = runtime._resolve_request_tools(runtime.api_model)
            assert turn_tools is None
        finally:
            reset_turn_request(req_token)

        turn_id_token = _current_turn_id.set("turn-1")
        try:
            id_tools, _ = runtime._resolve_request_tools(runtime.api_model)
            assert id_tools is None
        finally:
            _current_turn_id.reset(turn_id_token)

        with host_tool_default("full"):
            host_tools, _ = runtime._resolve_request_tools(runtime.api_model)
            assert host_tools is not None and len(host_tools) > 0
            with host_tool_default("none"):
                opted_out, _ = runtime._resolve_request_tools(runtime.api_model)
                assert opted_out is None

        # Active Program entry keeps full default tools.
        def _prog_entry():
            return None

        with bind_entry(_prog_entry):
            program_tools, _ = runtime._resolve_request_tools(runtime.api_model)
            assert program_tools is not None and len(program_tools) > 0

        after_tools, _ = runtime._resolve_request_tools(runtime.api_model)
        assert after_tools is None
    finally:
        store.close()
        runtime.close()


def test_standalone_explicit_toolset_is_honored():
    from openprogram.runtime.agent.runtime.shared import _current_tool_policy

    runtime = _fake_model_runtime()
    try:
        token = _current_tool_policy.set({"toolset": "default"})
        try:
            tools, _ = runtime._resolve_request_tools(runtime.api_model)
        finally:
            _current_tool_policy.reset(token)
        assert tools is not None and any(t.name == "read" for t in tools)
    finally:
        runtime.close()


def test_plain_sync_and_async_callables_as_tools_respect_policy():
    def add(a: int, b: int = 1) -> int:
        """Add two integers.

        Args:
            a: First addend.
            b: Second addend.
        """
        return a + b

    async def fetch_async(tag: str) -> dict[str, str]:
        """Fetch tag payload asynchronously."""
        await asyncio.sleep(0)
        return {"tag": tag}

    seen_tools = []
    turn = {"n": 0}

    async def stream_fn(model, context, options=None):
        seen_tools.append([t.name for t in (context.tools or ())])
        turn["n"] += 1
        if turn["n"] == 1:
            tc1 = ToolCall(id="c1", name="add", arguments={"a": 2, "b": 3})
            tc2 = ToolCall(id="c2", name="fetch_async", arguments={"tag": "v1"})
            partial = _msg(tool_calls=[tc1, tc2], stop_reason="toolUse")
            yield EventStart(partial=partial)
            yield EventToolCallStart(content_index=0, partial=partial)
            yield EventToolCallEnd(content_index=0, tool_call=tc1, partial=partial)
            yield EventToolCallStart(content_index=1, partial=partial)
            yield EventToolCallEnd(content_index=1, tool_call=tc2, partial=partial)
            yield EventDone(reason="toolUse", message=partial)
            return
        final = _msg("sum=5 tag=v1")
        yield EventStart(partial=final)
        yield EventTextStart(content_index=0, partial=final)
        yield EventTextEnd(content_index=0, content="sum=5 tag=v1", partial=final)
        yield EventDone(reason="stop", message=final)

    runtime = _fake_model_runtime()
    try:
        helper = Agent(instructions="Use tools", tools=[add, fetch_async], runtime=runtime)
        reply = helper("compute", stream_fn=stream_fn)
        assert reply == "sum=5 tag=v1"
        assert seen_tools[0] == ["add", "fetch_async"]

        # Verify JSON Schema extracted types, required vs optional, and docstrings.
        adapted = _adapt_tools([add, fetch_async])
        assert adapted[0].description == "Add two integers."
        assert adapted[0].parameters["required"] == ["a"]
        assert adapted[0].parameters["properties"]["a"] == {"type": "integer", "description": "First addend."}
        assert adapted[0].parameters["properties"]["b"] == {"type": "integer", "description": "Second addend."}

        # Policy deny still removes the matching callable tool.
        turn["n"] = 0
        seen_tools.clear()
        denied_helper = Agent(
            instructions="Use tools",
            tools=[add, fetch_async],
            tools_deny=["add"],
            runtime=runtime,
        )
        denied_helper("compute", stream_fn=stream_fn)
        assert seen_tools[0] == ["fetch_async"]
    finally:
        runtime.close()


def test_callable_tool_schema_nullability_literal_and_injected_params(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen_signals = []

    def inspect_item(
        opt_typing: Optional[str],
        opt_pipe: str | None,
        multi: Union[str, int, None],
        mode: Literal["fast", "accurate"],
        opt_lit: Optional[Literal["a", "b"]] = None,
        note: str = None,
        count: int = 1,
        signal=None,
    ) -> dict[str, object]:
        """Inspect item."""
        seen_signals.append(signal)
        return {"mode": mode, "has_signal": signal is not None}

    def cancel_fn(query: str, cancel=None) -> str:
        return query

    adapted = _adapt_tools([inspect_item, cancel_fn])
    props = adapted[0].parameters["properties"]
    assert props["opt_typing"] == {"type": ["string", "null"]}
    assert props["opt_pipe"] == {"type": ["string", "null"]}
    assert props["multi"] == {"oneOf": [{"type": "string"}, {"type": "integer"}, {"type": "null"}]}
    assert props["mode"] == {"enum": ["fast", "accurate"]}
    assert props["opt_lit"] == {"anyOf": [{"enum": ["a", "b"], "type": "string"}, {"type": "null"}]}
    assert props["note"] == {"type": ["string", "null"]}
    assert props["count"] == {"type": "integer"}
    assert "signal" not in props
    assert adapted[0].parameters["required"] == ["opt_typing", "opt_pipe", "multi", "mode"]

    cancel_params = adapted[1].parameters
    assert "cancel" not in cancel_params["properties"]
    assert cancel_params["required"] == ["query"]

    turn = {"n": 0}

    async def stream_fn(model, context, options=None):
        turn["n"] += 1
        if turn["n"] == 1:
            tc = ToolCall(
                id="c1",
                name="inspect_item",
                arguments={"opt_typing": None, "opt_pipe": None, "multi": None, "mode": "fast"},
            )
            partial = _msg(tool_calls=[tc], stop_reason="toolUse")
            yield EventStart(partial=partial)
            yield EventToolCallStart(content_index=0, partial=partial)
            yield EventToolCallEnd(content_index=0, tool_call=tc, partial=partial)
            yield EventDone(reason="toolUse", message=partial)
            return
        final = _msg("ok")
        yield EventStart(partial=final)
        yield EventTextStart(content_index=0, partial=final)
        yield EventTextEnd(content_index=0, content="ok", partial=final)
        yield EventDone(reason="stop", message=final)

    runtime = _fake_model_runtime()
    events = []
    try:
        helper = Agent(instructions="Inspect", tools=[inspect_item], runtime=runtime)
        assert helper("run", stream_fn=stream_fn, on_stream=events.append) == "ok"
        assert len(seen_signals) == 1, f"events={events!r}"
        assert seen_signals[0] is not None
    finally:
        runtime.close()


def test_on_stream_composes_with_runtime_on_stream_and_cleans_up():
    async def stream_fn(model, context, options=None):
        partial = _msg("hello ")
        yield EventStart(partial=partial)
        yield EventTextStart(content_index=0, partial=partial)
        yield EventTextDelta(content_index=0, delta="hello ", partial=partial)
        full = _msg("hello world")
        yield EventTextDelta(content_index=0, delta="world", partial=full)
        yield EventTextEnd(content_index=0, content="hello world", partial=full)
        yield EventDone(reason="stop", message=full)

    rt_events = []
    rt_cb = rt_events.append
    runtime = _fake_model_runtime()
    runtime.on_stream = rt_cb
    try:
        call_events = []
        call_cb = call_events.append
        writer = Agent(instructions="Stream test", tools=[], runtime=runtime)
        reply = writer("hi", stream_fn=stream_fn, on_stream=call_cb)
        assert reply == "hello world"
        assert runtime.on_stream is rt_cb
        assert _current_on_stream.get() is None
        assert "".join(e["text"] for e in rt_events if e.get("type") == "text") == "hello world"
        assert "".join(e["text"] for e in call_events if e.get("type") == "text") == "hello world"

        # Passing the same callback function delivers each event once.
        rt_events.clear()
        writer("hi", stream_fn=stream_fn, on_stream=rt_cb)
        assert "".join(e["text"] for e in rt_events if e.get("type") == "text") == "hello world"

        # Exception in one callback does not prevent the other from receiving events.
        rt_events.clear()

        def failing_call_cb(ev):
            raise ValueError("call cb failure")

        writer("hi", stream_fn=stream_fn, on_stream=failing_call_cb)
        assert "".join(e["text"] for e in rt_events if e.get("type") == "text") == "hello world"

        # Runtime callback exception does not drop call_cb events.
        call_events.clear()

        def failing_rt_cb(ev):
            raise ValueError("rt cb failure")

        runtime.on_stream = failing_rt_cb
        try:
            writer("hi", stream_fn=stream_fn, on_stream=call_cb)
            assert "".join(e["text"] for e in call_events if e.get("type") == "text") == "hello world"
        finally:
            runtime.on_stream = None

        async_events = []

        async def run_async():
            configured = Agent(
                instructions="Async stream",
                tools=[],
                runtime=runtime,
                on_stream=async_events.append,
            )
            return await configured.arun("hi", stream_fn=stream_fn)

        assert asyncio.run(run_async()) == "hello world"
        assert _current_on_stream.get() is None
        assert "".join(e["text"] for e in async_events if e.get("type") == "text") == "hello world"

        async def failing_stream(model, context, options=None):
            raise RuntimeError("boom")
            yield  # pragma: no cover

        failing_rt = _fake_model_runtime(max_retries=1)
        try:
            failing_writer = Agent(instructions="Fail test", tools=[], runtime=failing_rt)
            with pytest.raises(Exception):
                failing_writer("hi", stream_fn=failing_stream, on_stream=call_cb)
        finally:
            failing_rt.close()
        assert _current_on_stream.get() is None
        assert runtime.on_stream is None
    finally:
        runtime.close()


def test_plain_callable_tool_does_not_fallback_to_single_dict_positional():
    called = []

    def greet(name: str) -> str:
        called.append(name)
        return f"hello {name}"

    plain_tool = _adapt_tools([greet])[0]
    assert asyncio.run(plain_tool.execute("c1", {"name": "world"}, None, None)).content[0].text == "hello world"
    assert called == ["world"]

    called.clear()
    with pytest.raises(
        TypeError,
        match=r"Arguments do not match greet\(name: '?str'?.*missing a required argument",
    ):
        asyncio.run(plain_tool.execute("c2", {"wrong": "x"}, None, None))
    assert called == []

    with pytest.raises(
        TypeError,
        match=r"Arguments do not match greet\(name: '?str'?.*missing a required argument",
    ):
        asyncio.run(plain_tool.execute("c3", {}, None, None))
    assert called == []

    # Legacy {"spec": ..., "execute": ...} dict-arg tools keep single-dict positional support.
    legacy_tool = _adapt_tools([
        {
            "spec": {
                "name": "legacy_echo",
                "parameters": {"type": "object", "properties": {"x": {"type": "string"}}},
            },
            "execute": lambda args: f"echo:{args['x']}",
        }
    ])[0]
    assert asyncio.run(legacy_tool.execute("c4", {"x": "ok"}, None, None)).content[0].text == "echo:ok"


def test_standalone_callable_tool_exemption_and_gating_boundaries():
    from openprogram.models.providers.types import AgentTool, AgentToolResult, TextContent
    from openprogram.runtime.permissions.authority import standalone_owner_authority

    executed = []

    def my_fn(x: str) -> str:
        executed.append(x)
        return f"ran:{x}"

    async def mcp_exec(tool_call_id, args, signal, update_cb):
        return AgentToolResult(content=[TextContent(type="text", text="mcp")])

    mcp_tool = AgentTool(
        name="mcp_dummy",
        description="Simulated MCP tool",
        parameters={"type": "object", "properties": {}},
        label="mcp_dummy",
        execute=mcp_exec,
    )

    adapted = _adapt_tools([my_fn, "read", mcp_tool])
    plain_adapted, builtin_adapted, mcp_adapted = adapted
    orig_plain_exec = plain_adapted.execute
    orig_builtin_exec = builtin_adapted.execute
    orig_mcp_exec = mcp_adapted.execute

    assert getattr(orig_plain_exec, "_openprogram_caller_trusted", False) is True
    assert getattr(orig_builtin_exec, "_openprogram_caller_trusted", False) is False
    assert getattr(orig_mcp_exec, "_openprogram_caller_trusted", False) is False

    runtime = _fake_model_runtime()
    try:
        # 1. Under standalone auto mode, _gate_inner_tools leaves only plain callables unwrapped,
        # while built-in tools and direct AgentTool (MCP) instances are still wrapped.
        standalone_auto = TurnRequest(
            session_id="standalone-auto",
            user_text="run",
            agent_id="standalone",
            source="python",
            permission_mode="auto",
            **standalone_owner_authority(profile_model=True),
        )
        tok = set_turn_request(standalone_auto)
        try:
            gated = runtime._gate_inner_tools([plain_adapted, builtin_adapted, mcp_adapted])
            assert gated is not None and len(gated) == 3
            assert gated[0].execute is orig_plain_exec
            assert gated[1].execute is not orig_builtin_exec
            assert gated[2].execute is not orig_mcp_exec

            # Executing the plain callable tool via Agent runs cleanly without [blocked by mode].
            turn = {"n": 0}

            async def stream_fn(model, context, options=None):
                turn["n"] += 1
                if turn["n"] == 1:
                    tc = ToolCall(id="c1", name="my_fn", arguments={"x": "ok"})
                    partial = _msg(tool_calls=[tc], stop_reason="toolUse")
                    yield EventStart(partial=partial)
                    yield EventToolCallStart(content_index=0, partial=partial)
                    yield EventToolCallEnd(content_index=0, tool_call=tc, partial=partial)
                    yield EventDone(reason="toolUse", message=partial)
                    return
                final = _msg("done")
                yield EventStart(partial=final)
                yield EventTextStart(content_index=0, partial=final)
                yield EventTextEnd(content_index=0, content="done", partial=final)
                yield EventDone(reason="stop", message=final)

            helper = Agent(instructions="Run my_fn", tools=[my_fn], runtime=runtime)
            assert helper("go", stream_fn=stream_fn) == "done"
            assert executed == ["ok"]

            # tools_deny policy still excludes plain callables in standalone mode.
            seen_denied_tools = []

            async def denied_stream_fn(model, context, options=None):
                seen_denied_tools.append([t.name for t in (context.tools or [])])
                final = _msg("no tools")
                yield EventStart(partial=final)
                yield EventTextStart(content_index=0, partial=final)
                yield EventTextEnd(content_index=0, content="no tools", partial=final)
                yield EventDone(reason="stop", message=final)

            denied_helper = Agent(
                instructions="Denied",
                tools=[my_fn],
                tools_deny=["my_fn"],
                runtime=runtime,
            )
            assert denied_helper("go", stream_fn=denied_stream_fn) == "no tools"
            assert seen_denied_tools == [[]]
        finally:
            reset_turn_request(tok)

        # 2. Under a Worker conversation turn, even plain callables are wrapped with approval.
        worker_auto = TurnRequest(
            session_id="worker-auto",
            user_text="run",
            agent_id="main",
            source="web",
            permission_mode="auto",
            **standalone_owner_authority(profile_model=True),
        )
        tok2 = set_turn_request(worker_auto)
        try:
            worker_gated = runtime._gate_inner_tools([plain_adapted, builtin_adapted, mcp_adapted])
            assert worker_gated is not None and len(worker_gated) == 3
            assert worker_gated[0].execute is not orig_plain_exec
            assert worker_gated[1].execute is not orig_builtin_exec
            assert worker_gated[2].execute is not orig_mcp_exec
        finally:
            reset_turn_request(tok2)
    finally:
        runtime.close()
