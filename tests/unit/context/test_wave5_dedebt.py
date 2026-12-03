"""Wave 5 regression tests for structural de-debt and accounting invariants."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from openprogram.models.providers.types import UserMessage


def test_assembly_context_populated_during_assemble_and_reset():
    from openprogram.runtime.context.prompt_assembly import components

    seen: list[components.AssemblyContext] = []

    def probe_build(_agent):
        seen.append(components.current_assembly_context())
        return "probe"

    comp = components.ContextComponent(
        name="_wave5_probe",
        layer="L0",
        order=998,
        build=probe_build,
    )
    components.register(comp)
    try:
        agent = SimpleNamespace(id="a1", name="TestAgent", system_prompt="hi")
        components.build_system_prompt(
            agent,
            channel="telegram",
            tools=[SimpleNamespace(name="bash")],
            additional_working_dirs=["/tmp/extra"],
            plan_mode=True,
            chat_delivery="telegram",
            catalog_beside=True,
        )
        assert len(seen) == 1
        ctx = seen[0]
        assert isinstance(ctx, components.AssemblyContext)
        assert ctx.channel == "telegram"
        assert ctx.chat_delivery == "telegram"
        assert len(ctx.tools or []) == 1
        assert ctx.additional_working_dirs == ["/tmp/extra"]
        assert ctx.plan_mode is True
        assert ctx.catalog_beside is True
        # Cleanly reset after build_system_prompt returns
        outside = components.current_assembly_context()
        assert outside.channel == ""
        assert outside.plan_mode is False
    finally:
        components.unregister("_wave5_probe", "L0")


def test_exec_call_options_and_shared_execution_lifecycle():
    from openprogram.runtime.agent.runtime.core import Runtime
    from openprogram.runtime.agent.runtime.shared import _ExecCallOptions, _current_exec_state

    opts = _ExecCallOptions(model="openai:gpt-5")
    assert opts.max_iterations == 20
    assert opts.tool_choice == "auto"

    rt = Runtime(call=lambda content, **_k: f"echo:{content[-1]['text']}")
    try:
        assert rt.exec("hello", timeout_s=5) == "echo:hello"
        assert _current_exec_state.get() is None
        assert asyncio.run(rt.async_exec("world", timeout_s=5)) == "echo:world"
        assert _current_exec_state.get() is None
    finally:
        rt.close()


def test_turn_outcome_snapshot_on_turn_request():
    from openprogram.runtime.agent.turns.request import TurnOutcome, TurnRequest

    req = TurnRequest(session_id="s1", user_text="hi", agent_id="main", source="web")
    req.last_round_text = "done"
    req.structured_output = {"ok": True}
    req.structured_output_mode = "json_schema"
    req.structured_output_attempt = 2

    outcome = req.outcome
    assert isinstance(outcome, TurnOutcome)
    assert outcome.last_round_text == "done"
    assert outcome.structured_output == {"ok": True}
    assert outcome.structured_output_mode == "json_schema"
    assert outcome.structured_output_attempt == 2
    with pytest.raises(AttributeError):
        outcome.last_round_text = "mutated"  # type: ignore[misc]


def test_usage_tracker_thread_safety_compaction_immutability_and_cache_rate(tmp_path, monkeypatch):
    from openprogram.runtime.context.token_accounting.usage import UsageTracker
    from openprogram.runtime.context.types import UsageState
    from openprogram.state.store.session.session_store import SessionStore

    state = UsageState(
        last_prompt_tokens=200,
        last_cache_read_tokens=800,
        last_cache_write_tokens=1000,
    )
    assert state.cache_hit_rate() == pytest.approx(800 / 2000)

    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("s_u", "main")
        monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
        tracker = UsageTracker()

        # Interleave a sibling-branch record_turn during _selected_branch lookup;
        # cumulative counts from BOTH turns must be preserved under _lock.
        interleaved = False

        def intercept_selected(_sid: str):
            nonlocal interleaved
            if not interleaved:
                interleaved = True
                tracker.record_turn(
                    "s_u",
                    usage={"input_tokens": 100, "output_tokens": 20},
                    branch_id="b1",
                )
            return "b0"

        monkeypatch.setattr(tracker, "_selected_branch", intercept_selected)
        tracker.record_turn(
            "s_u",
            usage={"input_tokens": 10, "output_tokens": 5},
            branch_id="b0",
        )

        snap_before = tracker.get("s_u")
        assert snap_before.turn_count == 2
        assert snap_before.cumulative_prompt_tokens == 110

        after = tracker.record_compaction("s_u")
        assert after.compaction_count == 1
        # Returned snapshot before compaction must not be mutated in place
        assert snap_before.compaction_count == 0
    finally:
        store.close()


def test_session_stats_no_deferred_double_count_when_catalog_not_in_system(monkeypatch):
    from openprogram.runtime.context.token_accounting import session_stats as stats

    fake_tools = [SimpleNamespace(name="t_loaded", description="Loaded tool", parameters={}),
                  SimpleNamespace(name="t_def", description="Deferred tool", parameters={})]
    monkeypatch.setattr(
        "openprogram.runtime.context.token_accounting.breakdown.compute_call_breakdown",
        lambda **_k: {
            "system_prompt": 500,
            "messages": 100,
            "tools_schema": 80,
            "mcp_tools": 0,
            "tools": [
                {"name": "t_loaded", "tokens": 80, "deferred": False, "server": ""},
                {"name": "t_def", "tokens": 200, "deferred": True, "server": ""},
            ],
        },
    )

    bd_beside = stats._classify(
        session_id="s1",
        sess={"agent_id": "main"},
        model_id="m",
        latest_system="base prompt without catalog",
        recorded_sections=[{"name": "capabilities", "chars": 20}],
        agent_view=None,
        msgs=[],
        message_rows=[],
        branch=[],
        tools=fake_tools,
        latest_tools=[],
        has_tool_snapshot=False,
        recorded_tool_rows=[],
        ctx_window=10_000,
    )
    assert bd_beside["tools_deferred_catalog"] == 200
    assert bd_beside["system_prompt"] == 500

    bd_inline = stats._classify(
        session_id="s1",
        sess={"agent_id": "main"},
        model_id="m",
        latest_system="base prompt\n<deferred-tools>t_def</deferred-tools>",
        recorded_sections=[{"name": "capabilities", "chars": 20}],
        agent_view=None,
        msgs=[],
        message_rows=[],
        branch=[],
        tools=fake_tools,
        latest_tools=[],
        has_tool_snapshot=False,
        recorded_tool_rows=[],
        ctx_window=10_000,
    )
    assert bd_inline["system_prompt"] == 300


def test_commit_views_renders_summary_as_user_message():
    from openprogram.runtime.context.commit.views import render_commit
    from openprogram.state.store.session.context_commit.types import ContextCommit, ContextItem

    commit = ContextCommit(
        id="c1",
        session_id="s1",
        commit_parent=None,
        created_at=1.0,
        head_node_id="n1",
        rules_version="v1",
        total_tokens=15,
        items=[
            ContextItem(source_node_id="s1", role="summary", state="summary", rendered="recap", tokens=10),
            ContextItem(source_node_id="u1", role="user", state="full", rendered="next", tokens=5),
        ],
    )
    msgs = render_commit(commit)
    assert isinstance(msgs[0], UserMessage)
    assert "[Summary]\nrecap" in msgs[0].content[0].text


def test_review_fixes_cas_guard_anchors_reset_optional_list_codex_and_scope_rollback(tmp_path, monkeypatch):
    from openprogram.runtime.agent import decision
    from openprogram.runtime.agent.scopes import state as call_state
    from openprogram.runtime.agent.provider_runtimes import openai_codex
    from openprogram.runtime.agent.runtime.core import Runtime
    from openprogram.runtime.agent.runtime.shared import _current_tools
    from openprogram.runtime.context.compaction.request import RequestCompactor
    from openprogram.runtime.context.token_accounting import measure
    from openprogram.state.store import SessionNodeWriter, _store
    from openprogram.state.store.session.nodes import Call
    from openprogram.state.store.session.session_store import SessionStore

    # 1. call_state + mark_execution_terminal preserves 'cancelling' and promotes 'paused'
    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("s_cas", "main")
        w = SessionNodeWriter(store, "s_cas")
        w.append(Call(id="fn_cancel", role="code", name="work", metadata={"status": "cancelling"}))
        w.append(Call(id="fn_paused", role="code", name="work", metadata={"status": "paused"}))

        tok = _store.set(w)
        try:
            call_state._update_function_call_exit(
                pending_id="fn_cancel",
                output="done",
                error=None,
                status="completed",
                expose="io",
                started_at=1.0,
                ended_at=2.0,
            )
            assert w.load().nodes["fn_cancel"].metadata["status"] == "cancelling"

            call_state._update_function_call_exit(
                pending_id="fn_paused",
                output="done",
                error=None,
                status="completed",
                expose="io",
                started_at=1.0,
                ended_at=2.0,
            )
            assert w.load().nodes["fn_paused"].metadata["status"] == "completed"
        finally:
            _store.reset(tok)
    finally:
        store.close()

    # 2. RequestCompactor.reset_anchors clears local anchors
    rc = RequestCompactor(session_id="s_rc")
    rc._anchors["k"] = measure.Anchor(measured=5000, estimate=1000)
    rc.reset_anchors()
    assert rc._anchors == {}

    # 3. decision._callable_entry normalizes Optional[list[str]] -> list
    def fn_opt(tags: list[str] | None = None) -> str:
        """Tag helper."""
        return "ok"

    _name, spec = decision._callable_entry(fn_opt, None)
    assert spec["input"]["tags"]["type"] is list

    # 4. OpenAICodexRuntime._resolve_session_model only attaches headers to Codex models
    monkeypatch.setattr(openai_codex, "require_sign_in", lambda *_a: None)
    monkeypatch.setattr(openai_codex, "ensure_codex_model_registered", lambda *_a: None)
    codex_rt = Runtime(call=lambda *_a, **_k: "ok")
    codex_rt.__class__ = openai_codex.OpenAICodexRuntime  # type: ignore[misc]
    other_model = SimpleNamespace(provider="anthropic", id="claude-sonnet-4", headers={"X": "1"})
    monkeypatch.setattr(Runtime, "_resolve_session_model", lambda _self: other_model)
    assert codex_rt._resolve_session_model() is other_model
    codex_rt.close()

    # 5. _open_model_call_node failure does not leak ContextVars
    rt = Runtime(call=lambda *_a, **_k: "ok")
    monkeypatch.setattr(rt, "_open_model_call_node", lambda **_k: (_ for _ in ()).throw(RuntimeError("open boom")))
    try:
        with pytest.raises(RuntimeError, match="open boom"):
            rt.exec("hello", tools=[SimpleNamespace(name="dummy")])
        assert _current_tools.get() is None
    finally:
        rt.close()

    # 6. Malformed tools_deny=[{}] does not leak _current_tools or _current_call_model
    from openprogram.runtime.agent.runtime.shared import _current_call_model

    before_tools = _current_tools.get()
    before_model = _current_call_model.get()
    bad_rt = Runtime(call=lambda *_a, **_k: "ok")
    try:
        with pytest.raises(TypeError):
            bad_rt.exec("oops", tools=[], tools_deny=[{}])  # type: ignore[list-item]
        assert _current_tools.get() is before_tools
        assert _current_call_model.get() == before_model
    finally:
        bad_rt.close()

    # 7. prompt_parts prefers AssembledPrompt._sections over global _RECENT_PARTS
    from openprogram.runtime.context.prompt_assembly import components

    components.remember_composed([("extra", "same")])
    assembled = components.AssembledPrompt(
        "same",
        sections=[{"name": "system", "chars": 4}],
    )
    assert components.prompt_parts(assembled) == [("system", "same")]
