"""Wave 4 regression tests for continuation parity, bind perf, and shared DAG helpers."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from openprogram.models.providers.types import (
    AssistantMessage,
    Model,
    ModelCost,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)


def _test_model() -> Model:
    return Model(
        id="test-model",
        name="Test Model",
        api="openai-completions",
        provider="openai",
        base_url="https://example.invalid",
        cost=ModelCost(input=0, output=0, cache_read=0, cache_write=0),
        context_window=128_000,
        max_tokens=4096,
    )


def test_agent_loop_resume_hooks_turn_end_round_id_and_stop_after_tool_round(monkeypatch):
    from openprogram.runtime.agent.loop import entrypoints, hooks
    from openprogram.runtime.agent.loop.types import (
        AgentContext,
        AgentEventTurnEnd,
        AgentLoopConfig,
    )

    events_seen: list[str] = []
    scope = hooks.LoopScope(
        begin=lambda: events_seen.append("begin") or "tok",
        end=lambda tok: events_seen.append(f"end:{tok}"),
    )
    hooks.register(loop_scope=scope)
    round_ids: list[str] = []

    async def fake_exec(tools, assistant, cancel_event, ev_stream, get_steering, repeat_failures, safe_point_hook, **kwargs):
        assert "begin" in events_seen and "end:tok" not in events_seen
        round_ids.append(kwargs.get("round_id"))
        return {
            "tool_results": [
                ToolResultMessage(
                    tool_call_id="tc1",
                    tool_name="echo",
                    content=[TextContent(text="ok")],
                    timestamp=1,
                )
            ],
            "steering_messages": [],
            "stop_at_safe_point": False,
        }

    monkeypatch.setattr(entrypoints, "_execute_tool_calls", fake_exec)
    try:
        assistant = AssistantMessage(
            content=[ToolCall(id="tc1", name="echo", arguments={})],
            api="openai-completions",
            provider="openai",
            model="test-model",
            timestamp=1,
        )
        cont = SimpleNamespace(
            phase="after_provider",
            assistant_message=assistant,
            tool_results=[],
            next_tool_index=0,
            repeat_failures=None,
            checkpoint=SimpleNamespace(checkpoint_id="ckpt_42"),
            steer_messages=lambda: [],
        )
        cfg = AgentLoopConfig(model=_test_model(), convert_to_llm=lambda msgs: msgs, stop_after_tool_round=True)
        ctx = AgentContext(
            system_prompt="sys",
            messages=[UserMessage(content=[TextContent(text="hi")], timestamp=0)],
            tools=[],
        )

        async def collect():
            stream = entrypoints.agent_loop_resume(cont, ctx, cfg)
            return [ev async for ev in stream]

        evs = asyncio.run(collect())
        assert round_ids == ["resume:ckpt_42"]
        assert not any(isinstance(ev, AgentEventTurnEnd) for ev in evs)
        assert events_seen == ["begin", "end:tok"]
    finally:
        hooks.loop_scopes[:] = [s for s in hooks.loop_scopes if s is not scope]


def test_continuation_agent_context_passes_session_dir_and_wires_compaction(tmp_path, monkeypatch):
    from openprogram.runtime.conversation.turn_runtime import loop_runner
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.state.store import SessionNodeWriter
    from openprogram.state.store.session.nodes import Call
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("s_cont", "main")
        w = SessionNodeWriter(store, "s_cont")
        w.append(Call(id="u1", role="user", output="turn 1", predecessor="ROOT"))
        w.append(Call(id="a1", role="llm", output="ans 1", predecessor="u1", metadata={"status": "done"}))
        w.append(Call(id="u2", role="user", output="turn 2", predecessor="a1"))
        w.append(Call(id="a2", role="llm", output="", predecessor="u2", metadata={"status": "running"}))

        model = _test_model()
        req = TurnRequest(session_id="s_cont", user_text="turn 2", agent_id="main", source="web", user_msg_id="u2")
        cont = SimpleNamespace(
            user_message_id="u2",
            assistant_message_id="a2",
            resolved_snapshot={"system_prompt": "durable sys", "model": {"id": model.id}},
            prior_messages=lambda: [],
        )
        seen_sdir: list[str | None] = []
        orig_render = loop_runner.render_dag_messages if hasattr(loop_runner, "render_dag_messages") else None
        from openprogram.runtime.context.session_dag import render as dag_render
        orig = dag_render.render_dag_messages

        def spy_render(graph, read_ids, session_directory=None, **kwargs):
            seen_sdir.append(session_directory)
            return orig(graph, read_ids, session_directory, **kwargs)

        monkeypatch.setattr(dag_render, "render_dag_messages", spy_render)
        turn_compaction_out: dict = {}
        ctx = loop_runner._continuation_agent_context(
            req,
            cont,
            db=store,
            model=model,
            tools=[],
            runtime_contract={},
            agent_profile={"id": "main"},
            assistant_msg_id="a2",
            on_event=lambda _e: None,
            cancel_event=None,
            turn_compaction_out=turn_compaction_out,
        )
        assert seen_sdir and seen_sdir[0] == str(store._session_dir("s_cont"))
        ct = turn_compaction_out.get("compact_turn")
        assert ct is not None
        assert ct.turn_tip == "a2"
        # prefix_len excludes u2 so u2 stays in `own` if mid-turn compaction fires
        assert ct.prefix_len == len(ctx.messages) - 1
    finally:
        store.close()


def test_streaming_no_duplicate_prepare_on_primary_model(monkeypatch):
    from openprogram.models.providers.streams.event_stream import AssistantMessageEventStream
    from openprogram.models.providers.types import EventDone
    from openprogram.runtime.agent.loop import streaming
    from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
    from openprogram.runtime.context.compaction.request import RequestCompactor

    prepare_calls: list[str] = []
    orig_prepare = RequestCompactor.prepare

    async def spy_prepare(self, context, model, options, *, get_api_key=None):
        prepare_calls.append(model.id)
        return await orig_prepare(self, context, model, options, get_api_key=get_api_key)

    monkeypatch.setattr(RequestCompactor, "prepare", spy_prepare)
    model = _test_model()

    from openprogram.models.providers.catalog import api_registry
    monkeypatch.setattr(api_registry, "resolve_api_provider_snapshot", lambda _m: SimpleNamespace(
        provider="openai", supports_web_search=False, supports_idempotency_key=False,
    ))

    async def fake_stream_provider(provider, candidate, candidate_context, candidate_options, get_api_key=None):
        reply = AssistantMessage(
            content=[TextContent(text="ok")],
            api=model.api,
            provider=model.provider,
            model=model.id,
            stop_reason="stop",
            timestamp=1,
        )
        yield EventDone(reason="stop", message=reply)

    monkeypatch.setattr(
        "openprogram.models.providers.streaming.stream.stream_simple_with_provider",
        fake_stream_provider,
    )

    ctx = AgentContext(
        system_prompt="sys",
        messages=[UserMessage(content=[TextContent(text="hi")], timestamp=0)],
        tools=[],
    )
    cfg = AgentLoopConfig(model=model, convert_to_llm=lambda msgs: msgs)
    asyncio.run(streaming._stream_assistant_response(
        ctx, cfg, asyncio.Event(), AssistantMessageEventStream(), stream_fn=None,
    ))
    assert prepare_calls == [model.id]


def test_context_bind_allows_same_backing_store_and_avoids_full_load(tmp_path, monkeypatch):
    from openprogram.runtime.context.model import Context
    from openprogram.state.store import SessionNodeWriter
    from openprogram.state.store.session.nodes import Call
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("s_bind", "main")
        w1 = SessionNodeWriter(store, "s_bind")
        w1.append(Call(id="u1", role="user", output="hi", predecessor="ROOT"))
        w2 = SessionNodeWriter(store, "s_bind")

        load_calls: list[bool] = []
        orig_load = SessionNodeWriter.load

        def spy_load(self, *a, **k):
            load_calls.append(True)
            return orig_load(self, *a, **k)

        monkeypatch.setattr(SessionNodeWriter, "load", spy_load)

        c1 = Context.for_session(store, "s_bind", head_id="u1")
        with c1.bind():
            # Binding another writer wrapping the same (store, session_id) must succeed
            c2 = Context(store=w2, head_id="u1")
            with c2.bind():
                assert Context.current() is c2
        assert load_calls == []
    finally:
        store.close()


def test_shared_dag_render_helpers(tmp_path):
    from openprogram.runtime.context.session_dag.render import (
        prune_abandoned_turns,
        resolve_session_directory,
    )
    from openprogram.state.store import SessionNodeWriter
    from openprogram.state.store.session.nodes import Call, Graph
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("s_dir", "main")
        w = SessionNodeWriter(store, "s_dir")
        assert resolve_session_directory(store, "s_dir") == str(store._session_dir("s_dir"))
        assert resolve_session_directory(w, "s_dir") == str(store._session_dir("s_dir"))
    finally:
        store.close()

    g = Graph()
    g.add(Call(id="u1", role="user", output="hi", predecessor="ROOT"))
    g.add(Call(id="a_empty", role="llm", output="", predecessor="u1"))
    g.add(Call(id="a_with_tool", role="llm", output="", predecessor="u1"))
    g.add(Call(id="c1", role="code", name="read", output="ok", caller="a_with_tool"))
    pruned = prune_abandoned_turns(g, ["u1", "a_empty", "a_with_tool", "c1"])
    assert "a_empty" not in pruned
    assert "a_with_tool" in pruned


def test_resolve_finalize_context_supplies_agent_profile_and_ctx_win(monkeypatch):
    from openprogram.runtime.conversation import turn_runtime
    from openprogram.runtime.agent.turns.request import TurnRequest

    req = TurnRequest(
        session_id="s_fin",
        user_text="hi",
        agent_id="main",
        source="web",
        profile_snapshot={"id": "main", "model": "openai/test"},
    )
    monkeypatch.setattr(turn_runtime, "_resolve_model", lambda *_a, **_k: _test_model())
    prof, win = turn_runtime._resolve_finalize_context(req)
    assert prof == {"id": "main", "model": "openai/test"}
    assert win == 128_000


def test_load_compaction_view_deduplicates_result_formatting_and_tokens_caches_short(tmp_path, monkeypatch):
    from openprogram.runtime.context.compaction.view import load_compaction_view
    from openprogram.runtime.context.session_dag import render as dag_render
    from openprogram.runtime.context.token_accounting import tokens
    from openprogram.state.store import SessionNodeWriter
    from openprogram.state.store.session.nodes import Call
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("s_perf", "main")
        w = SessionNodeWriter(store, "s_perf")
        w.append(Call(id="u1", role="user", output="hi", predecessor="ROOT"))
        w.append(Call(id="a1", role="llm", output="ok", predecessor="u1", metadata={"status": "completed"}))
        w.append(Call(id="c1", role="code", name="read", output={"k": "v"}, caller="a1",
                      metadata={"tool_call_id": "tc1", "expose": "io"}))

        formatted = 0
        real_format = dag_render._format_result

        def counted_format(val):
            nonlocal formatted
            formatted += 1
            return real_format(val)

        monkeypatch.setattr(dag_render, "_format_result", counted_format)
        view = load_compaction_view(store, "s_perf", "a1", frozen=False)
        assert view.history
        # Formatted once for c1 despite rendering both full messages and per-turn breakdown.
        assert formatted == 1
    finally:
        store.close()

    # Short strings (<64 chars) are cached in _counted as well.
    calls = 0
    real_count = tokens._tiktoken_count

    def counted_tiktoken(text: str, model_family=None):
        nonlocal calls
        calls += 1
        return real_count(text, model_family)

    with tokens._COUNTED_LOCK:
        tokens._counted.clear()
    monkeypatch.setattr(tokens, "_tiktoken_count", counted_tiktoken)
    assert tokens._text_tokens("read") == tokens._text_tokens("read")
    assert calls == 1
