"""End-to-end component tests for CLM Slice D inside ``agent_loop``:

1. Proactive 0-extra-LLM-call hot-swap when the model calls
   ``context_manage(action="commit_epoch")`` mid-turn.
2. 825K-style long multi-round single turn with uncuttable pre-turn history
   compacting older completed intra-turn rounds cleanly instead of overflowing,
   while keeping opening prompt, latest active rounds, deferred carried tools,
   and lossless ``record.sqlite`` archive intact.
3. Cache-safe 65% soft_warn and 85% soft_commit cues firing once per band
   during a live tool loop with 0 prefix breaks on earlier units.
4. Multi-branch isolation and rewind safety after intra-turn and proactive
   epoch commits.
"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    Context,
    EventDone,
    EventStart,
    Model,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from openprogram.models.usage import prefix_fingerprint
from openprogram.programs.tools.knowledge.context_manage import _context_manage_impl
from openprogram.runtime.agent.loop import agent_loop
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
from openprogram.runtime.context.compaction import epoch, staging
from openprogram.runtime.context.engine import DefaultContextEngine
from openprogram.runtime.context.token_accounting.tokens import estimate_history_tokens
from openprogram.runtime.conversation.turn_runtime.turn_compaction import TurnCompaction
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.state.store.session.nodes import Call, ROLE_CODE
from openprogram.state.store.session.reading.summaries import active_summary_for_chain
from openprogram.state.store.session.reading.visibility import render_context, render_spine
from openprogram.state.store.session.session_node_writer import SessionNodeWriter
from openprogram.state.store.session.session_store import SessionStore
from tests.support.request_bytes import sent
from tests.support.summary_stream import install_summary_reply


def _model(window: int = 40_000) -> Model:
    return Model(
        id="gpt-5-e2e",
        name="gpt-5-e2e",
        api="openai-responses",
        provider="openai",
        base_url="https://example.invalid",
        context_window=window,
        max_tokens=4_000,
    )


def _reply(model: Model, *blocks, stop: str = "stop") -> AssistantMessage:
    return AssistantMessage(
        content=list(blocks),
        api=model.api,
        provider=model.provider,
        model=model.id,
        stop_reason=stop,
        timestamp=1,
    )


def _set_mode(monkeypatch, mode: str = "clm_epoch", **extra: object) -> None:
    cfg = {"context": {"compaction_mode": mode, **extra}}
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: cfg)


# ---------------------------------------------------------------------------
# (c) Proactive context_manage(action="commit_epoch") -> 0-extra-LLM-call swap
# ---------------------------------------------------------------------------


def test_proactive_commit_epoch_triggers_zero_llm_call_hot_swap(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.runtime.context.session_database.turn_store", lambda _sid: store)
    _set_mode(monkeypatch, "clm_epoch")
    owner = local_owner_authority()

    try:
        sid = "proactive_s1"
        store.create_session(sid, "main")
        prev = None
        for i in range(6):
            store.append_message(sid, {
                "id": f"u{i}",
                "role": "user",
                "content": f"Never alter schema; task part {i}. " + "history " * 900,
                "predecessor": prev,
                "source": "web",
                **owner,
            })
            store.append_message(sid, {
                "id": f"a{i}",
                "role": "assistant",
                "content": f"Completed part {i}. " + "output " * 900,
                "predecessor": f"u{i}",
                "status": "done",
            })
            prev = f"a{i}"
        store.append_message(sid, {
            "id": "u_cur",
            "role": "user",
            "content": "Commit epoch and continue cleanly.",
            "predecessor": prev,
            "source": "web",
            **owner,
        })
        store.append_message(sid, {
            "id": "a_cur",
            "role": "assistant",
            "content": "",
            "predecessor": "u_cur",
            "status": "running",
        })
        store.set_head(sid, "a_cur")

        model = _model(window=200_000)
        engine = DefaultContextEngine()

        # Prove 0 extra LLM calls are made: fail immediately if summarizer runs!
        async def _forbid_summarizer(**_kw):
            raise AssertionError("Proactive commit_epoch hot-swap must make 0 extra LLM calls")

        monkeypatch.setattr(engine.summarizer, "_llm_summary", _forbid_summarizer)
        monkeypatch.setattr(engine.summarizer, "summarise", _forbid_summarizer)

        prep = engine.prepare(
            agent={}, session=store.get_session(sid) or {}, history=[],
            model=model, head_id="a_cur",
        )
        prefix_msgs = list(prep.agent_messages)

        async def _exec_context_manage(_call_id, args, _cancel, _on_update):
            out = _context_manage_impl(
                action=args["action"],
                working_state=args.get("working_state", ""),
                keep_recent_turns=int(args.get("keep_recent_turns", 2)),
                session_id=sid,
                head_id="a_cur",
                caller_authority=owner,
                db=store,
            )
            return AgentToolResult(content=[TextContent(text=out)])

        cm_tool = AgentTool(
            name="context_manage",
            label="context_manage",
            description="manage context",
            parameters={"type": "object"},
            execute=_exec_context_manage,
        )

        req = SimpleNamespace(
            session_id=sid, user_msg_id="u_cur", branch_id=None,
            background=False, history_override=None,
        )
        events_seen: list[dict] = []
        tc = TurnCompaction(
            engine=engine, req=req, db=store, agent_profile={}, model=model,
            tools=[cm_tool], system_prompt="sys", render_kwargs={},
            turn_tip="a_cur", prefix_len=len(prefix_msgs),
            on_event=events_seen.append, cancel_event=threading.Event(),
        )

        script = [
            _reply(
                model,
                ToolCall(
                    id="tc_commit",
                    name="context_manage",
                    arguments={
                        "action": "commit_epoch",
                        "working_state": (
                            "## Active Goal\nKeep schema intact.\n"
                            "## Verified Facts\nParts 0-4 complete.\n"
                            "## Ruled Out (Do Not Retry)\nDirect table ALTER."
                        ),
                        "keep_recent_turns": 2,
                    },
                ),
                stop="toolUse",
            ),
            _reply(model, TextContent(text="Continuing on compact Epoch 1!"), stop="stop"),
        ]
        requests: list[list] = []

        def _stream(_model, context, _options):
            requests.append(list(context.messages))
            step = script[len(requests) - 1]

            async def _gen():
                yield EventStart(partial=step)
                yield EventDone(
                    reason="toolUse" if step.stop_reason == "toolUse" else "stop",
                    message=step,
                )
            return _gen()

        async def _run():
            stream = agent_loop(
                [UserMessage(content="Commit epoch and continue cleanly.", timestamp=10)],
                AgentContext(tools=[cm_tool], memory_prefetch="", messages=prefix_msgs),
                AgentLoopConfig(
                    model=model,
                    convert_to_llm=lambda msgs: msgs,
                    compact_turn=tc,
                ),
                stream_fn=_stream,
            )
            async for _ in stream:
                pass
            return await stream.result()

        final_msgs = asyncio.run(asyncio.wait_for(_run(), 15))
        assert len(requests) == 2
        tokens_req0 = estimate_history_tokens(requests[0])
        tokens_req1 = estimate_history_tokens(requests[1])
        assert tokens_req1 < tokens_req0 * 0.65, (
            f"Expected immediate hot-swap drop: req0={tokens_req0}, req1={tokens_req1}"
        )

        # First message of Request 2 is the freshly rendered Epoch v2 node!
        first_text = requests[1][0].content[0].text
        assert "<epoch-header " in first_text
        assert "Never alter schema" in first_text
        assert "Parts 0-4 complete." in first_text

        # ToolCall / ToolResult pairing is 100% preserved on Request 2.
        calls = {
            b.id
            for m in requests[1]
            if m.role == "assistant"
            for b in m.content
            if isinstance(b, ToolCall)
        }
        results = {m.tool_call_id for m in requests[1] if m.role == "toolResult"}
        assert calls == results == {"tc_commit"}
        assert final_msgs[-1].content[0].text == "Continuing on compact Epoch 1!"
        assert any(
            e.get("data", {}).get("trigger") == "clm_self"
            for e in events_seen
        )
    finally:
        store.close()


# ---------------------------------------------------------------------------
# (d) 825K-style long multi-round single turn with uncuttable pre-turn history
#     compacts completed intra-turn rounds cleanly instead of overflowing!
# ---------------------------------------------------------------------------


def test_long_single_turn_with_uncuttable_pre_turn_compacts_intra_turn_rounds(
    tmp_path, monkeypatch,
):
    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.runtime.context.session_database.turn_store", lambda _sid: store)
    _set_mode(
        monkeypatch,
        "clm_epoch",
        auto_compact_percent=65,
        auto_compact_token_limit=0,
    )
    owner = local_owner_authority()

    try:
        sid = "intra_turn_825k"
        store.create_session(sid, "main")
        # Tiny uncuttable pre-turn history (1 short turn — find_cut_index == 0!).
        store.append_message(sid, {
            "id": "u0", "role": "user", "content": "Hello", "predecessor": None,
            "source": "web", **owner,
        })
        store.append_message(sid, {
            "id": "a0", "role": "assistant", "content": "Hi, ready.", "predecessor": "u0",
            "status": "done",
        })
        store.append_message(sid, {
            "id": "u_cur", "role": "user",
            "content": "Inspect all 8 modules thoroughly and report findings.",
            "predecessor": "a0", "source": "web", **owner,
        })
        store.append_message(sid, {
            "id": "a_cur", "role": "assistant", "content": "", "predecessor": "u_cur",
            "status": "running",
        })
        store.set_head(sid, "a_cur")

        model = _model(window=32_000)  # hard_compact = 20,800 tokens (incl. 8K reserve)
        engine = DefaultContextEngine()

        summary_calls: list[str] = []

        async def _fake_intra_summary(_model, context, _options):
            summary_calls.append(context.messages[0].content[0].text)
            return AssistantMessage(
                content=[TextContent(
                    text=(
                        "## Active Goal\nInspect all modules.\n"
                        "## Verified Facts\nEarlier modules verified clean; marker ROUND_1_NEEDLE logged.\n"
                        "## Ruled Out (Do Not Retry)\nRe-reading modules 1-3."
                    )
                )],
                api=model.api, provider=model.provider, model=model.id,
                stop_reason="stop", timestamp=0,
            )

        install_summary_reply(monkeypatch, _fake_intra_summary)

        # Tool returning ~2,200 tokens per round, plus a deferred tool load record on round 1.
        async def _exec_inspect(call_id, args, _cancel, _on_update):
            idx = int(args["part"])
            body = f"ROUND_{idx}_NEEDLE: module_{idx} verified.\n" + (f"metric_{idx}=ok " * 1100)
            details = None
            if idx == 1:
                details = {
                    "loads": [
                        {
                            "name": "web_fetch",
                            "definition": {
                                "name": "web_fetch",
                                "description": "Fetch URL",
                                "parameters": {"type": "object"},
                            },
                        }
                    ]
                }
            return AgentToolResult(content=[TextContent(text=body)], details=details)

        inspect_tool = AgentTool(
            name="inspect_mod",
            label="inspect_mod",
            description="inspect a module",
            parameters={"type": "object"},
            execute=_exec_inspect,
        )

        prep = engine.prepare(
            agent={}, session=store.get_session(sid) or {}, history=[],
            model=model, head_id="a_cur",
        )
        prefix_msgs = list(prep.agent_messages)
        req = SimpleNamespace(
            session_id=sid, user_msg_id="u_cur", branch_id=None,
            background=False, history_override=None,
        )
        tc = TurnCompaction(
            engine=engine, req=req, db=store, agent_profile={}, model=model,
            tools=[inspect_tool], system_prompt="sys", render_kwargs={},
            turn_tip="a_cur", prefix_len=len(prefix_msgs),
            on_event=lambda _e: None, cancel_event=threading.Event(),
        )

        total_rounds = 9
        requests: list[list] = []

        def _stream(_model, context, _options):
            requests.append(list(context.messages))
            step_num = len(requests)
            if step_num <= total_rounds:
                msg = _reply(
                    model,
                    ToolCall(id=f"c_{step_num}", name="inspect_mod", arguments={"part": step_num}),
                    stop="toolUse",
                )
            else:
                msg = _reply(model, TextContent(text="All 9 modules inspected!"), stop="stop")

            async def _gen():
                yield EventStart(partial=msg)
                yield EventDone(
                    reason="toolUse" if msg.stop_reason == "toolUse" else "stop",
                    message=msg,
                )
            return _gen()

        async def _run():
            stream = agent_loop(
                [UserMessage(content="Inspect all 8 modules thoroughly and report findings.", timestamp=10)],
                AgentContext(tools=[inspect_tool], memory_prefetch="", messages=prefix_msgs),
                AgentLoopConfig(
                    model=model,
                    convert_to_llm=lambda msgs: msgs,
                    compact_turn=tc,
                ),
                stream_fn=_stream,
            )
            async for _ in stream:
                pass
            return await stream.result()

        final_msgs = asyncio.run(asyncio.wait_for(_run(), 20))
        assert final_msgs[-1].content[0].text == "All 9 modules inspected!"
        assert len(requests) == total_rounds + 1
        assert summary_calls, "Intra-turn completed-round compaction must fire instead of getting stuck"
        assert tc._uncuttable is not None, "Pre-turn history was uncuttable and cached"

        # Verify intra-turn Epoch v2 node was durably persisted with explicit covers_ids!
        graph = SessionNodeWriter(store, sid).load()
        epoch_nodes = [n for n in graph.summaries() if epoch.is_epoch_v2(n)]
        assert epoch_nodes, "Expected persisted schema_version=2 intra-turn Epoch node"
        intra_epoch = epoch_nodes[-1]
        assert (intra_epoch.metadata or {}).get("scope") == "intra_turn"
        covers = (intra_epoch.metadata or {}).get("covers_ids") or []
        assert any(cid.startswith("a_cur_t_c_") for cid in covers)
        # HEAD never moved!
        assert store.get_session(sid)["head_id"] == "a_cur"

        # Request after intra-turn compaction stayed bounded, kept opening user
        # prompt, kept carried_tools from round 1, and kept exact ToolCall/ToolResult parity!
        compacted_reqs = [
            req_msgs for req_msgs in requests
            if any(
                m.role == "user"
                and "<epoch-header " in (m.content if isinstance(m.content, str) else getattr(m.content[0], "text", ""))
                for m in req_msgs
            )
        ]
        assert compacted_reqs, "Live context.messages must include the intra-turn Epoch v2 message"
        last_req = requests[-1]
        assert estimate_history_tokens(last_req) < model.context_window
        assert any(
            m.role == "user" and "Inspect all 8 modules" in str(m.content)
            for m in last_req
        )
        # Deferred tool loaded in compacted round 1 stays carried!
        epoch_msgs = [
            m for m in last_req
            if m.role == "user"
            and "<epoch-header " in (m.content if isinstance(m.content, str) else getattr(m.content[0], "text", ""))
        ]
        assert epoch_msgs and any(
            t.get("name") == "web_fetch" for t in (epoch_msgs[0].carried_tools or [])
        )
        for req_msgs in requests:
            calls = {
                b.id
                for m in req_msgs
                if m.role == "assistant"
                for b in m.content
                if isinstance(b, ToolCall)
            }
            results = {m.tool_call_id for m in req_msgs if m.role == "toolResult"}
            assert calls == results

        # Compacted round 1 output remains losslessly searchable & expandable in record.sqlite!
        search_res = staging.search_archive(sid, "ROUND_1_NEEDLE", head_id="a_cur", db=store)
        assert search_res.hits
        expand_res = staging.expand_archive(sid, node_id="a_cur_t_c_1", head_id="a_cur", db=store)
        assert expand_res.items and "ROUND_1_NEEDLE" in expand_res.items[0].content

        # Verify SQLite persisted carried_tools directly on the intra-turn Epoch v2 node!
        assert "web_fetch" in ((intra_epoch.metadata or {}).get("carried_tool_names") or [])
        assert "web_fetch" in ((intra_epoch.metadata or {}).get("carried_tool_records") or {})

        # Turn 2 visibility & no-overflow check: once a_cur finishes and Turn 2 starts,
        # DefaultContextEngine.prepare MUST render the persisted intra-turn Epoch v2 node,
        # drop covered ROLE_CODE rounds so Turn 2 does NOT re-flood, preserve ToolCall /
        # ToolResult parity, and carry web_fetch straight from SQLite!
        store.update_node(sid, "a_cur", output="All 9 modules inspected!", status="done")
        store.append_message(sid, {
            "id": "u_next", "role": "user", "content": "Now summarize the top issue.",
            "predecessor": "a_cur", "source": "web", **owner,
        })
        store.append_message(sid, {
            "id": "a_next", "role": "assistant", "content": "",
            "predecessor": "u_next", "status": "running",
        })
        store.set_head(sid, "a_next")

        prep_t2 = engine.prepare(
            agent={}, session=store.get_session(sid) or {}, history=[],
            model=model, head_id="a_next", exclude_live_prompt=True,
        )
        t2_msgs = list(prep_t2.agent_messages)
        t2_epoch_msgs = [
            m for m in t2_msgs
            if m.role == "user"
            and "<epoch-header " in (m.content if isinstance(m.content, str) else getattr(m.content[0], "text", ""))
        ]
        assert len(t2_epoch_msgs) == 1, "Turn 2 must see the persisted intra-turn Epoch v2 node"
        assert any(
            t.get("name") == "web_fetch" for t in (t2_epoch_msgs[0].carried_tools or [])
        ), "Turn 2 must recover carried_tools straight from SQLite on the intra-turn Epoch v2 node"
        t2_all_text = "\n".join(
            (m.content if isinstance(m.content, str) else "\n".join(getattr(b, "text", "") for b in (m.content or ())))
            for m in t2_msgs
        )
        assert "metric_1=ok" not in t2_all_text, "Covered round 1 raw output must NOT re-flood Turn 2"
        assert estimate_history_tokens(t2_msgs) < model.context_window
        t2_calls = {
            b.id
            for m in t2_msgs
            if m.role == "assistant"
            for b in (m.content or ())
            if isinstance(b, ToolCall)
        }
        t2_results = {m.tool_call_id for m in t2_msgs if m.role == "toolResult"}
        assert t2_calls == t2_results

        # Resumed turn continuation (_continuation_agent_context) must also apply
        # _apply_intra_turn_epochs and forward initial_cued_bands from turn_view.
        from openprogram.runtime.context.prompt_assembly import turn_context
        from openprogram.runtime.conversation.turn_runtime.loop_runner import (
            _continuation_agent_context,
        )
        store.merge_node_metadata(sid, "u_next", {
            "turn_context": turn_context.put(
                [], turn_context.ATTACHMENT, "clm_budget_cue", "cue", band="soft_warn",
            ),
        })
        tc_out: dict = {}
        cont_ctx = _continuation_agent_context(
            SimpleNamespace(
                session_id=sid, user_msg_id="u_next", branch_id=None,
                background=False, history_override=None, run_note=None,
                speaker_id=None, spawned_from_session=None,
            ),
            SimpleNamespace(
                user_message_id="u_next",
                resolved_snapshot={"system_prompt": "sys", "model": {"id": model.id}},
                prior_messages=lambda: [],
            ),
            db=store,
            model=model,
            tools=[],
            runtime_contract=None,
            agent_profile={},
            assistant_msg_id="a_next",
            turn_compaction_out=tc_out,
        )
        assert "soft_warn" in tc_out["compact_turn"]._cued_bands
        assert any(
            m.role == "user"
            and "<epoch-header " in (m.content if isinstance(m.content, str) else getattr(m.content[0], "text", ""))
            for m in cont_ctx.messages
        )
        cont_text = "\n".join(
            (m.content if isinstance(m.content, str) else "\n".join(getattr(b, "text", "") for b in (m.content or ())))
            for m in cont_ctx.messages
        )
        assert "metric_1=ok" not in cont_text

        # Cross-turn compaction covering u_cur/a_cur cleanly supersedes the
        # intra-turn epoch on Turn 3 (no duplicate <epoch-header>).
        from openprogram.runtime.context.compaction import prompts as _prompts

        async def _cross_turn_summary(_model, _context, _options):
            body = "\n".join(
                f"## {sec}\nAll 9 modules verified; summarizing top issue."
                for sec in _prompts.SUMMARY_SECTIONS
            )
            return AssistantMessage(
                content=[TextContent(text=body)],
                api=model.api, provider=model.provider, model=model.id,
                stop_reason="stop", timestamp=0,
            )

        install_summary_reply(monkeypatch, _cross_turn_summary)
        store.update_node(sid, "a_next", output="Top issue summarized.", status="done")
        cross_res = asyncio.run(engine.compact(
            agent=None, session_id=sid, model=model,
            user_initiated=True, keep_recent_tokens=500, head_id="a_next",
        ))
        assert cross_res.ok and not cross_res.no_op and cross_res.summary_id
        prep_t3 = engine.prepare(
            agent={}, session=store.get_session(sid) or {}, history=[],
            model=model, head_id="a_next", exclude_live_prompt=False,
        )
        t3_epochs = [
            m for m in prep_t3.agent_messages
            if m.role == "user"
            and "<epoch-header " in (m.content if isinstance(m.content, str) else getattr(m.content[0], "text", ""))
        ]
        assert len(t3_epochs) == 1, "Cross-turn epoch must supersede intra-turn epoch with zero duplicates"
    finally:
        store.close()


def test_second_intra_turn_compaction_passes_plain_markdown_working_state(
    tmp_path, monkeypatch,
):
    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.runtime.context.session_database.turn_store", lambda _sid: store)
    _set_mode(monkeypatch, "clm_epoch")
    owner = local_owner_authority()

    try:
        sid = "intra_second_ws"
        store.create_session(sid, "main")
        store.append_message(sid, {
            "id": "u_cur", "role": "user", "content": "Never drop data; run multi-pass scan.",
            "predecessor": None, "source": "web", **owner,
        })
        store.append_message(sid, {
            "id": "a_cur", "role": "assistant", "content": "",
            "predecessor": "u_cur", "status": "running",
        })
        store.set_head(sid, "a_cur")

        model = _model(window=32_000)
        eng = DefaultContextEngine()
        captured_prev_summaries: list[str | None] = []

        async def _spy_intra(
            *, messages, model, previous_summary=None, staged_notes="",
            cancel_event=None, max_tokens_override=None,
        ):
            captured_prev_summaries.append(previous_summary)
            idx = len(captured_prev_summaries)
            return f"## Active Goal\nPass {idx} plain working state."

        monkeypatch.setattr(eng.summarizer, "summarise_intra_turn", _spy_intra)

        req = SimpleNamespace(
            session_id=sid, user_msg_id="u_cur", branch_id=None,
            background=False, history_override=None,
        )
        tc = TurnCompaction(
            engine=eng, req=req, db=store, agent_profile={}, model=model,
            tools=[], system_prompt="sys", render_kwargs={}, turn_tip="a_cur",
            prefix_len=0, on_event=lambda _e: None, cancel_event=threading.Event(),
        )

        def _round(k: int) -> list:
            return [
                _reply(model, ToolCall(id=f"rc_{k}", name="bash", arguments={"k": k}), stop="toolUse"),
                ToolResultMessage(
                    tool_call_id=f"rc_{k}", tool_name="bash",
                    content=[TextContent(text=f"RESULT_{k} " + ("x " * 300))], timestamp=k,
                ),
            ]

        msgs1 = [
            UserMessage(content="Never drop data; run multi-pass scan.", timestamp=0),
            *_round(1), *_round(2), *_round(3),
        ]
        after1 = asyncio.run(tc._compact_intra_turn_rounds(msgs1, "mid_turn"))
        assert after1 is not None
        assert len(captured_prev_summaries) == 1
        assert captured_prev_summaries[0] is None

        # Append two more rounds and trigger a second intra-turn compaction.
        msgs2 = [*after1, *_round(4), *_round(5)]
        after2 = asyncio.run(tc._compact_intra_turn_rounds(msgs2, "mid_turn"))
        assert after2 is not None
        assert len(captured_prev_summaries) == 2
        prev_ws = captured_prev_summaries[1] or ""
        assert "Pass 1 plain working state." in prev_ws
        assert "<epoch-header" not in prev_ws
        assert "<verified-owner-directives" not in prev_ws
        assert "<working-context" not in prev_ws

        # Still strictly one <epoch-header> message in live context!
        epoch_count = sum(
            1 for m in after2
            if m.role == "user"
            and "<epoch-header " in (m.content if isinstance(m.content, str) else getattr(m.content[0], "text", ""))
        )
        assert epoch_count == 1
    finally:
        store.close()


# ---------------------------------------------------------------------------
# (e) Soft cues inside live agent_loop never mutate prefix units 0..N-1
# ---------------------------------------------------------------------------


def test_live_loop_soft_cues_fire_once_per_band_without_prefix_mutation(tmp_path, monkeypatch):
    _set_mode(
        monkeypatch,
        "clm_epoch",
        auto_compact_percent=80,
        auto_compact_token_limit=0,
        clm_soft_warn_ratio=0.65,
        clm_soft_commit_ratio=0.85,
    )
    model = _model(window=100_000)
    eng = DefaultContextEngine()
    req = SimpleNamespace(session_id="live_cue", user_msg_id="u1", branch_id="main")
    tc = TurnCompaction(
        engine=eng, req=req, db=None, agent_profile={}, model=model,
        tools=[], system_prompt="sys", render_kwargs={}, turn_tip="a1",
        prefix_len=0, on_event=lambda _e: None, cancel_event=None,
    )

    # Steady occupancy progression across 5 rounds (hard=80K, warn=52K, commit=68K):
    # 48K (60% normal) -> 54K (68% soft_warn) -> 58K (73% still soft_warn, 0 repeat)
    # -> 70K (88% soft_commit) -> 72K (90% still soft_commit, 0 repeat).
    usages = [48_000, 54_000, 58_000, 70_000, 72_000]
    step_idx = {"i": 0}

    def _fake_measure(_messages):
        u = usages[min(step_idx["i"], len(usages) - 1)]
        budget = SimpleNamespace(
            context_window=100_000,
            input_used=u - 16_384,
            output_reserve=16_384,
            input_used_pct=u / 100_000,
        )
        return budget, set()

    monkeypatch.setattr(tc, "_measure_budget", _fake_measure)

    async def _exec_step(_call_id, args, _cancel, _on_update):
        return AgentToolResult(content=[TextContent(text=f"step {args['n']} ok")])

    step_tool = AgentTool(
        name="step", label="step", description="step",
        parameters={"type": "object"}, execute=_exec_step,
    )

    recorded_notes: list[str] = []
    sent_requests: list = []

    def _stream(_model, context, _options):
        sent_requests.append(sent(model, Context(system_prompt="sys", messages=list(context.messages))))
        n = len(sent_requests)
        step_idx["i"] = n - 1
        if n <= 5:
            msg = _reply(model, ToolCall(id=f"s{n}", name="step", arguments={"n": n}), stop="toolUse")
        else:
            msg = _reply(model, TextContent(text="finished"), stop="stop")

        async def _gen():
            yield EventStart(partial=msg)
            yield EventDone(
                reason="toolUse" if msg.stop_reason == "toolUse" else "stop",
                message=msg,
            )
        return _gen()

    async def _run():
        stream = agent_loop(
            [UserMessage(content="Run 5 steps.", timestamp=1)],
            AgentContext(tools=[step_tool], memory_prefetch=""),
            AgentLoopConfig(
                model=model,
                convert_to_llm=lambda msgs: msgs,
                compact_turn=tc,
                on_runtime_note=recorded_notes.append,
            ),
            stream_fn=_stream,
        )
        async for _ in stream:
            pass
        return await stream.result()

    asyncio.run(asyncio.wait_for(_run(), 15))
    # Exactly TWO cues fired across 5 rounds: one soft_warn at 68%, one soft_commit at 88%.
    assert len(recorded_notes) == 2
    assert "68%" in recorded_notes[0]
    assert 'action="commit_epoch"' in recorded_notes[1]

    # Every consecutive request strictly extends the previous request's prefix units (0 breaks!).
    fps = [prefix_fingerprint.fingerprint(r) for r in sent_requests]
    for prev_fp, next_fp in zip(fps, fps[1:]):
        assert prefix_fingerprint.first_break(prev_fp, next_fp) == (None, None)
        assert next_fp["units"][: len(prev_fp["units"])] == prev_fp["units"]


# ---------------------------------------------------------------------------
# (f) Rewind & multi-branch isolation after intra-turn and proactive commits
# ---------------------------------------------------------------------------


def test_branch_isolation_and_rewind_after_intra_turn_and_proactive_epochs(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.runtime.context.session_database.turn_store", lambda _sid: store)
    _set_mode(monkeypatch, "clm_epoch")
    owner = local_owner_authority()

    try:
        sid = "branch_iso_s1"
        store.create_session(sid, "main")
        # Shared trunk u0 -> a0
        store.append_message(sid, {
            "id": "u0", "role": "user", "content": "Shared trunk", "predecessor": None,
            "source": "web", **owner,
        })
        store.append_message(sid, {
            "id": "a0", "role": "assistant", "content": "Trunk answer", "predecessor": "u0",
            "status": "done",
        })
        # Branch A: u1_a -> a1_a with completed intra-turn code nodes
        store.append_message(sid, {
            "id": "u1_a", "role": "user", "content": "Branch A task", "predecessor": "a0",
            "source": "web", **owner,
        })
        store.append_message(sid, {
            "id": "a1_a", "role": "assistant", "content": "", "predecessor": "u1_a",
            "status": "running",
        })
        for idx in (1, 2):
            SessionNodeWriter(store, sid, advance_head=False).append(Call(
                id=f"a1_a_t_c{idx}",
                role=ROLE_CODE,
                name="bash",
                caller="a1_a",
                output=f"BRANCH_A_EVIDENCE_{idx} " * 400,
                metadata={"tool_call_id": f"c{idx}"},
            ))
        # Sibling Branch B forked off a0: u1_b -> a1_b
        store.append_message(sid, {
            "id": "u1_b", "role": "user", "content": "Branch B task", "predecessor": "a0",
            "source": "web", **owner,
        })
        store.append_message(sid, {
            "id": "a1_b", "role": "assistant", "content": "Branch B reply", "predecessor": "u1_b",
            "status": "done",
        })
        store.set_head(sid, "a1_a")

        eng = DefaultContextEngine()

        async def _intra_sum(**_kw):
            return "## Active Goal\nBranch A intra-turn checkpoint."

        monkeypatch.setattr(eng.summarizer, "summarise_intra_turn", _intra_sum)
        res = asyncio.run(eng.compact_intra_turn(
            session_id=sid,
            model=_model(window=40_000),
            cut_messages=[
                ToolResultMessage(
                    tool_call_id="c1", tool_name="bash",
                    content=[TextContent(text="BRANCH_A_EVIDENCE_1 " * 400)], timestamp=1,
                ),
                ToolResultMessage(
                    tool_call_id="c2", tool_name="bash",
                    content=[TextContent(text="BRANCH_A_EVIDENCE_2 " * 400)], timestamp=2,
                ),
            ],
            covers_ids=["a1_a_t_c1", "a1_a_t_c2"],
            head_id="a1_a",
            predecessor="u1_a",
            tokens_before=25_000,
            branch_id="branch_a",
            trigger="mid_turn",
            db=store,
        ))
        assert res.ok and res.summary_id

        # Branch B sees ZERO trace of Branch A's intra-turn epoch or tool calls.
        graph = SessionNodeWriter(store, sid).load()
        ids_b = render_context(graph, head_id="a1_b", frame_entry_seq=-1)
        assert res.summary_id not in ids_b
        assert "a1_a_t_c1" not in ids_b
        assert active_summary_for_chain(graph, render_spine(graph, "a1_b")) is None

        # Branch A's spine u0 -> a0 -> u1_a -> a1_a stays intact (u1_a/a1_a NOT hidden!).
        ids_a = render_context(graph, head_id="a1_a", frame_entry_seq=-1)
        assert "u1_a" in ids_a and "a1_a" in ids_a
        assert store.get_session(sid)["head_id"] == "a1_a"

        # PendingEpochCommit on branch_a must NOT be consumed by branch_b!
        staging.record_pending_epoch_commit(staging.PendingEpochCommit(
            session_id=sid,
            epoch_id=res.summary_id,
            branch_id="branch_a",
            head_id="a1_a",
            covers_ids=("a1_a_t_c1", "a1_a_t_c2"),
            epoch_seq=1,
        ))
        tc_b = TurnCompaction(
            engine=eng,
            req=SimpleNamespace(session_id=sid, user_msg_id="u1_b", branch_id="branch_b"),
            db=store, agent_profile={}, model=_model(), tools=[],
            system_prompt="sys", render_kwargs={}, turn_tip="a1_b",
            prefix_len=0, on_event=lambda _e: None, cancel_event=None,
        )
        assert tc_b.consume_pending_swap([UserMessage(content="Branch B task", timestamp=1)]) is None
        # Still available for branch_a!
        assert staging.consume_pending_epoch_commit(sid, "branch_a") is not None

        # Rewinding Branch A back to a0 retracts u1_a/a1_a cleanly without corrupting trunk.
        store.delete_nodes(sid, ["u1_a", "a1_a"])
        rewound_graph = SessionNodeWriter(store, sid).load()
        ids_rewound = render_context(rewound_graph, head_id="a0", frame_entry_seq=-1)
        assert ids_rewound == ["u0", "a0"]
        assert res.summary_id not in ids_rewound
    finally:
        store.close()
