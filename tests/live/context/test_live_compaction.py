"""Real local functional tests for context compaction against a live LLM provider."""
from __future__ import annotations

import asyncio
import uuid

import pytest

from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.agent_registry import manager
from openprogram.runtime.context.compaction.fork import fork_source
from openprogram.runtime.context.compaction.persistence import covered_chain_ids, rendered_history
from openprogram.runtime.context.compaction.prompts import FORK_SUMMARY_PROMPT, missing_sections
from openprogram.runtime.context.engine import DefaultContextEngine
from openprogram.state.store.session.reading.visibility import render_context
from openprogram.runtime.context.session_dag.render import render_dag_messages
from openprogram.runtime.context.token_accounting.tokens import estimate_history_tokens
from openprogram.runtime.conversation.turn_runtime import process_user_turn
from openprogram.state.store.session.nodes import Call, ROLE_CODE
from openprogram.state.store.session.session_node_writer import SessionNodeWriter

pytestmark = [pytest.mark.live, pytest.mark.slow]


def _append_turns(
    store,
    session_id: str,
    turns: list[tuple[str, str, str]],
    *,
    prev: str | None = None,
    start_idx: int = 0,
    filler_repeat: int = 45,
) -> str:
    for offset, (user_text, assistant_text, tool_prefix) in enumerate(turns):
        idx = start_idx + offset
        uid = f"u{idx}"
        aid = f"a{idx}"
        tid = f"t{idx}"
        store.append_message(session_id, {
            "id": uid, "role": "user", "content": user_text, "predecessor": prev,
        })
        store.append_message(session_id, {
            "id": aid, "role": "assistant", "content": assistant_text, "predecessor": uid,
        })
        filler = "diagnostic trace line: subsystem=telemetry status=healthy latency_ok=true\n" * filler_repeat
        SessionNodeWriter(store, session_id, advance_head=False).append(Call(
            id=tid,
            role=ROLE_CODE,
            name="inspect_service",
            caller=aid,
            output=tool_prefix + filler,
        ))
        prev = aid
    assert prev is not None
    store.set_head(session_id, prev)
    return prev


def _seed_verbose_conversation(store, session_id: str, agent_id: str, *, filler_repeat: int = 45) -> str:
    store.create_session(session_id, agent_id)
    turns = [
        (
            "Initialize project COBALT-739 on service port 19482 using DuckDB as the primary analytics engine.",
            "Recorded: project codename COBALT-739, service port 19482, primary engine DuckDB.",
            "service=COBALT-739 port=19482 storage=DuckDB status=bootstrapped\n",
        ),
        (
            "Run schema audit and check retention settings.",
            "Schema audit complete; retention is 30 days.",
            "audit table=events rows=128400 retention_days=30 checksum=ok\n",
        ),
        (
            "Wait — cancel the Redis migration plan. We are keeping SQLite for session state.",
            "Understood. Cancelled the Redis migration; keeping SQLite for session state.",
            "migration_plan=cancelled target=redis active_store=sqlite\n",
        ),
        (
            "Collect latency histograms for endpoint /v1/ingest.",
            "Latency histograms collected for /v1/ingest.",
            "p50=12ms p95=41ms p99=89ms endpoint=/v1/ingest\n",
        ),
        (
            "Verify backup rotation and archive checksums.",
            "Backup rotation verified with SHA-256 manifests.",
            "backup_rotation=daily verify=pass archive_count=14\n",
        ),
        (
            "Check memory limits and worker concurrency.",
            "Worker concurrency is set to 4 with 2GiB RSS limit.",
            "workers=4 rss_limit_mb=2048 gc_mode=generational\n",
        ),
        (
            "Summarize the current deployment readiness status.",
            "Deployment readiness checks passed; waiting for final confirmation.",
            "readiness=green blockers=0\n",
        ),
    ]
    return _append_turns(store, session_id, turns, prev=None, start_idx=0, filler_repeat=filler_repeat)


def _rendered_tokens(store, session_id: str, head_id: str) -> tuple[list[str], int]:
    graph = SessionNodeWriter(store, session_id).load()
    ids = render_context(graph, head_id=head_id, frame_entry_seq=-1)
    messages = render_dag_messages(graph, ids)
    return ids, estimate_history_tokens(messages)


def test_live_compaction_shrinks_rendered_context_and_preserves_recallable_facts(
    live_env, live_model,
) -> None:
    agent_id = f"live-compact-{uuid.uuid4().hex[:6]}"
    manager.create(
        agent_id,
        provider=live_model.provider,
        model_id=live_model.id,
        system_prompt="You are a concise engineering assistant. Answer strictly from conversation context.",
    )
    session_id = f"compact-{uuid.uuid4().hex[:8]}"
    head_id = _seed_verbose_conversation(live_env.store, session_id, agent_id)

    before_ids, before_tokens = _rendered_tokens(live_env.store, session_id, head_id)
    assert before_tokens >= 4000, f"expected rich seeded context, got {before_tokens} tokens"

    engine = DefaultContextEngine()
    profile = {"id": agent_id, "model": f"{live_model.provider}/{live_model.id}"}
    result = asyncio.run(
        engine.compact(
            agent=profile,
            session_id=session_id,
            model=live_model,
            user_initiated=True,
            keep_recent_tokens=1500,
            head_id=head_id,
        )
    )

    assert not result.no_op, result.error
    assert result.summary_id
    assert result.tokens_after < result.tokens_before
    assert missing_sections(result.summary_text) == []

    after_ids, after_tokens = _rendered_tokens(live_env.store, session_id, head_id)
    assert result.summary_id in after_ids
    assert after_tokens < before_tokens * 0.65, (
        f"compaction did not shrink rendered context enough: before={before_tokens}, after={after_tokens}"
    )

    summary_lower = result.summary_text.lower()
    assert "cobalt-739" in summary_lower
    assert "19482" in result.summary_text
    assert "duckdb" in summary_lower

    follow_up = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text="What is our project codename and service port? Reply in one short sentence.",
        agent_id=agent_id,
        source="tui",
        authority_tier="owner",
        model_override=f"{live_model.provider}/{live_model.id}",
        permission_mode="bypass",
        tools_override=[],
    ))
    assert not follow_up.failed, follow_up.error
    assert "cobalt-739" in follow_up.final_text.lower()
    assert "19482" in follow_up.final_text
    print(
        f"[live_compaction] model={live_model.provider}/{live_model.id} "
        f"tokens_before={before_tokens} tokens_after={after_tokens} "
        f"ratio={after_tokens / before_tokens:.2f}"
    )


def test_live_fork_compaction_uses_remembered_request_and_reduces_context(
    live_env, live_model,
) -> None:
    agent_id = f"live-fork-compact-{uuid.uuid4().hex[:6]}"
    manager.create(
        agent_id,
        provider=live_model.provider,
        model_id=live_model.id,
        system_prompt="You are a concise engineering assistant.",
    )
    session_id = f"fork-compact-{uuid.uuid4().hex[:8]}"
    _seed_verbose_conversation(live_env.store, session_id, agent_id)

    live_turn = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text="Acknowledge that we are ready for a checkpoint. Reply with OK.",
        agent_id=agent_id,
        source="tui",
        authority_tier="owner",
        model_override=f"{live_model.provider}/{live_model.id}",
        permission_mode="bypass",
        tools_override=[],
    ))
    assert not live_turn.failed, live_turn.error

    head_id = live_env.store.get_session(session_id)["head_id"]
    history = rendered_history(live_env.store, session_id, head_id)
    chain_ids = covered_chain_ids(history)
    source = fork_source(
        session_id,
        chain_ids,
        live_model,
        prompt=FORK_SUMMARY_PROMPT,
        output_tokens=2000,
    )
    assert source is not None, "expected remembered ForkSource after live turn"

    _, before_tokens = _rendered_tokens(live_env.store, session_id, head_id)
    result = asyncio.run(
        DefaultContextEngine().compact(
            agent={"id": agent_id, "model": f"{live_model.provider}/{live_model.id}"},
            session_id=session_id,
            model=live_model,
            user_initiated=True,
            keep_recent_tokens=1500,
            head_id=head_id,
        )
    )
    assert not result.no_op, result.error
    assert result.tokens_after < result.tokens_before
    assert missing_sections(result.summary_text) == []

    _, after_tokens = _rendered_tokens(live_env.store, session_id, head_id)
    assert after_tokens < before_tokens * 0.70

    summarize_events = live_env.query_usage_events(session_id, call_kind="summarize")
    assert summarize_events, "expected UsageLedger to record a real summarize usage event"
    assert any((row["input_tokens"] + row["cache_read_tokens"] + row["output_tokens"]) > 0 for row in summarize_events)
    print(
        f"[live_fork_compaction] model={live_model.provider}/{live_model.id} "
        f"before={before_tokens} after={after_tokens} summarize_events={len(summarize_events)}"
    )


def test_live_recompaction_absorbs_prior_summary_and_keeps_early_facts(
    live_env, live_model,
) -> None:
    agent_id = f"live-recompact-{uuid.uuid4().hex[:6]}"
    manager.create(
        agent_id,
        provider=live_model.provider,
        model_id=live_model.id,
        system_prompt="You are a concise engineering assistant. Answer strictly from conversation context.",
    )
    session_id = f"recompact-{uuid.uuid4().hex[:8]}"
    head1 = _seed_verbose_conversation(live_env.store, session_id, agent_id)
    profile = {"id": agent_id, "model": f"{live_model.provider}/{live_model.id}"}
    engine = DefaultContextEngine()

    res1 = asyncio.run(
        engine.compact(
            agent=profile,
            session_id=session_id,
            model=live_model,
            user_initiated=True,
            keep_recent_tokens=1500,
            head_id=head1,
        )
    )
    assert not res1.no_op, res1.error
    assert res1.summary_id
    assert res1.tokens_after < res1.tokens_before

    extra_turns = [
        (
            "Stand up secondary telemetry pipeline QUARTZ-418 on port 28104 backed by ClickHouse.",
            "Secondary pipeline QUARTZ-418 initialized on port 28104 with ClickHouse storage.",
            "pipeline=QUARTZ-418 port=28104 store=ClickHouse status=online\n",
        ),
        (
            "Enable zstd compression on telemetry batches.",
            "zstd level 3 enabled for ClickHouse batch inserts.",
            "compression=zstd_lvl3 ratio=4.2x\n",
        ),
        (
            "Run partition compaction check on clickhouse shards.",
            "ClickHouse shard merge backlog is zero.",
            "shards=4 merge_backlog=0 status=healthy\n",
        ),
        (
            "Verify retention TTL for QUARTZ-418 metrics.",
            "QUARTZ-418 metrics retention confirmed at 14 days.",
            "pipeline=QUARTZ-418 ttl_days=14\n",
        ),
        (
            "Record current health status before second compaction.",
            "Both pipelines healthy; ready to re-compact.",
            "overall_status=green\n",
        ),
    ]
    head2 = _append_turns(live_env.store, session_id, extra_turns, prev=head1, start_idx=10)
    _, before2 = _rendered_tokens(live_env.store, session_id, head2)

    res2 = asyncio.run(
        engine.compact(
            agent=profile,
            session_id=session_id,
            model=live_model,
            user_initiated=True,
            keep_recent_tokens=1500,
            head_id=head2,
        )
    )
    assert not res2.no_op, res2.error
    assert res2.summary_id and res2.summary_id != res1.summary_id
    assert res2.tokens_after < res2.tokens_before
    assert missing_sections(res2.summary_text) == []

    after_ids, after2 = _rendered_tokens(live_env.store, session_id, head2)
    assert res2.summary_id in after_ids
    assert res1.summary_id not in after_ids, "second summary must supersede prior active summary in rendered chain"
    assert after2 < before2 * 0.70, f"re-compaction did not shrink enough: before={before2}, after={after2}"

    follow_up = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text=(
            "Name our first project codename (or primary engine) and our later pipeline codename with its port. "
            "Reply in one short sentence."
        ),
        agent_id=agent_id,
        source="tui",
        authority_tier="owner",
        model_override=f"{live_model.provider}/{live_model.id}",
        permission_mode="bypass",
        tools_override=[],
    ))
    assert not follow_up.failed, follow_up.error
    reply = follow_up.final_text.lower()
    assert ("cobalt-739" in reply or "duckdb" in reply), f"lost early fact after re-compaction: {follow_up.final_text}"
    assert "quartz-418" in reply, f"lost later fact after re-compaction: {follow_up.final_text}"
    print(f"[live_recompaction] before2={before2} after2={after2} reply={follow_up.final_text!r}")


def test_live_auto_compaction_triggers_inside_real_turn(
    live_env, live_model, monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_id = f"live-autocompact-{uuid.uuid4().hex[:6]}"
    manager.create(
        agent_id,
        provider=live_model.provider,
        model_id=live_model.id,
        system_prompt="You are a concise engineering assistant. Answer strictly from conversation context.",
    )
    session_id = f"autocompact-{uuid.uuid4().hex[:8]}"
    head_id = _seed_verbose_conversation(live_env.store, session_id, agent_id, filler_repeat=120)
    head_id = _append_turns(
        live_env.store,
        session_id,
        [
            ("Check disk queue depth.", "Disk queue depth is nominal.", "queue_depth=2\n"),
            ("Check replica lag.", "Replica lag is 15ms.", "replica_lag_ms=15\n"),
            ("Confirm alert routing.", "Alert routing verified.", "alerts=ok\n"),
        ],
        prev=head_id,
        start_idx=20,
        filler_repeat=120,
    )
    _, before_tokens = _rendered_tokens(live_env.store, session_id, head_id)
    assert before_tokens >= 16_500, f"expected >= 16500 tokens for auto-compact trigger, got {before_tokens}"

    # Simulate a 20k context window on real_context_window so default auto_compact_percent triggers naturally.
    # Import every consumer module before patching tokens.real_context_window so none binds the fake lambda.
    from openprogram.runtime.context import engine as engine_mod
    from openprogram.runtime.context.compaction import bounded_summary as bounded_summary_mod
    from openprogram.runtime.context.compaction import request as request_mod
    from openprogram.runtime.context.token_accounting import tokens as tokens_mod

    for target_mod in (tokens_mod, engine_mod, bounded_summary_mod, request_mod):
        monkeypatch.setattr(target_mod, "real_context_window", lambda _m: 20_000)

    captured_events: list[dict] = []
    turn = process_user_turn(
        TurnRequest(
            session_id=session_id,
            user_text="What is our project codename and primary analytics engine? Reply in one short sentence.",
            agent_id=agent_id,
            source="tui",
            authority_tier="owner",
            model_override=f"{live_model.provider}/{live_model.id}",
            permission_mode="bypass",
            tools_override=[],
        ),
        on_event=captured_events.append,
    )
    assert not turn.failed, turn.error

    compact_starts = [
        e.get("data") for e in captured_events
        if (e.get("data") or {}).get("type") == "compaction_started"
    ]
    assert compact_starts, "auto compaction did not fire inside process_user_turn"
    assert compact_starts[0].get("user_initiated") is False
    assert compact_starts[0].get("trigger") == "auto"

    summary_rows = [
        m for m in live_env.store.get_messages(session_id)
        if (m.get("metadata") or {}).get("compaction") or m.get("covers_ids")
    ]
    assert summary_rows, f"expected persisted compaction node after auto-compact: {captured_events}"
    latest_summary = summary_rows[-1]
    trigger = latest_summary.get("trigger") or (latest_summary.get("metadata") or {}).get("trigger")
    assert trigger == "auto", f"expected auto compaction trigger on summary node: {latest_summary}"

    new_head = live_env.store.get_session(session_id)["head_id"]
    after_ids, after_tokens = _rendered_tokens(live_env.store, session_id, new_head)
    assert latest_summary["id"] in after_ids
    assert after_tokens < before_tokens * 0.70
    reply = turn.final_text.lower()
    assert "cobalt-739" in reply or "duckdb" in reply, f"lost key context across auto-compaction: {turn.final_text}"
    print(f"[live_auto_compaction] before={before_tokens} after={after_tokens} reply={turn.final_text!r}")
