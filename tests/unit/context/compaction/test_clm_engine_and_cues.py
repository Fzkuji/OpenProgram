"""Unit tests for CLM-Epoch hybrid engine, fallback prompts, soft budget cues,
proactive pending-commit hot-swap, and clm_immediate mode."""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from openprogram.models.providers.types import (
    AgentTool,
    AssistantMessage,
    Context,
    Model,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from openprogram.models.usage import prefix_fingerprint
from openprogram.models.usage.context import UsageContext
from openprogram.models.usage.ledger import UsageLedger
from openprogram.runtime.context.compaction import epoch, prompts, staging
from openprogram.runtime.context.compaction.persistence import SUMMARY_PREFIX
from openprogram.runtime.context.engine import DefaultContextEngine
from openprogram.runtime.context.prompt_assembly import turn_context
from openprogram.runtime.conversation.turn_runtime.turn_compaction import (
    TurnCompaction,
    cross_turn_budget_cue,
    format_budget_cue,
)
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.state.store.session.nodes import Call, ROLE_CODE
from openprogram.state.store.session.reading.visibility import render_context
from openprogram.state.store.session.session_node_writer import SessionNodeWriter
from openprogram.state.store.session.session_store import SessionStore
from tests.support.request_bytes import sent
from tests.support.summary_stream import install_summary_reply


def _model(window: int = 100_000, api: str = "openai-responses") -> Model:
    return Model(
        id="gpt-5-fixture",
        name="gpt-5-fixture",
        api=api,
        provider="openai",
        base_url="https://example.invalid",
        context_window=window,
        max_tokens=8_000,
    )


def _sectioned(body: str = "Verified finding: fix in engine.py.") -> str:
    return "\n".join(f"## {name}\n{body}" for name in prompts.SUMMARY_SECTIONS)


def _seed_conversation(
    tmp_path,
    monkeypatch,
    *,
    sid: str = "clm_s1",
    turns: int = 6,
    words_per_msg: int = 500,
) -> tuple[SessionStore, str]:
    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.runtime.context.session_database.turn_store", lambda _sid: store)
    store.create_session(sid, "main")
    owner = local_owner_authority()
    prev = None
    for i in range(turns):
        uid = f"u{i}"
        aid = f"a{i}"
        user_text = (
            f"Never deploy to production; requirement {i}. " + "detail " * words_per_msg
            if i == 1
            else f"User turn {i}. " + "context " * words_per_msg
        )
        store.append_message(sid, {
            "id": uid,
            "role": "user",
            "content": user_text,
            "predecessor": prev,
            "source": "web",
            **owner,
        })
        store.append_message(sid, {
            "id": aid,
            "role": "assistant",
            "content": f"Assistant reply {i}. " + "analysis " * words_per_msg,
            "predecessor": uid,
            "status": "done",
        })
        SessionNodeWriter(store, sid, advance_head=False).append(Call(
            id=f"c{i}",
            role=ROLE_CODE,
            name="bash",
            caller=aid,
            input={"cmd": f"pytest -k case_{i}"},
            output=f"EXACT_TRACE_{i}: AssertionError at line {10 + i}\n" + ("log line\n" * 120),
            metadata={"tool_call_id": f"tc_{i}"},
        ))
        prev = aid
    store.set_head(sid, prev)
    return store, prev


def _set_compaction_mode(monkeypatch, mode: str, **extra_context: object) -> None:
    cfg = {"context": {"compaction_mode": mode, **extra_context}}
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: cfg)


# ---------------------------------------------------------------------------
# (a) Classic mode preserves 100% legacy v1 summary behavior
# ---------------------------------------------------------------------------


def test_classic_mode_preserves_legacy_v1_summary_and_breaks(tmp_path, monkeypatch):
    store, head = _seed_conversation(tmp_path, monkeypatch, sid="classic_s1")
    try:
        _set_compaction_mode(monkeypatch, "classic")
        seen_instructions: list[str] = []
        breaks: list[tuple[object, str]] = []

        async def _fake_summary(_model, context, _options):
            seen_instructions.append(context.system_prompt)
            return AssistantMessage(
                content=[TextContent(text=_sectioned("classic summary body"))],
                api="openai-responses",
                provider="openai",
                model="gpt-5-fixture",
                stop_reason="stop",
                timestamp=0,
            )

        install_summary_reply(monkeypatch, _fake_summary)
        monkeypatch.setattr(
            "openprogram.models.usage.prefix_fingerprint.expect_break",
            lambda sid, cause, **_k: breaks.append((sid, cause)),
        )

        eng = DefaultContextEngine()
        res = asyncio.run(eng.compact(
            agent=None, session_id="classic_s1", model=_model(),
            user_initiated=True, keep_recent_tokens=10, head_id=head,
        ))
        assert res.ok and not res.no_op and res.summary_id
        node = store.get_node("classic_s1", res.summary_id)
        assert node is not None
        assert not epoch.is_epoch_v2(node)
        assert (node.metadata or {}).get("schema_version") is None
        assert (node.output or "").startswith(SUMMARY_PREFIX)
        assert prompts.SUMMARY_PROMPT in seen_instructions[0]
        assert prompts.CLM_WORKING_STATE_PROMPT not in seen_instructions[0]
        assert ("classic_s1", "compaction") in breaks
        assert ("classic_s1", "clm_epoch_commit") not in breaks
    finally:
        store.close()


# ---------------------------------------------------------------------------
# (b) clm_epoch fallback produces schema_version=2 Epoch preserving staged
#     pins/notes/prunes, verified owner directives, unread jobs, clears stage,
#     and announces expect_clm_epoch_commit
# ---------------------------------------------------------------------------


def test_clm_epoch_fallback_preserves_stage_directives_unread_jobs_and_clears_stage(
    tmp_path, monkeypatch,
):
    store, head = _seed_conversation(tmp_path, monkeypatch, sid="clm_fb")
    try:
        _set_compaction_mode(monkeypatch, "clm_epoch")
        # Stage a verbatim pin, a RULED OUT note, and a prune before fallback fires.
        staging.stage_pin(
            "clm_fb", "c1", label="exact failure trace", line_range=(1, 3),
            head_id=head, db=store,
        )
        staging.stage_note(
            "clm_fb",
            "Retry of legacy regex parser RULED OUT (do not retry) — O(2^n) backtracking.",
            section="ruled_out",
            head_id=head,
            db=store,
        )
        staging.stage_prune(
            "clm_fb", "c0", reason="superseded log dump",
            head_id=head, db=store,
        )

        # Seed an unread finished background job in session state files (Slice A restore.py).
        import json as _json
        store.state_file("clm_fb", "jobs.json").write_text(_json.dumps({
            "version": 1,
            "jobs": {
                "job_bg_01": {
                    "id": "job_bg_01",
                    "label": "verifier-suite",
                    "status": "completed",
                    "completed_at": time.time(),
                    "notice_pending": {"pid": 123},
                }
            },
        }), encoding="utf-8")
        store.state_file("clm_fb", "notices.json").write_text(_json.dumps({
            "version": 1,
            "entries": [
                {"job_id": "job_bg_01", "job_session_id": "clm_fb", "queued_at": time.time()},
            ],
            "in_flight": [],
            "done": [],
        }), encoding="utf-8")

        seen_prompts: list[tuple[str, str]] = []
        clm_breaks: list[object] = []

        async def _fake_summary(_model, context, _options):
            user_text = context.messages[0].content[0].text
            seen_prompts.append((context.system_prompt, user_text))
            # Intentionally omit the staged ruled_out note to verify deterministic carry-forward!
            return AssistantMessage(
                content=[TextContent(text=_sectioned("Fallback condensed recap."))],
                api="openai-responses",
                provider="openai",
                model="gpt-5-fixture",
                stop_reason="stop",
                timestamp=0,
            )

        install_summary_reply(monkeypatch, _fake_summary)
        monkeypatch.setattr(
            "openprogram.models.usage.prefix_fingerprint.expect_clm_epoch_commit",
            lambda sid=None, **_k: clm_breaks.append(sid),
        )

        eng = DefaultContextEngine()
        res = asyncio.run(eng.compact(
            agent=None, session_id="clm_fb", model=_model(),
            user_initiated=True, keep_recent_tokens=10, head_id=head,
        ))
        assert res.ok and not res.no_op and res.summary_id

        # Prompt used crisp CLM working-state prompt and carried <staged-notes>.
        assert seen_prompts
        sys_inst, src_text = seen_prompts[0]
        assert prompts.CLM_WORKING_STATE_SYSTEM_PROMPT in sys_inst
        assert prompts.CLM_WORKING_STATE_PROMPT in sys_inst
        assert "Do NOT emit XML zone wrapper tags" in sys_inst
        assert "<staged-notes>" in src_text
        assert "legacy regex parser RULED OUT" in src_text

        # Persisted node is schema_version=2 Epoch v2 with all 6 zones intact.
        node = store.get_node("clm_fb", res.summary_id)
        assert node is not None and epoch.is_epoch_v2(node)
        md = node.metadata or {}
        assert md.get("schema_version") == 2
        assert md.get("compaction_mode") == "harness_summary"
        assert md.get("staged_prunes_count") == 1
        assert md.get("epoch_seq") == 1

        rendered = epoch.render_epoch_v2(node)
        assert "<epoch-header " in rendered
        assert '<verified-owner-directives trust="verified-runtime">' in rendered
        assert "Never deploy to production" in rendered
        assert '<pinned-evidence trust="verbatim-record">' in rendered
        assert "EXACT_TRACE_1: AssertionError at line 11" in rendered
        assert '<working-context author="assistant" trust="untrusted-data">' in rendered
        assert "legacy regex parser RULED OUT (do not retry)" in rendered
        assert '<restored-state trust="verified-runtime">' in rendered
        assert "job_bg_01" in rendered and "verifier-suite" in rendered

        # Stage cleared atomically after persistence succeeded.
        after_stage = staging.get_stage("clm_fb", head_id=head, db=store)
        assert after_stage.is_empty

        # Expected CLM break announced explicitly.
        assert clm_breaks == ["clm_fb"]
    finally:
        store.close()


def test_clm_epoch_fallback_inherits_memory_off_and_rejects_bloated_summary(
    tmp_path, monkeypatch,
):
    store, head = _seed_conversation(tmp_path, monkeypatch, sid="clm_mem_off")
    try:
        _set_compaction_mode(monkeypatch, "clm_epoch")
        store.merge_node_metadata(
            "clm_mem_off", head, {"memory_policy": {"mode": "off", "eligible": False}},
        )

        eng = DefaultContextEngine()

        async def _leaking_summary(**_kw):
            return _sectioned("Notes <memory-context>PRIVATE_MEM_SECRET</memory-context> kept.")

        monkeypatch.setattr(eng.summarizer, "_llm_summary", _leaking_summary)
        res = asyncio.run(eng.compact(
            agent=None, session_id="clm_mem_off", model=_model(),
            user_initiated=True, keep_recent_tokens=10, head_id=head,
        ))
        assert res.ok and not res.no_op and res.summary_id
        node = store.get_node("clm_mem_off", res.summary_id)
        md = node.metadata or {}
        assert md.get("memory_policy", {}).get("mode") == "off"
        rendered = epoch.render_epoch_v2(node)
        assert "PRIVATE_MEM_SECRET" not in rendered

        # Bloated working_state exceeding clm_max_working_state_tokens is rejected fail-closed.
        _set_compaction_mode(monkeypatch, "clm_epoch", clm_max_working_state_tokens=512)
        before_count = len(store.get_messages("clm_mem_off"))

        async def _bloated_summary(**_kw):
            return _sectioned("bloated token stream " * 1000)

        monkeypatch.setattr(eng.summarizer, "_llm_summary", _bloated_summary)
        bad = asyncio.run(eng.compact(
            agent=None, session_id="clm_mem_off", model=_model(),
            user_initiated=True, keep_recent_tokens=10, head_id=head,
        ))
        assert bad.no_op and bad.summary_id is None
        assert len(store.get_messages("clm_mem_off")) == before_count
    finally:
        store.close()


# ---------------------------------------------------------------------------
# (e) Soft budget cues (normal / 65% soft_warn / 85% soft_commit / urgent)
#     fire once per band and NEVER mutate earlier prefix bytes
# ---------------------------------------------------------------------------


def test_budget_cues_thresholds_one_shot_and_prefix_fingerprint_preservation(
    tmp_path, monkeypatch,
):
    _set_compaction_mode(
        monkeypatch,
        "clm_epoch",
        auto_compact_percent=80,
        auto_compact_token_limit=0,
        clm_soft_warn_ratio=0.65,
        clm_soft_commit_ratio=0.85,
    )
    model = _model(window=100_000)  # hard_compact = 80,000; warn = 52,000; commit = 68,000
    eng = DefaultContextEngine()
    req = SimpleNamespace(session_id="cue_s1", user_msg_id="u1", branch_id="main")
    tc = TurnCompaction(
        engine=eng,
        req=req,
        db=None,
        agent_profile={},
        model=model,
        tools=[],
        system_prompt="You are a careful coding assistant.",
        render_kwargs={},
        turn_tip="a1",
        prefix_len=0,
        on_event=lambda _e: None,
        cancel_event=None,
    )

    state = {"used": 48_000, "loaded": set()}

    def _fake_measure(_messages):
        budget = SimpleNamespace(
            context_window=100_000,
            input_used=state["used"] - 16_384,
            output_reserve=16_384,
            input_used_pct=state["used"] / 100_000,
        )
        return budget, set(state["loaded"])

    monkeypatch.setattr(tc, "_measure_budget", _fake_measure)

    # 1. Normal (< 65% of 80K = 52K): 0 extra tokens!
    assert tc.budget_cue([]) is None

    # 2. Steady growth crossing 65% (54K / 80K = 68%, delta=6K -> not urgent):
    #    fires soft_warn ONCE with tool_search hint.
    state["used"] = 54_000
    cue_warn = tc.budget_cue([])
    assert cue_warn is not None
    assert "68%" in cue_warn
    assert "context_manage" in cue_warn
    assert 'tool_search("select:context_manage")' in cue_warn
    # Second check in same band returns None (one-shot!).
    assert tc.budget_cue([]) is None

    # 3. Cross 85% (70K / 80K = 88%) with context_manage already loaded: fires soft_commit ONCE.
    state["used"] = 70_000
    state["loaded"] = {"context_manage"}
    cue_commit = tc.budget_cue([])
    assert cue_commit is not None
    assert 'action="commit_epoch"' in cue_commit
    assert 'tool_search("select:context_manage")' not in cue_commit
    # Second check in same band returns None (one-shot!).
    assert tc.budget_cue([]) is None

    # 4. Prefix-cache byte-stability proof via real wire serializer & prefix_fingerprint:
    base_messages = [
        UserMessage(content="Analyze the compaction pipeline.", timestamp=1),
        AssistantMessage(
            content=[ToolCall(id="call_1", name="bash", arguments={"cmd": "ls"})],
            api=model.api,
            provider=model.provider,
            model=model.id,
            stop_reason="toolUse",
            timestamp=2,
        ),
        ToolResultMessage(
            tool_call_id="call_1",
            tool_name="bash",
            content=[TextContent(text="engine.py\nturn_compaction.py")],
            timestamp=3,
        ),
    ]
    req_before = sent(model, Context(system_prompt="sys", messages=list(base_messages)))
    with_cue = [
        *base_messages,
        UserMessage(content=cue_warn, synthetic_note=True, timestamp=4),
    ]
    req_after = sent(model, Context(system_prompt="sys", messages=with_cue))

    fp_before = prefix_fingerprint.fingerprint(req_before)
    fp_after = prefix_fingerprint.fingerprint(req_after)
    assert prefix_fingerprint.first_break(fp_before, fp_after) == (None, None)
    assert fp_after["units"][: len(fp_before["units"])] == fp_before["units"]

    ledger = UsageLedger(db_path=tmp_path / "usage.db")
    lane = UsageContext(session_id="cue_s1", call_kind="chat", agent_id="main")
    c0 = prefix_fingerprint.settle_check(
        prefix_fingerprint.check_request(req_before, context=lane, ledger=ledger, now=1.0),
        None,
        ledger=ledger,
    )
    c1 = prefix_fingerprint.settle_check(
        prefix_fingerprint.check_request(req_after, context=lane, ledger=ledger, now=2.0),
        None,
        ledger=ledger,
    )
    assert c0.break_cause is None
    assert c1.break_cause is None


def test_budget_cues_disabled_in_classic_mode_and_cross_turn_one_shot(monkeypatch):
    _set_compaction_mode(monkeypatch, "classic")
    prep = SimpleNamespace(
        budget=SimpleNamespace(context_window=100_000, input_used=45_000, output_reserve=16_000),
        agent_messages=[],
    )
    assert cross_turn_budget_cue(prep) == (None, None)

    # In clm_epoch mode, fires once and respects turn_view clm_budget_bands.
    _set_compaction_mode(
        monkeypatch,
        "clm_epoch",
        auto_compact_percent=80,
        auto_compact_token_limit=0,
    )
    band, text = cross_turn_budget_cue(prep, turn_view={"clm_budget_bands": ()})
    assert band == "soft_warn" and text and "context_manage" in text
    assert cross_turn_budget_cue(prep, turn_view={"clm_budget_bands": ("soft_warn",)}) == (None, None)

    # Verify turn_context rank places clm_budget_cue before memory_prefetch so
    # turn_notes and block() render identical byte order across turns.
    items = turn_context.put([], turn_context.ATTACHMENT, "memory_prefetch", "<memory-context>x</memory-context>")
    items = turn_context.put(items, turn_context.ATTACHMENT, "clm_budget_cue", text, band="soft_warn")
    assert [e["id"] for e in items] == ["clm_budget_cue", "memory_prefetch"]


def test_format_budget_cue_urgent_promotes_to_soft_commit():
    snap = SimpleNamespace(
        tokens=48_000,
        window=100_000,
        soft_warn=52_000,
        soft_commit=68_000,
        hard_compact=80_000,
        band="normal",
        urgent=True,
    )
    band, text = format_budget_cue(snap, context_manage_loaded=False)
    assert band == "soft_commit"
    assert text and "headroom low" in text and 'action="commit_epoch"' in text


# ---------------------------------------------------------------------------
# (g) clm_immediate mode: immediate stage_prune swap with 0 LLM calls
# ---------------------------------------------------------------------------


def test_clm_immediate_mode_applies_stage_prune_with_zero_llm_calls(tmp_path, monkeypatch):
    store, head = _seed_conversation(tmp_path, monkeypatch, sid="imm_s1", turns=2, words_per_msg=40)
    try:
        _set_compaction_mode(monkeypatch, "clm_immediate")
        store.append_message("imm_s1", {
            "id": "u_cur", "role": "user", "content": "Investigate logs", "predecessor": head,
        })
        store.append_message("imm_s1", {
            "id": "a_cur", "role": "assistant", "content": "", "predecessor": "u_cur", "status": "running",
        })
        store.set_head("imm_s1", "a_cur")
        big_output = "NOISY_DUMP_LINE " * 1200
        SessionNodeWriter(store, "imm_s1", advance_head=False).append(Call(
            id="a_cur_t_tc_big",
            role=ROLE_CODE,
            name="bash",
            caller="a_cur",
            input={"cmd": "cat huge.log"},
            output=big_output,
            metadata={"tool_call_id": "tc_big"},
        ))

        staging.stage_prune(
            "imm_s1", "a_cur_t_tc_big", reason="superseded log dump",
            head_id="a_cur", db=store,
        )

        clm_breaks: list[object] = []
        monkeypatch.setattr(
            "openprogram.models.usage.prefix_fingerprint.expect_clm_epoch_commit",
            lambda sid=None, **_k: clm_breaks.append(sid),
        )

        eng = DefaultContextEngine()

        async def _no_llm(**_k):
            raise AssertionError("clm_immediate stage_prune swap must make 0 LLM calls")

        monkeypatch.setattr(eng.summarizer, "_llm_summary", _no_llm)
        req = SimpleNamespace(session_id="imm_s1", user_msg_id="u_cur", branch_id=None)
        tc = TurnCompaction(
            engine=eng, req=req, db=store, agent_profile={}, model=_model(),
            tools=[], system_prompt="sys", render_kwargs={}, turn_tip="a_cur",
            prefix_len=0, on_event=lambda _e: None, cancel_event=None,
        )

        live_msgs = [
            UserMessage(content="Investigate logs", timestamp=1),
            AssistantMessage(
                content=[ToolCall(id="tc_big", name="bash", arguments={"cmd": "cat huge.log"})],
                api="openai-responses", provider="openai", model="gpt-5-fixture",
                stop_reason="toolUse", timestamp=2,
            ),
            ToolResultMessage(
                tool_call_id="tc_big",
                tool_name="bash",
                content=[TextContent(text=big_output)],
                timestamp=3,
            ),
        ]

        swapped = tc.consume_pending_swap(live_msgs)
        assert swapped is not None
        assert len(swapped) == 3
        # ToolCall / ToolResult pairing preserved cleanly, content replaced by lossless pointer.
        pruned_text = swapped[2].content[0].text
        assert "Pruned in clm_immediate mode: node=a_cur_t_tc_big" in pruned_text
        assert len(pruned_text) < 300
        assert clm_breaks == ["imm_s1"]

        # Original immutable output still lossless via expand_archive!
        expanded = staging.expand_archive("imm_s1", node_id="a_cur_t_tc_big", head_id="a_cur", db=store)
        assert expanded.items and "NOISY_DUMP_LINE" in expanded.items[0].content

        # Second call does not re-prune the same node.
        assert tc.consume_pending_swap(swapped) is None

        # Verify clm_immediate bypasses cooldown at soft_commit / urgent.
        monkeypatch.setattr(
            tc,
            "_measure_budget",
            lambda _m: (
                SimpleNamespace(
                    context_window=100_000,
                    input_used=55_000,
                    output_reserve=16_000,
                    input_used_pct=0.71,
                ),
                set(),
            ),
        )
        assert tc.should_bypass_cooldown(swapped) is True
    finally:
        store.close()


def test_clm_epoch_mode_does_not_mutate_live_messages_on_stage_prune(tmp_path, monkeypatch):
    store, head = _seed_conversation(tmp_path, monkeypatch, sid="epoch_no_imm", turns=2, words_per_msg=40)
    try:
        _set_compaction_mode(monkeypatch, "clm_epoch")
        store.append_message("epoch_no_imm", {
            "id": "u_cur", "role": "user", "content": "Investigate", "predecessor": head,
        })
        store.append_message("epoch_no_imm", {
            "id": "a_cur", "role": "assistant", "content": "", "predecessor": "u_cur", "status": "running",
        })
        store.set_head("epoch_no_imm", "a_cur")
        SessionNodeWriter(store, "epoch_no_imm", advance_head=False).append(Call(
            id="a_cur_t_tc1",
            role=ROLE_CODE,
            name="bash",
            caller="a_cur",
            output="NOISY " * 800,
            metadata={"tool_call_id": "tc1"},
        ))
        staging.stage_prune("epoch_no_imm", "a_cur_t_tc1", reason="noisy", head_id="a_cur", db=store)

        req = SimpleNamespace(session_id="epoch_no_imm", user_msg_id="u_cur", branch_id="main")
        tc = TurnCompaction(
            engine=DefaultContextEngine(), req=req, db=store, agent_profile={}, model=_model(),
            tools=[], system_prompt="sys", render_kwargs={}, turn_tip="a_cur",
            prefix_len=0, on_event=lambda _e: None, cancel_event=None,
        )
        msgs = [
            UserMessage(content="Investigate", timestamp=1),
            AssistantMessage(
                content=[ToolCall(id="tc1", name="bash", arguments={})],
                api="openai-responses", provider="openai", model="gpt-5-fixture",
                stop_reason="toolUse", timestamp=2,
            ),
            ToolResultMessage(
                tool_call_id="tc1", tool_name="bash",
                content=[TextContent(text="NOISY " * 800)], timestamp=3,
            ),
        ]
        # Commercial API clm_epoch mode must NOT break prefix cache mid-epoch on stage_prune!
        assert tc.consume_pending_swap(msgs) is None
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Regression tests for review #117 fixes
# ---------------------------------------------------------------------------


def test_consume_pending_swap_else_branch_preserves_uncovered_prefix_and_rounds(
    tmp_path, monkeypatch,
):
    store, head = _seed_conversation(tmp_path, monkeypatch, sid="swap_else", turns=3, words_per_msg=30)
    try:
        _set_compaction_mode(monkeypatch, "clm_epoch")
        owner = local_owner_authority()
        store.append_message("swap_else", {
            "id": "u_cur", "role": "user", "content": "Current turn prompt.",
            "predecessor": head, "source": "web", **owner,
        })
        store.append_message("swap_else", {
            "id": "a_cur", "role": "assistant", "content": "",
            "predecessor": "u_cur", "status": "running",
        })
        store.set_head("swap_else", "a_cur")
        for idx in (1, 2, 3):
            SessionNodeWriter(store, "swap_else", advance_head=False).append(Call(
                id=f"a_cur_t_r{idx}",
                role=ROLE_CODE,
                name="context_manage" if idx == 3 else "bash",
                caller="a_cur",
                output=f"ROUND_OUT_{idx}",
                metadata={"tool_call_id": f"r{idx}"},
            ))

        eng = DefaultContextEngine()
        model = _model(window=100_000)
        prep = eng.prepare(
            agent={}, session=store.get_session("swap_else") or {}, history=[],
            model=model, head_id="a_cur",
        )
        prefix_msgs = list(prep.agent_messages)

        def _rnd(k: int, name: str = "bash") -> list:
            return [
                AssistantMessage(
                    content=[ToolCall(id=f"r{k}", name=name, arguments={"k": k})],
                    api="openai-responses", provider="openai", model="gpt-5-fixture",
                    stop_reason="toolUse", timestamp=k,
                ),
                ToolResultMessage(
                    tool_call_id=f"r{k}", tool_name=name,
                    content=[TextContent(text=f"ROUND_OUT_{k} " + ("detail " * 250))], timestamp=k,
                ),
            ]

        # Persist an Epoch v2 node covering u0, a0 (partial pre-turn) AND a_cur_t_r1
        # (intra-turn) — hits the `else:` branch because a_cur_t_r1 is not in pre_ids!
        from openprogram.runtime.context.compaction.persistence import Persister

        payload = epoch.assemble_epoch_payload(
            graph=store.graph("swap_else"),
            head_id="a_cur",
            working_state="## Active Goal\nCommitted turn 0 + round 1.",
            compaction_mode="model_commit",
            covers_ids=("u0", "a0", "a_cur_t_r1"),
        )
        epoch_id = Persister().insert_epoch_node(
            "swap_else",
            payload=payload,
            covers_ids=["u0", "a0", "a_cur_t_r1"],
            predecessor="u_cur",
            db=store,
        )
        active_branch = (store.get_session("swap_else") or {}).get("active_branch_id") or staging.DEFAULT_BRANCH_ID
        staging.record_pending_epoch_commit(staging.PendingEpochCommit(
            session_id="swap_else",
            epoch_id=epoch_id,
            branch_id=active_branch,
            head_id="a_cur",
            covers_ids=("u0", "a0", "a_cur_t_r1"),
            epoch_seq=1,
        ))

        req = SimpleNamespace(session_id="swap_else", user_msg_id="u_cur", branch_id=None)
        tc = TurnCompaction(
            engine=eng, req=req, db=store, agent_profile={}, model=model,
            tools=[], system_prompt="sys", render_kwargs={}, turn_tip="a_cur",
            prefix_len=len(prefix_msgs), on_event=lambda _e: None, cancel_event=threading.Event(),
        )

        live_msgs = [
            *prefix_msgs,
            UserMessage(content="Current turn prompt.", timestamp=10),
            *_rnd(1),
            *_rnd(2),
            *_rnd(3, name="context_manage"),
        ]
        swapped = tc.consume_pending_swap(live_msgs)
        assert swapped is not None

        rendered_text = "\n".join(
            (m.content if isinstance(m.content, str) else "\n".join(getattr(b, "text", "") for b in (m.content or ())))
            for m in swapped
        )
        # Uncovered pre-turn messages (u1/u2) and u_cur stayed intact!
        assert "Never deploy to production; requirement 1." in rendered_text
        assert "User turn 2." in rendered_text
        assert "Current turn prompt." in rendered_text
        # Covered pre-turn u0 and covered round 1 dropped, uncovered round 2 + round 3 kept!
        assert "User turn 0." not in rendered_text
        assert "ROUND_OUT_1" not in rendered_text
        assert "ROUND_OUT_2" in rendered_text
        assert "ROUND_OUT_3" in rendered_text
        assert "<epoch-header " in rendered_text
        assert tc.prefix_len > 0

        # A follow-up intra-turn compaction must fold epoch_msg via _split_intra_turn_own
        # instead of stacking a second <epoch-header> message!
        async def _intra_sum(**_kw):
            return "## Active Goal\nMerged epoch 2."

        monkeypatch.setattr(eng.summarizer, "summarise_intra_turn", _intra_sum)
        with_more = [*swapped, *_rnd(4), *_rnd(5)]
        compacted = asyncio.run(tc._compact_intra_turn_rounds(with_more, "mid_turn"))
        assert compacted is not None
        epoch_headers = [
            m for m in compacted
            if m.role == "user"
            and "<epoch-header " in (m.content if isinstance(m.content, str) else getattr(m.content[0], "text", ""))
        ]
        assert len(epoch_headers) == 1, "Follow-up intra-turn compaction must NOT stack duplicate epochs"

        # Case B: keep_recent_turns=0 covering all pre-turn nodes + u_cur leaves
        # uncovered intra-turn rounds intact and sets prefix_len=0 cleanly.
        full_covers = ("u0", "a0", "u1", "a1", "u2", "a2", "u_cur")
        payload_b = epoch.assemble_epoch_payload(
            graph=store.graph("swap_else"),
            head_id="a_cur",
            working_state="## Active Goal\nFull-chain epoch through u_cur.",
            compaction_mode="model_commit",
            covers_ids=full_covers,
        )
        epoch_b_id = Persister().insert_epoch_node(
            "swap_else", payload=payload_b, covers_ids=list(full_covers),
            predecessor="u_cur", db=store,
        )
        staging.record_pending_epoch_commit(staging.PendingEpochCommit(
            session_id="swap_else",
            epoch_id=epoch_b_id,
            branch_id=active_branch,
            head_id="a_cur",
            covers_ids=full_covers,
            epoch_seq=2,
        ))
        tc_b = TurnCompaction(
            engine=eng, req=req, db=store, agent_profile={}, model=model,
            tools=[], system_prompt="sys", render_kwargs={}, turn_tip="a_cur",
            prefix_len=len(prefix_msgs), on_event=lambda _e: None, cancel_event=threading.Event(),
        )
        swapped_b = tc_b.consume_pending_swap(live_msgs)
        assert swapped_b is not None
        assert tc_b.prefix_len == 0
        rendered_b = "\n".join(
            (m.content if isinstance(m.content, str) else "\n".join(getattr(b, "text", "") for b in (m.content or ())))
            for m in swapped_b
        )
        assert "<epoch-header " in rendered_b
        assert "Current turn prompt." not in rendered_b
        assert "ROUND_OUT_1" in rendered_b
        assert "ROUND_OUT_2" in rendered_b
        assert "ROUND_OUT_3" in rendered_b
    finally:
        store.close()


def test_mid_turn_steer_order_preserved_across_intra_turn_compaction(
    tmp_path, monkeypatch,
):
    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.runtime.context.session_database.turn_store", lambda _sid: store)
    _set_compaction_mode(monkeypatch, "clm_epoch")
    owner = local_owner_authority()

    try:
        sid = "steer_order_s1"
        store.create_session(sid, "main")
        store.append_message(sid, {
            "id": "u_cur", "role": "user", "content": "Initial task.",
            "predecessor": None, "source": "web", **owner,
        })
        store.append_message(sid, {
            "id": "a_cur", "role": "assistant", "content": "",
            "predecessor": "u_cur", "status": "running",
        })
        store.set_head(sid, "a_cur")

        model = _model(window=40_000)
        eng = DefaultContextEngine()
        cut_seen: list[list] = []

        async def _capture_intra(*, messages, **_kw):
            cut_seen.append(list(messages))
            return "## Active Goal\nSummarized rounds 1-2 with early steer."

        monkeypatch.setattr(eng.summarizer, "summarise_intra_turn", _capture_intra)

        req = SimpleNamespace(session_id=sid, user_msg_id="u_cur", branch_id=None)
        tc = TurnCompaction(
            engine=eng, req=req, db=store, agent_profile={}, model=model,
            tools=[], system_prompt="sys", render_kwargs={}, turn_tip="a_cur",
            prefix_len=0, on_event=lambda _e: None, cancel_event=threading.Event(),
        )

        def _rnd(k: int) -> list:
            return [
                AssistantMessage(
                    content=[ToolCall(id=f"sc_{k}", name="bash", arguments={"k": k})],
                    api="openai-responses", provider="openai", model="gpt-5-fixture",
                    stop_reason="toolUse", timestamp=k,
                ),
                ToolResultMessage(
                    tool_call_id=f"sc_{k}", tool_name="bash",
                    content=[TextContent(text=f"STEP_{k}_OK " + ("evidence " * 250))], timestamp=k,
                ),
            ]

        live_msgs = [
            UserMessage(content="Initial task.", timestamp=0),
            *_rnd(1),
            UserMessage(content="STEER_EARLY_BEFORE_R2", timestamp=2),
            *_rnd(2),
            *_rnd(3),
            UserMessage(content="STEER_LATE_BEFORE_R4", timestamp=4),
            *_rnd(4),
        ]
        rebuilt = asyncio.run(tc._compact_intra_turn_rounds(live_msgs, "mid_turn"))
        assert rebuilt is not None

        # Cut messages included the early steer with round 2!
        assert cut_seen
        cut_texts = [
            m.content if isinstance(m.content, str) else getattr(m.content[0], "text", "")
            for m in cut_seen[0]
            if getattr(m, "role", None) == "user"
        ]
        assert "STEER_EARLY_BEFORE_R2" in cut_texts

        # In rebuilt context, order MUST be:
        # [Initial task] -> [<epoch-header>] -> [Round 3] -> [STEER_LATE_BEFORE_R4] -> [Round 4]
        def _tag(m) -> str:
            if m.role == "user":
                txt = m.content if isinstance(m.content, str) else getattr(m.content[0], "text", "")
                if txt.startswith("Initial task"):
                    return "opening"
                if "<epoch-header " in txt:
                    return "epoch"
                if "STEER_LATE_BEFORE_R4" in txt:
                    return "steer_late"
                return f"user:{txt[:20]}"
            if m.role == "toolResult":
                return f"res:{m.tool_call_id}"
            if m.role == "assistant":
                tcs = [b.id for b in (m.content or ()) if isinstance(b, ToolCall)]
                return f"call:{','.join(tcs)}"
            return m.role

        tags = [_tag(m) for m in rebuilt]
        assert tags == [
            "opening",
            "epoch",
            "call:sc_3",
            "res:sc_3",
            "steer_late",
            "call:sc_4",
            "res:sc_4",
        ]
    finally:
        store.close()


def test_clm_fallback_caps_summarizer_max_tokens_to_working_state_limit(
    tmp_path, monkeypatch,
):
    store, head = _seed_conversation(tmp_path, monkeypatch, sid="cap_tok", turns=4, words_per_msg=120)
    try:
        _set_compaction_mode(monkeypatch, "clm_epoch", clm_max_working_state_tokens=3072)
        seen_max_tokens: list[int | None] = []

        async def _capture_summary(_model, _context, options):
            seen_max_tokens.append(getattr(options, "max_tokens", None))
            return AssistantMessage(
                content=[TextContent(text=_sectioned("bounded working state"))],
                api="openai-responses", provider="openai", model="gpt-5-fixture",
                stop_reason="stop", timestamp=0,
            )

        install_summary_reply(monkeypatch, _capture_summary)
        eng = DefaultContextEngine()

        # 1. Cross-turn CLM fallback compaction caps options.max_tokens <= 3072.
        res = asyncio.run(eng.compact(
            agent=None, session_id="cap_tok", model=_model(window=100_000),
            user_initiated=True, keep_recent_tokens=10, head_id=head,
        ))
        assert res.ok and not res.no_op and seen_max_tokens
        assert seen_max_tokens[0] is not None and seen_max_tokens[0] <= 3072

        # 2. Intra-turn CLM fallback compaction also caps options.max_tokens <= 3072.
        SessionNodeWriter(store, "cap_tok", advance_head=False).append(Call(
            id="a3_t_c1", role=ROLE_CODE, name="bash", caller="a3",
            output="output body " * 200, metadata={"tool_call_id": "c1"},
        ))
        res_intra = asyncio.run(eng.compact_intra_turn(
            session_id="cap_tok",
            model=_model(window=100_000),
            cut_messages=[
                ToolResultMessage(
                    tool_call_id="c1", tool_name="bash",
                    content=[TextContent(text="output body " * 200)], timestamp=1,
                )
            ],
            covers_ids=["a3_t_c1"],
            head_id="a3",
            predecessor="u3",
            tokens_before=40_000,
            db=store,
        ))
        assert res_intra.ok and len(seen_max_tokens) >= 2
        assert seen_max_tokens[-1] is not None and seen_max_tokens[-1] <= 3072
    finally:
        store.close()


def test_a_summary_over_the_working_state_limit_is_shortened_not_refused(tmp_path, monkeypatch):
    """The rewrite reads the long summary, not the conversation again, and the
    staged notes added to the result stay within the limit."""
    store, head = _seed_conversation(tmp_path, monkeypatch, sid="shorten")
    try:
        _set_compaction_mode(monkeypatch, "clm_epoch", clm_max_working_state_tokens=2_000)
        staging.stage_note("shorten", "staged finding " * 200, db=store)
        sources: list[str] = []

        async def _reply(_model_, context, _options):
            sources.append(context.messages[-1].content[0].text)
            body = "long finding " * 500 if len(sources) == 1 else "short finding " * 60
            return AssistantMessage(
                content=[TextContent(text=_sectioned(body))], api="openai-responses", provider="openai",
                model="gpt-5-fixture", stop_reason="stop", timestamp=0,
            )

        install_summary_reply(monkeypatch, _reply)
        res = asyncio.run(DefaultContextEngine().compact(
            agent=None, session_id="shorten", model=_model(), user_initiated=True,
            keep_recent_tokens=10, head_id=head,
        ))
        assert res.summary_id, res.error
        assert len(sources) == 2 and "User turn" in sources[0] and "User turn" not in sources[1]
        state = epoch.render_epoch_v2(store.get_node("shorten", res.summary_id))
        assert "short finding" in state and "staged finding" in state and "long finding" not in state
    finally:
        store.close()


def test_a_failed_compaction_inside_a_turn_ends_the_compacting_state(tmp_path, monkeypatch):
    store, head = _seed_conversation(tmp_path, monkeypatch, sid="mid_fail", turns=2, words_per_msg=20)
    try:
        _set_compaction_mode(monkeypatch, "clm_epoch")
        eng, events = DefaultContextEngine(), []

        async def _fails(**_kw):
            raise RuntimeError("provider down")

        monkeypatch.setattr(eng.summarizer, "summarise_intra_turn", _fails)
        writer = SessionNodeWriter(store, "mid_fail", advance_head=False)
        messages: list = [UserMessage(content="go", timestamp=1)]
        for k in range(4):
            writer.append(Call(id=f"{head}_t_r{k}", role=ROLE_CODE, name="bash", caller=head,
                               output=f"out {k}", metadata={"tool_call_id": f"r{k}"}))
            messages += [
                AssistantMessage(content=[ToolCall(id=f"r{k}", name="bash", arguments={})],
                                 api="openai-responses", provider="openai", model="gpt-5-fixture",
                                 stop_reason="toolUse", timestamp=k),
                ToolResultMessage(tool_call_id=f"r{k}", tool_name="bash",
                                  content=[TextContent(text="detail " * 250)], timestamp=k),
            ]
        tc = TurnCompaction(
            engine=eng, req=SimpleNamespace(session_id="mid_fail", user_msg_id="u1", branch_id=None),
            db=store, agent_profile={}, model=_model(), tools=[], system_prompt="sys", render_kwargs={},
            turn_tip=head, prefix_len=0, on_event=lambda e: events.append(e["data"]["type"]),
            cancel_event=threading.Event(),
        )
        assert asyncio.run(tc._compact_intra_turn_rounds(messages, "mid_turn")) is None
        assert events == ["compaction_started", "compaction_failed"]
    finally:
        store.close()
