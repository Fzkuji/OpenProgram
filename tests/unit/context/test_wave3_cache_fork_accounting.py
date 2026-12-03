"""Wave 3 regression tests for prompt cache, fork compaction, hold, and accounting."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from openprogram.models.providers.types import (
    AssistantMessage,
    Model,
    ModelCost,
    SimpleStreamOptions,
    TextContent,
    UserMessage,
)


def _test_model(**updates) -> Model:
    base = Model(
        id="test-model",
        name="Test Model",
        api="openai-completions",
        provider="openai",
        base_url="https://example.invalid",
        cost=ModelCost(input=0, output=0, cache_read=0, cache_write=0),
        context_window=128_000,
        max_tokens=4096,
    )
    return base.model_copy(update=updates) if updates else base


def test_assembled_prompt_preserves_metadata_and_logs_builder_errors(caplog):
    from openprogram.runtime.context.prompt_assembly import components

    components.register(
        components.ContextComponent(
            name="_wave3_boom",
            layer="L0",
            order=999,
            condition=lambda _a: True,
            build=lambda _a: 1 / 0,  # raises ZeroDivisionError
        )
    )
    try:
        agent = SimpleNamespace(id="a1", name="TestAgent", system_prompt="inline")
        with caplog.at_level(logging.WARNING, logger=components.__name__):
            prompt = components.build_system_prompt(agent)
        assert isinstance(prompt, str)
        assert isinstance(prompt, components.AssembledPrompt)
        assert "_wave3_boom" in caplog.text

        composed = components.remember_composed([("base", prompt), ("tail", "\n\nextra")])
        assert isinstance(composed, components.AssembledPrompt)
        # Works via AssembledPrompt attributes even if process-local caches are cleared
        with components._RECENT_LOCK:
            components._RECENT_SECTIONS.clear()
            components._RECENT_PARTS.clear()
        secs = components.prompt_sections(prompt)
        parts = components.prompt_parts(composed)
        assert secs and any(row["name"] == "base" for row in secs)
        assert parts and parts[-1] == ("tail", "\n\nextra")
    finally:
        components._REGISTRY["L0"] = [
            c for c in components._REGISTRY["L0"] if c.name != "_wave3_boom"
        ]


def test_active_head_and_summarised_since_are_branch_scoped(tmp_path):
    from openprogram.runtime.context.model import Context
    from openprogram.runtime.context.prompt_assembly import system_prompt_node, turn_context
    from openprogram.state.store import SessionNodeWriter, _current_turn_id
    from openprogram.state.store.session.nodes import Call
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("s1", "main")
        store.create_session("s2", "main")
        w1 = SessionNodeWriter(store, "s1")
        w1.append(Call(id="u1", role="user", output="hi", predecessor="ROOT"))
        w1.append(Call(id="a1", role="llm", output="ok", predecessor="u1", metadata={"status": "done"}))
        # Sibling branch from ROOT
        w1.append(Call(id="u2_sib", role="user", output="sib", predecessor="ROOT"))
        w1.append(Call(id="a2_sib", role="llm", output="sib-ok", predecessor="u2_sib", metadata={"status": "done"}))
        # Summary covering ONLY sibling branch
        w1.append(Call(
            id="sum_sib",
            role="llm",
            name="context/summary",
            output="sib summary",
            caller="ROOT",
            predecessor="ROOT",
            metadata={"covers_ids": ["u2_sib", "a2_sib"]},
        ))

        w2 = SessionNodeWriter(store, "s2")
        w2.append(Call(id="u_other", role="user", output="other", predecessor="ROOT"))

        tok = _current_turn_id.set("u_other")
        try:
            # Foreign turn id must not leak into s1; Context.head_id takes precedence
            with Context.for_session(store, "s1", head_id="a1").bind():
                assert system_prompt_node._active_head_id(store, "s1") == "a1"
            assert system_prompt_node._active_head_id(store, "s1") != "u_other"
        finally:
            _current_turn_id.reset(tok)

        sp_node = Call(id="sp1", seq=1, role="code", name="context/system_prompt", output="sys")
        assert not turn_context._summarised_since(store, "s1", sp_node, head_id="a1")
        assert turn_context._summarised_since(store, "s1", sp_node, head_id="a2_sib")
    finally:
        store.close()


def test_tool_epoch_stored_reads_bound_turn_store(tmp_path):
    from openprogram.runtime.agent.loop import tool_epoch
    from openprogram.runtime.context.model import Context
    from openprogram.runtime.context.prompt_assembly.tool_snapshot_node import record_tool_snapshot
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("s_epoch", "main")
        record_tool_snapshot(
            store,
            "s_epoch",
            tools=[SimpleNamespace(name="bash")],
            epoch={"key": "ep1", "withheld": ["dangerous"], "submit": None},
        )
        with Context.for_session(store, "s_epoch").bind():
            rec = tool_epoch._stored("s_epoch", "ep1")
        assert rec is not None
        assert rec.key == "ep1"
        assert "dangerous" in rec.withheld
    finally:
        store.close()


def test_fork_forwards_options_uses_measure_and_falls_back(monkeypatch):
    from openprogram.models.providers.types import Context as ProviderContext
    from openprogram.runtime.context.compaction import bounded_summary, fork, summarize
    from openprogram.runtime.context.token_accounting import measure

    fork.forget()
    measure.forget()
    model = _test_model(context_window=10_000, max_tokens=2000)
    ctx = ProviderContext(
        system_prompt="sys",
        messages=[
            UserMessage(content=[TextContent(text="hello")], timestamp=1),
            AssistantMessage(content=[TextContent(text="world")], api=model.api, provider=model.provider, model=model.id, timestamp=2),
        ],
    )
    opts = SimpleStreamOptions(
        api_key="k-secret",
        headers={"X-Custom": "1"},
        transport="websocket",
        max_retry_delay_ms=1234,
    )
    fork.remember_request("s_fork", "a1", model, ctx, options=opts)

    seen_opts: list[SimpleStreamOptions] = []

    async def fake_summary_reply(_m, _c, o):
        seen_opts.append(o)
        return AssistantMessage(
            content=[TextContent(text="boom")],
            api=model.api,
            provider=model.provider,
            model=model.id,
            stop_reason="error",
            error_message="fork failed",
            timestamp=3,
        )

    monkeypatch.setattr(bounded_summary, "summary_reply", fake_summary_reply)

    src = fork.fork_source("s_fork", ["a1"], model, prompt="summarize", output_tokens=500)
    assert src is not None
    with pytest.raises(RuntimeError):
        asyncio.run(fork.summarize_by_fork(src, model, prompt="summarize", nudge="nudge", max_tokens=500, cancel_event=None))
    assert seen_opts[0].api_key == "k-secret"
    assert seen_opts[0].headers == {"X-Custom": "1"}
    assert seen_opts[0].transport == "websocket"
    assert seen_opts[0].max_retry_delay_ms == 1234

    # Measure calibration rejecting oversized fork
    measure.remember("s_fork", model, measure.Anchor(measured=9_800, estimate=200))
    assert fork.fork_source("s_fork", ["a1"], model, prompt="summarize", output_tokens=500) is None
    measure.forget("s_fork")

    # Summarizer falls back to _llm_summary on fork error instead of failing compaction
    summarizer = summarize.Summarizer(protect_first_n=0, keep_recent_tokens=1, keep_min_tokens=1, keep_min_messages=1)
    monkeypatch.setattr(summarizer, "find_cut_index", lambda *_a, **_k: 2)
    fallback_called: list[bool] = []

    async def fake_llm(**_k):
        fallback_called.append(True)
        return "## Goal\ndone\n## Instructions\nnone"

    monkeypatch.setattr(summarizer, "_llm_summary", fake_llm)
    res = asyncio.run(summarizer.summarise(
        messages=[
            {"id": "m1", "role": "user", "content": "a"},
            {"id": "m2", "role": "llm", "content": "b"},
            {"id": "m3", "role": "user", "content": "c"},
            {"id": "m4", "role": "llm", "content": "d"},
        ],
        model=model,
        fork=src,
    ))
    assert fallback_called == [True]
    assert not res.fell_back_to_structural
    assert "done" in res.summary_text
    fork.forget()
    measure.forget()


def test_measure_branch_isolation_and_compaction_invalidates_anchor(monkeypatch):
    from openprogram.runtime.context.token_accounting import measure

    measure.forget()
    model = _test_model()
    a1 = measure.Anchor(measured=50_000, estimate=40_000)
    a2 = measure.Anchor(measured=12_000, estimate=10_000)
    measure.remember("s_m", model, a1, branch_id="b1")
    measure.remember("s_m", model, a2, branch_id="b2")
    assert measure.latest("s_m", model, branch_id="b1") == a1
    assert measure.latest("s_m", model, branch_id="b2") == a2
    measure.forget("s_m", branch_id="b1")
    assert measure.latest("s_m", model, branch_id="b1") is None
    assert measure.latest("s_m", model, branch_id="b2") == a2
    measure.forget()


def test_hold_reactive_bypass_manual_clear_across_branches_and_no_failed_event(tmp_path, monkeypatch):
    from openprogram.runtime.context.compaction.hold import FAILS_MOST, default_hold, hold_key
    from openprogram.runtime.context.compaction.summarize import Summary
    from openprogram.runtime.context.engine import DefaultContextEngine
    from openprogram.state.store.session.session_store import SessionStore

    default_hold.clear()
    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("s_h", "main")
        for i in range(4):
            prev = f"a{i - 1}" if i > 0 else "ROOT"
            store.append_message("s_h", {"id": f"u{i}", "role": "user", "content": "turn " * 50, "predecessor": prev})
            store.append_message("s_h", {"id": f"a{i}", "role": "assistant", "content": "ans " * 50, "predecessor": f"u{i}", "status": "done"})
        store.set_head("s_h", "a3")

        monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
        eng = DefaultContextEngine()
        model = _test_model()

        import time
        # Simulate 3 recent failures on branch "branch-x"
        k_branch = hold_key("s_h", model, "branch-x")
        now_t = time.monotonic()
        for n in range(FAILS_MOST):
            default_hold.failed(k_branch, "429", now=now_t - (FAILS_MOST - n))

        monkeypatch.setattr("openprogram.runtime.context.engine._turn_branch", lambda _sid: "branch-x")
        monkeypatch.setattr(eng.summarizer, "find_cut_index", lambda *_a, **_k: 2)

        reactive_calls: list[bool] = []

        async def ok_summary(**_k):
            reactive_calls.append(True)
            return Summary(
                summary_text="## Goal\nshort\n## Instructions\nnone",
                cut_idx=2,
                summarised_count=2,
                summarised_tokens=100,
                previous_summary_used=False,
                duration_ms=1,
            )

        monkeypatch.setattr(eng.summarizer, "summarise", ok_summary)

        events: list[dict] = []
        held_res = asyncio.run(eng.compact(
            agent=None, session_id="s_h", model=model, on_event=events.append, user_initiated=False,
        ))
        assert held_res.no_op and held_res.held and "paused" in (held_res.error or "")
        assert all(ev["data"]["type"] != "compaction_failed" for ev in events)

        # Reactive compaction bypasses the hold
        reactive_res = asyncio.run(eng.compact(
            agent=None, session_id="s_h", model=model, on_event=events.append,
            user_initiated=False, trigger="reactive",
        ))
        assert reactive_calls == [True]
        assert reactive_res.ok and not reactive_res.no_op

        # Re-hold branch-x, then run manual /compact from outside branch (branch=None) -> clears branch-x hold
        now_t = time.monotonic()
        for n in range(FAILS_MOST):
            default_hold.failed(k_branch, "429", now=now_t - (FAILS_MOST - n))
        monkeypatch.setattr("openprogram.runtime.context.engine._turn_branch", lambda _sid: None)
        manual_res = asyncio.run(eng.compact(
            agent=None, session_id="s_h", model=model, on_event=events.append, user_initiated=True,
        ))
        assert manual_res.ok and not manual_res.no_op
        assert default_hold.held(k_branch) is None
    finally:
        default_hold.clear()
        store.close()


def test_tokens_special_strings_media_and_bounded_summary_stop(monkeypatch):
    from openprogram.runtime.context.compaction import bounded_summary
    from openprogram.runtime.context.token_accounting import tokens

    # <|endoftext|> must not fail in _tiktoken_count
    special_count = tokens._text_tokens("<|endoftext|> hello world " * 5)
    assert special_count > 0

    # Video/audio and dict list content blocks are counted
    msg_blocks = SimpleNamespace(
        content=[
            SimpleNamespace(type="video", data="abc"),
            SimpleNamespace(type="audio", data="def"),
            SimpleNamespace(type="tool_result", content=[SimpleNamespace(type="image", data="ghi")]),
        ],
    )
    assert tokens.estimate_message_tokens(msg_blocks) >= 3 * tokens._PER_IMAGE_TOKENS

    dict_with_list = {
        "role": "user",
        "content": [{"type": "text", "text": "hello " * 20}, {"type": "image", "data": "xyz"}],
    }
    assert tokens.estimate_message_tokens(dict_with_list) >= tokens._PER_IMAGE_TOKENS

    # bounded_summary accepts complete stop_reason='stop' reply even if tiktoken slightly exceeds max_tokens
    model = _test_model(context_window=128_000, max_tokens=20)

    async def fake_reply(_m, _c, _o):
        return AssistantMessage(
            content=[TextContent(text="word " * 30)],
            api=model.api,
            provider=model.provider,
            model=model.id,
            stop_reason="stop",
            timestamp=0,
        )

    monkeypatch.setattr(bounded_summary, "summary_reply", fake_reply)
    out = asyncio.run(bounded_summary.summarize_text(
        "source text", model, SimpleStreamOptions(), instruction="i", max_tokens=10,
    ))
    assert "word" in out


def test_restore_apply_patch_view_audience_and_branch_session_artifacts(tmp_path):
    from openprogram.runtime.context.compaction.restore import file_lists
    from openprogram.runtime.context.compaction.view import load_compaction_view
    from openprogram.runtime.context.session_dag.branch_session import branch_session
    from openprogram.state.store import SessionNodeWriter
    from openprogram.state.store.session.nodes import Call
    from openprogram.state.store.session.session_store import SessionStore

    # 1. apply_patch tracked in restore.file_lists
    patch_input = {"patch": "*** Begin Patch\n*** Update File: a.py\n*** Add File: b.py\n*** Delete File: c.py\n*** End Patch"}
    c_patch = Call(id="p1", role="code", name="apply_patch", input=patch_input, output="ok", caller="a1")
    files = file_lists([c_patch], ["a1"], None)
    assert files["modified"] == ["a.py", "b.py", "c.py"]

    # 2. CompactionView preserves audience across candidate_messages & branch_session copies media/tool_results
    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("src", "main")
        w = SessionNodeWriter(store, "src")
        w.append(Call(id="u1", role="user", output="hi 1 " * 40, predecessor="ROOT",
                      metadata={"turn_context": [{"kind": "section", "id": "memory", "text": "secret mem"}]}))
        w.append(Call(id="a1", role="llm", output="ok 1 " * 40, predecessor="u1", metadata={"status": "done"}))
        w.append(Call(id="u2", role="user", output="hi 2 " * 40, predecessor="a1"))
        w.append(Call(id="a2", role="llm", output="ok 2 " * 40, predecessor="u2", metadata={"status": "done"}))
        store.set_head("src", "a2")

        src_dir = store._session_dir("src")
        (src_dir / "media").mkdir(parents=True, exist_ok=True)
        (src_dir / "media" / "pic.png").write_bytes(b"png")
        (src_dir / "tool_results").mkdir(parents=True, exist_ok=True)
        (src_dir / "tool_results" / "out.txt").write_text("tool-out", encoding="utf-8")

        view = load_compaction_view(store, "src", "a2", audience="own_prompt")
        cand = view.candidate_messages("summary", 2)
        assert cand  # rendered without error and carries audience
        assert view.audience == "own_prompt"

        branched_id = branch_session("src", "a2", store=store)
        dst_dir = store._session_dir(branched_id)
        assert (dst_dir / "media" / "pic.png").read_bytes() == b"png"
        assert (dst_dir / "tool_results" / "out.txt").read_text(encoding="utf-8") == "tool-out"
    finally:
        store.close()
