"""Wave 1 RED->GREEN regression tests for context rendering, compaction & DAG isolation."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from openprogram.models.providers.types import (
    AgentTool,
    AssistantMessage,
    Context as ProviderContext,
    ImageContent,
    Model,
    SimpleStreamOptions,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from openprogram.runtime.agent.loop.message_context import RuntimeNote, _inject_memory_prefetch
from openprogram.runtime.context.compaction.request import RequestCompactor, TOO_LARGE
from openprogram.runtime.context.engine import DefaultContextEngine
from openprogram.runtime.context.git.dag import _sibling_key, _sorted_by_created_at
from openprogram.runtime.context.prompt_assembly import turn_context
from openprogram.runtime.context.session_dag.nodes import (
    render_context,
    render_path,
)
from openprogram.runtime.context.session_dag.render import render_dag_messages
from openprogram.runtime.context.session_dag.tail import bounded_tail
from openprogram.state.store.session.nodes import Call, Graph, ROLE_CODE, ROLE_LLM, ROLE_USER
from openprogram.state.store.session.session_store import SessionStore


def _model(window: int = 8000, max_tokens: int = 512) -> Model:
    return Model(
        id="fixture",
        name="fixture",
        api="openai-completions",
        provider="openai",
        base_url="https://example.invalid",
        context_window=window,
        max_tokens=max_tokens,
    )


def test_auto_compact_new_turn_preserves_side_branch_head_id(tmp_path, monkeypatch):
    from openprogram.runtime.conversation.turn_runtime import loop_runner
    from openprogram.runtime.agent.turns.request import TurnRequest

    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main")
    store.append_message("s1", {"id": "u_main", "role": "user", "content": "main q", "predecessor": "ROOT"})
    store.append_message("s1", {"id": "a_main", "role": "assistant", "content": "main a", "predecessor": "u_main", "status": "done"})
    store.set_head("s1", "a_main")

    store.append_message("s1", {"id": "u_side", "role": "user", "content": "side q", "predecessor": "ROOT"})
    store.append_message("s1", {"id": "a_side", "role": "assistant", "content": "side a", "predecessor": "u_side", "status": "done"})

    prepare_calls: list[dict] = []

    class FakeEngine:
        def should_auto_compact(self, prep):
            return len(prepare_calls) == 1

        async def compact(self, **_kwargs):
            return SimpleNamespace(summary_id="sum_1")

        def prepare(self, **kwargs):
            prepare_calls.append(kwargs)
            return SimpleNamespace(agent_messages=[UserMessage(content="from-prepare", timestamp=0)])

    monkeypatch.setattr("openprogram.runtime.conversation.turn_runtime.loop_runner._downshift_model", lambda *_a: None)
    monkeypatch.setattr("openprogram.runtime.context.compaction.persistence.rendered_history", lambda *_a: [])

    req = TurnRequest(session_id="s1", user_text="next", agent_id="main", source="web", side_branch=True)
    engine = FakeEngine()
    first_prep = engine.prepare(head_id="a_side")
    loop_runner._auto_compact_new_turn(
        context_engine=engine,
        db=store,
        req=req,
        agent_profile={},
        session=store.get_session("s1"),
        history=[],
        prep=first_prep,
        model=_model(),
        tools=[],
        system_prompt="sys",
        audience="own_prompt",
        on_event=lambda _e: None,
        cancel_event=None,
        head_id="a_side",
    )
    assert len(prepare_calls) == 2
    assert prepare_calls[1].get("head_id") == "a_side"
    store.close()


def test_turn_compaction_with_steering_does_not_duplicate_user_message(tmp_path, monkeypatch):
    from openprogram.runtime.conversation.turn_runtime.turn_compaction import TurnCompaction
    from openprogram.runtime.agent.turns.request import TurnRequest

    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main")
    store.append_message("s1", {"id": "u1", "role": "user", "content": "old q1", "predecessor": "ROOT"})
    store.append_message("s1", {"id": "a1", "role": "assistant", "content": "old a1", "predecessor": "u1", "status": "done"})
    store.append_message("s1", {"id": "u2", "role": "user", "content": "old q2", "predecessor": "a1"})
    store.append_message("s1", {"id": "a2", "role": "assistant", "content": "old a2", "predecessor": "u2", "status": "done"})
    # Current turn user message + mid-turn steering + assistant placeholder
    store.append_message("s1", {"id": "u_cur", "role": "user", "content": "current task", "predecessor": "a2"})
    store.append_message("s1", {"id": "u_steer", "role": "user", "content": "steer note", "predecessor": "u_cur"})
    store.append_message("s1", {"id": "a_cur", "role": "assistant", "content": "", "predecessor": "u_steer", "status": "running"})
    store.set_head("s1", "a_cur")

    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    engine = DefaultContextEngine()

    async def fake_compact(**kwargs):
        # Simulate compacting u1, a1 into summary s12 before u2
        store.append_message("s1", {
            "id": "sum_1", "role": "assistant", "name": "context/summary",
            "content": "The earlier part of this conversation was compacted into this summary:\nsummary text",
            "predecessor": "ROOT",
            "metadata": {"covers_ids": ["u1", "a1"], "render_role": "user"},
        })
        return SimpleNamespace(summary_id="sum_1")

    monkeypatch.setattr(engine, "compact", fake_compact)

    req = TurnRequest(session_id="s1", user_text="current task", agent_id="main", source="web", user_msg_id="u_cur")
    prep = engine.prepare(agent=None, session=store.get_session("s1"), history=[], model=_model(), head_id="a_cur")
    prefix_len = len(prep.agent_messages)

    tc = TurnCompaction(
        engine=engine,
        req=req,
        db=store,
        agent_profile={},
        model=_model(),
        tools=[],
        system_prompt="sys",
        render_kwargs={},
        turn_tip="a_cur",
        prefix_len=prefix_len,
        on_event=lambda _e: None,
        cancel_event=None,
    )
    loop_messages = [
        *prep.agent_messages,
        UserMessage(content="current task", timestamp=1),
        AssistantMessage(content=[TextContent(text="step 1")], api="openai-completions", provider="openai", model="fixture", timestamp=2),
        UserMessage(content="steer note", timestamp=3),
    ]
    replaced = asyncio.run(tc(loop_messages, "reactive"))
    assert replaced is not None
    user_texts = [
        m.content if isinstance(m.content, str) else "".join(getattr(b, "text", "") for b in m.content)
        for m in replaced if m.role == "user"
    ]
    assert sum("current task" in t for t in user_texts) == 1
    assert sum("steer note" in t for t in user_texts) == 1
    store.close()


def test_turn_compaction_over_threshold_ignores_unloaded_deferred_tools():
    from openprogram.programs._host.tool_search import Tier, set_tier
    from openprogram.runtime.conversation.turn_runtime.turn_compaction import TurnCompaction
    from openprogram.runtime.agent.turns.request import TurnRequest

    deferred_tools = []
    for i in range(20):
        t = AgentTool(
            name=f"deferred_{i}",
            label=f"Deferred {i}",
            description="x " * 300,
            parameters={"type": "object", "properties": {"a": {"type": "string", "description": "y " * 200}}},
            execute=lambda *_a: None,
        )
        set_tier(t, Tier.DEFERRED)
        deferred_tools.append(t)
    engine = DefaultContextEngine(auto_compact_pct=0.5)
    req = TurnRequest(session_id="s1", user_text="hi", agent_id="main", source="web")
    tc = TurnCompaction(
        engine=engine,
        req=req,
        db=None,
        agent_profile={},
        model=_model(window=16_000, max_tokens=1024),
        tools=deferred_tools,
        system_prompt="sys",
        render_kwargs={},
        turn_tip="a1",
        prefix_len=0,
        on_event=lambda _e: None,
        cancel_event=None,
    )
    assert tc.over_threshold([UserMessage(content="hello", timestamp=0)]) is False


def test_build_messages_from_dag_keeps_empty_text_reply_that_owns_tool_call(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main")
    store.append_message("s1", {"id": "u1", "role": "user", "content": "check file", "predecessor": "ROOT"})
    store.append_message("s1", {"id": "a1", "role": "assistant", "content": "", "predecessor": "u1", "status": "done"})
    from openprogram.state.store import SessionNodeWriter
    SessionNodeWriter(store, "s1").append(Call(
        id="c1", role=ROLE_CODE, name="read", input={"path": "a.py"}, output="ok",
        caller="a1", predecessor=None, metadata={"tool_call_id": "tc_1"},
    ))
    store.set_head("s1", "a1")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)

    prep = DefaultContextEngine().prepare(agent=None, session=store.get_session("s1"), history=[], model=_model(), head_id="a1")
    roles = [m.role for m in prep.agent_messages]
    assert "user" in roles and "toolResult" in roles
    store.close()


def test_request_compactor_ignores_trailing_runtime_note_and_synthetic_messages(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr("openprogram.models.usage.prefix_fingerprint.expect_break", lambda *a, **k: calls.append("break"))

    model = _model(window=2500, max_tokens=256)
    old_user = UserMessage(content="old request " * 300, timestamp=0)
    old_reply = AssistantMessage(content=[TextContent(text="old reply " * 300)], api=model.api, provider=model.provider, model=model.id, timestamp=0)
    cur_user = UserMessage(content="MUST_SURVIVE_CURRENT_TASK", timestamp=0)
    cur_reply = AssistantMessage(
        content=[TextContent(text="working")],
        api=model.api, provider=model.provider, model=model.id, timestamp=0,
    )
    rt_note = RuntimeNote(content="Permission mode changed to acceptEdits.", timestamp=0)
    messages = [old_user, old_reply, cur_user, cur_reply, rt_note]

    async def no_summary(*_a, **_k):
        raise RuntimeError("skip summary")

    monkeypatch.setattr("openprogram.runtime.context.compaction.bounded_summary.summarize_text", no_summary)
    prepared = asyncio.run(RequestCompactor().prepare(ProviderContext(messages=messages), model, SimpleStreamOptions(max_tokens=256)))
    rendered_text = " ".join(
        m.content if isinstance(m.content, str) else " ".join(getattr(b, "text", "") for b in m.content)
        for m in prepared.messages
    )
    assert "MUST_SURVIVE_CURRENT_TASK" in rendered_text

    # When TOO_LARGE is raised, expect_break must NOT have been recorded.
    calls.clear()
    too_big = UserMessage(content="huge " * 5000, timestamp=0)
    with pytest.raises(ValueError, match="does not fit"):
        asyncio.run(RequestCompactor().prepare(ProviderContext(messages=[too_big]), model, SimpleStreamOptions(max_tokens=256)))
    assert calls == []


def test_request_compactor_summarized_emits_user_role(monkeypatch):
    model = _model(window=6000, max_tokens=512)
    messages = [
        UserMessage(content="Task 1", timestamp=0),
        AssistantMessage(content=[TextContent(text="details " * 6000)], api=model.api, provider=model.provider, model=model.id, timestamp=0),
        AssistantMessage(content=[TextContent(text="Current step.")], api=model.api, provider=model.provider, model=model.id, timestamp=0),
    ]

    async def fake_summary(*_a, **_k):
        return "short summary"

    monkeypatch.setattr("openprogram.runtime.context.compaction.bounded_summary.summarize_text", fake_summary)
    prepared = asyncio.run(RequestCompactor().prepare(ProviderContext(messages=messages), model, SimpleStreamOptions(max_tokens=512)))
    summary_msgs = [m for m in prepared.messages if "[Earlier execution summary]" in (m.content if isinstance(m.content, str) else getattr(m.content[0], "text", ""))]
    assert summary_msgs and summary_msgs[0].role == "user"


def test_picture_only_user_message_preserves_turn_context_on_live_and_replay(tmp_path):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    img_path = media_dir / "abc.png"
    import base64
    img_path.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="))

    g = Graph()
    entries = turn_context.put([], turn_context.ATTACHMENT, "date", "Today is 2026-12-03.")
    meta = {
        **turn_context.node_metadata(entries),
        "media": [{"sha": "abc", "mime": "image/png", "index": 0, "path": str(img_path)}],
    }
    g.add(Call(id="u1", role=ROLE_USER, output="", predecessor="ROOT", metadata=meta))
    g.add(Call(id="u2", role=ROLE_USER, output="", predecessor="u1", metadata={"model_input": "expanded skill prompt"}))

    rendered = render_dag_messages(g, ["u1", "u2"], str(tmp_path))
    assert len(rendered) == 2
    assert any(getattr(b, "type", None) == "image" for b in rendered[0].content)
    assert any(getattr(b, "type", None) == "text" and "Today is 2026-12-03." in b.text for b in rendered[0].content)
    assert any(getattr(b, "type", None) == "text" and "expanded skill prompt" in b.text for b in rendered[1].content)

    # Live injection on picture-only message appends TextContent consistently
    live = [UserMessage(content=[ImageContent(data="AAAA", mime_type="image/png")], timestamp=0)]
    assert _inject_memory_prefetch(live, "Today is 2026-12-03.") is True
    assert [getattr(b, "type", None) for b in live[0].content] == ["image", "text"]

    # last_sections & turn_view must include picture-only user nodes
    g_sec = Graph()
    sec_entries = turn_context.put([], turn_context.SECTION, "open_work", "<open_work>do x</open_work>")
    sec_entries = turn_context.put(sec_entries, turn_context.ATTACHMENT, "date", "Today is 2026-12-03.")
    g_sec.add(Call(id="u_pic", role=ROLE_USER, output="", predecessor="ROOT", metadata={
        **turn_context.node_metadata(sec_entries),
        "media": [{"sha": "abc", "mime": "image/png", "index": 0, "path": str(img_path)}],
    }))
    assert "open_work" in turn_context.last_sections(g_sec, ["u_pic"], turn_context.CONVERSATION)
    assert turn_context.turn_view(g_sec, ["u_pic"])["date"] == "Today is 2026-12-03."


def test_render_dag_messages_clears_reply_identity_after_round_start_reply():
    g = Graph()
    g.add(Call(id="u1", role=ROLE_USER, output="hi", predecessor="ROOT"))
    g.add(Call(
        id="a1", role=ROLE_LLM, output="done", predecessor="u1",
        metadata={
            "provider": "openai", "model": "gpt-5",
            "extra": {"blocks": [{"type": "round_start", "round": 0}, {"type": "text", "text": "done"}]},
        },
    ))
    # Orphaned code call not belonging to a1
    g.add(Call(id="c_orphan", role=ROLE_CODE, name="tool_x", input={}, output="res",
               caller="other_missing", predecessor=None, metadata={"tool_call_id": "tc_orphan"}))
    msgs = render_dag_messages(g, ["u1", "a1", "c_orphan"])
    orphan_assistant = [m for m in msgs if m.role == "assistant" and any(getattr(b, "id", None) == "tc_orphan" for b in m.content)]
    assert orphan_assistant and orphan_assistant[0].model == "history"


def test_caller_root_termination_and_spawn_root_and_tail_cycle_and_git_sort(tmp_path):
    from openprogram.runtime.agent.runtime.core import Runtime
    from openprogram.runtime.agent.scopes.site import entry_chat_messages
    from openprogram.runtime.context.scope import ProgramEntry, _call_id
    from openprogram.runtime.context import Context
    from openprogram.state.store import SessionNodeWriter

    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main")
    writer = SessionNodeWriter(store, "s1")
    writer.append(Call(id="ROOT", role=ROLE_USER, output="", metadata={"display": "root"}))
    writer.append(Call(id="u1", role=ROLE_USER, output="hello world", caller="ROOT", predecessor="ROOT"))
    writer.append(Call(id="a1", role=ROLE_LLM, output="hi back", caller="ROOT", predecessor="u1"))
    frame = Call(id="f1", role=ROLE_CODE, name="wf", caller="u1", predecessor=None)
    writer.append(frame)

    def _fn():
        pass

    ctx = Context(history="chat")
    entry = ProgramEntry(function=_fn, writer=writer, call_id=frame.id)
    chat_msgs = entry_chat_messages(entry, ctx)
    assert any("hello world" in (m.content if isinstance(m.content, str) else getattr(m.content[0], "text", "")) for m in chat_msgs)

    # Also check Runtime._render_history_messages with _call_id set to frame.id
    rt = Runtime(call=lambda *_a, **_k: "ok")
    tok = _call_id.set(frame.id)
    try:
        with Context(store=writer, history="chat").bind():
            rendered = rt._render_history_messages(ctx)
        assert any("hello world" in getattr(b, "text", "") for m in rendered for b in (m.content if isinstance(m.content, list) else []))
    finally:
        _call_id.reset(tok)
        rt.close()
        store.close()

    # render_context default head finds caller="ROOT" nodes
    g = Graph()
    g.add(Call(id="ROOT", role=ROLE_USER, output="", metadata={"display": "root"}))
    g.add(Call(id="u1", role=ROLE_USER, output="turn1", caller="ROOT", predecessor="ROOT"))
    assert "u1" in render_context(g)

    # unified spawn-root check
    from openprogram.runtime.context.session_dag.nodes import is_spawn_branch_root
    assert is_spawn_branch_root({"source": "agent_spawn"}) is True
    assert is_spawn_branch_root({"spawn_branch_root": True}) is True
    assert _sibling_key({"caller": "u1", "spawn_branch_root": True}) == ("u1", True)
    g2 = Graph()
    g2.add(Call(id="u1", role=ROLE_USER, output="main", predecessor="ROOT"))
    g2.add(Call(id="sp", role=ROLE_USER, output="secret", caller="u1", metadata={"source": "agent_spawn"}))
    assert "sp" not in render_path(g2, "u1")

    # bounded_tail cycle guard
    gc = Graph()
    gc.add(Call(id="a", role=ROLE_CODE, name="x", caller="b", output="1"))
    gc.add(Call(id="b", role=ROLE_CODE, name="y", caller="a", output="2"))
    ids, _ = bounded_tail(gc, ["a", "b"], 1000)
    assert set(ids) <= {"a", "b"}

    # _sorted_by_created_at missing sorts last, mixed str/float works
    rows = [
        {"id": "missing1"},
        {"id": "t2", "created_at": 20.0},
        {"id": "t1", "created_at": "1970-01-01T00:00:10Z"},
        {"id": "missing2", "created_at": None},
    ]
    ordered = [r["id"] for r in _sorted_by_created_at(rows)]
    assert ordered == ["t1", "t2", "missing1", "missing2"]
