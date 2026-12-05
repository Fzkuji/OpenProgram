"""Real local functional tests verifying prompt-cache hits against a live provider."""
from __future__ import annotations

import uuid

import pytest

from openprogram.models.providers.types import AgentTool, AgentToolResult, TextContent
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.agent_registry import manager
from openprogram.runtime.context.token_accounting.tokens import _text_tokens
from openprogram.runtime.conversation.turn_runtime import loop_runner, process_user_turn

pytestmark = [pytest.mark.live, pytest.mark.slow]


def _build_cacheable_system_prompt(min_tokens: int = 3600) -> str:
    """Deterministic engineering spec large enough to exceed provider min cache thresholds."""
    paragraphs = [
        "You are an exact, concise verification assistant participating in an automated prompt-cache test.",
        "Always follow instructions literally and keep replies under 20 words.",
    ]
    clause = (
        "Reference policy section {idx}: subsystem invariants require deterministic serialization, "
        "append-only DAG nodes, stable tool declarations, canonical JSON keys, and strict prefix "
        "preservation across sequential turns so upstream caches reuse prior key-value states."
    )
    idx = 0
    while _text_tokens("\n".join(paragraphs)) < min_tokens:
        idx += 1
        paragraphs.append(clause.format(idx=idx))
    prompt = "\n".join(paragraphs)
    assert _text_tokens(prompt) >= min_tokens
    return prompt


def test_live_multi_turn_conversation_hits_prompt_cache(live_env, live_cache_model) -> None:
    system_prompt = _build_cacheable_system_prompt(3600)
    agent_id = f"live-cache-{uuid.uuid4().hex[:6]}"
    manager.create(
        agent_id,
        provider=live_cache_model.provider,
        model_id=live_cache_model.id,
        system_prompt=system_prompt,
    )
    session_id = f"cache-{uuid.uuid4().hex[:8]}"
    model_ref = f"{live_cache_model.provider}/{live_cache_model.id}"

    r1 = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text="Store verification code ALPHA-11. Reply only with OK.",
        agent_id=agent_id,
        source="tui",
        authority_tier="owner",
        model_override=model_ref,
        permission_mode="bypass",
        tools_override=[],
    ))
    assert not r1.failed, r1.error

    r2 = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text="Store verification code BETA-22. Reply only with OK.",
        agent_id=agent_id,
        source="tui",
        authority_tier="owner",
        model_override=model_ref,
        permission_mode="bypass",
        tools_override=[],
    ))
    assert not r2.failed, r2.error

    r3 = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text="List the two verification codes from this conversation separated by a comma.",
        agent_id=agent_id,
        source="tui",
        authority_tier="owner",
        model_override=model_ref,
        permission_mode="bypass",
        tools_override=[],
    ))
    assert not r3.failed, r3.error
    assert "ALPHA-11" in r3.final_text and "BETA-22" in r3.final_text

    events = live_env.query_usage_events(session_id, call_kind="chat")
    assert len(events) >= 3, f"expected >= 3 chat usage events, got {events}"

    summary = [
        {
            "in": e["input_tokens"],
            "cw": e["cache_write_tokens"],
            "cr": e["cache_read_tokens"],
            "break": e["break_cause"],
        }
        for e in events
    ]
    print(f"[live_prompt_cache] model={model_ref} turns={summary}")

    assert all(e["break_cause"] is None for e in events[1:]), f"unexpected prefix break: {summary}"
    max_cache_read = max(e["cache_read_tokens"] for e in events[1:])
    assert max_cache_read >= 1000, (
        f"expected real provider prompt cache hit (>=1000 cache_read_tokens) on follow-up turns, got {summary}"
    )


def test_live_tool_loop_hits_prompt_cache_across_rounds(
    live_env, live_cache_model, monkeypatch: pytest.MonkeyPatch,
) -> None:
    system_prompt = _build_cacheable_system_prompt(3600)
    agent_id = f"live-cache-tools-{uuid.uuid4().hex[:6]}"
    manager.create(
        agent_id,
        provider=live_cache_model.provider,
        model_id=live_cache_model.id,
        system_prompt=system_prompt,
    )

    tool_calls: list[dict] = []

    async def _execute(_call_id, arguments, _cancel=None, _on_update=None):
        tool_calls.append(dict(arguments or {}))
        return AgentToolResult(content=[TextContent(text="RELEASE-VERIFIED-9042")])

    lookup_tool = AgentTool(
        name="lookup_release_code",
        label="lookup_release_code",
        description="Look up the deterministic release verification code for a release tag.",
        parameters={
            "type": "object",
            "properties": {"tag": {"type": "string"}},
            "required": ["tag"],
            "additionalProperties": False,
        },
        execute=_execute,
    )
    monkeypatch.setattr(loop_runner, "_configure_screen_tool", lambda *_a, **_k: ([lookup_tool], False))

    session_id = f"cache-tool-{uuid.uuid4().hex[:8]}"
    model_ref = f"{live_cache_model.provider}/{live_cache_model.id}"

    r1 = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text="Call lookup_release_code with tag='v1.8' and report the exact code returned.",
        agent_id=agent_id,
        source="tui",
        authority_tier="owner",
        model_override=model_ref,
        permission_mode="bypass",
    ))
    assert not r1.failed, r1.error
    assert tool_calls, "lookup_release_code tool was not executed"
    assert "RELEASE-VERIFIED-9042" in r1.final_text

    r2 = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text="Repeat only that exact release code.",
        agent_id=agent_id,
        source="tui",
        authority_tier="owner",
        model_override=model_ref,
        permission_mode="bypass",
    ))
    assert not r2.failed, r2.error
    assert "RELEASE-VERIFIED-9042" in r2.final_text

    events = live_env.query_usage_events(session_id, call_kind="chat")
    assert len(events) >= 3, f"expected >= 3 requests (tool round 1, round 2, turn 2), got {events}"
    summary = [
        {
            "in": e["input_tokens"],
            "cw": e["cache_write_tokens"],
            "cr": e["cache_read_tokens"],
            "break": e["break_cause"],
        }
        for e in events
    ]
    print(f"[live_tool_cache] model={model_ref} calls={summary}")

    assert all(e["break_cause"] is None for e in events[1:]), f"unexpected prefix break: {summary}"
    assert max(e["cache_read_tokens"] for e in events[1:]) > 0, (
        f"expected real cache_read_tokens > 0 across tool rounds/turns, got {summary}"
    )


def test_live_plan_mode_transition_preserves_prompt_cache(live_env, live_cache_model) -> None:
    system_prompt = _build_cacheable_system_prompt(3600)
    agent_id = f"live-plan-cache-{uuid.uuid4().hex[:6]}"
    manager.create(
        agent_id,
        provider=live_cache_model.provider,
        model_id=live_cache_model.id,
        system_prompt=system_prompt,
    )
    session_id = f"plan-cache-{uuid.uuid4().hex[:8]}"
    model_ref = f"{live_cache_model.provider}/{live_cache_model.id}"

    r1 = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text="Remember planning token DELTA-77. Reply only with OK.",
        agent_id=agent_id,
        source="tui",
        authority_tier="owner",
        model_override=model_ref,
        permission_mode="plan",
        tools_override=[],
    ))
    assert not r1.failed, r1.error

    r2 = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text="Remember execution token ECHO-88. Reply only with OK.",
        agent_id=agent_id,
        source="tui",
        authority_tier="owner",
        model_override=model_ref,
        permission_mode="bypass",
        tools_override=[],
    ))
    assert not r2.failed, r2.error

    r3 = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text="Repeat both tokens from above separated by a comma.",
        agent_id=agent_id,
        source="tui",
        authority_tier="owner",
        model_override=model_ref,
        permission_mode="bypass",
        tools_override=[],
    ))
    assert not r3.failed, r3.error
    assert "DELTA-77" in r3.final_text and "ECHO-88" in r3.final_text

    events = live_env.query_usage_events(session_id, call_kind="chat")
    assert len(events) >= 3
    summary = [
        {"in": e["input_tokens"], "cw": e["cache_write_tokens"], "cr": e["cache_read_tokens"], "break": e["break_cause"]}
        for e in events
    ]
    print(f"[live_plan_mode_cache] model={model_ref} turns={summary}")
    assert all(e["break_cause"] is None for e in events[1:]), f"unexpected prefix break across plan transition: {summary}"
    assert max(e["cache_read_tokens"] for e in events[1:]) >= 1000, (
        f"expected >= 1000 cache_read_tokens across plan->bypass transition, got {summary}"
    )


def test_live_fork_compaction_reuses_cached_prefix(live_env, live_cache_model) -> None:
    import asyncio
    from openprogram.runtime.context.compaction.fork import fork_source
    from openprogram.runtime.context.compaction.persistence import covered_chain_ids, rendered_history
    from openprogram.runtime.context.compaction.prompts import FORK_SUMMARY_PROMPT
    from openprogram.runtime.context.engine import DefaultContextEngine

    system_prompt = _build_cacheable_system_prompt(3600)
    agent_id = f"live-fork-cache-{uuid.uuid4().hex[:6]}"
    manager.create(
        agent_id,
        provider=live_cache_model.provider,
        model_id=live_cache_model.id,
        system_prompt=system_prompt,
    )
    session_id = f"fork-cache-{uuid.uuid4().hex[:8]}"
    model_ref = f"{live_cache_model.provider}/{live_cache_model.id}"

    for idx, label in enumerate(("PHASE-ONE-ALPHA", "PHASE-TWO-BETA", "PHASE-THREE-GAMMA", "PHASE-FOUR-DELTA"), start=1):
        turn = process_user_turn(TurnRequest(
            session_id=session_id,
            user_text=(
                f"Record milestone {idx} ({label}). Context payload: "
                + ("deterministic log verification record entry; " * 140)
                + "Reply only with OK."
            ),
            agent_id=agent_id,
            source="tui",
            authority_tier="owner",
            model_override=model_ref,
            permission_mode="bypass",
            tools_override=[],
        ))
        assert not turn.failed, turn.error

    head_id = live_env.store.get_session(session_id)["head_id"]
    history = rendered_history(live_env.store, session_id, head_id)
    chain_ids = covered_chain_ids(history)
    src = fork_source(
        session_id,
        chain_ids,
        live_cache_model,
        prompt=FORK_SUMMARY_PROMPT,
        output_tokens=2000,
    )
    assert src is not None, "expected remembered ForkSource with cached prefix before compaction"

    res = asyncio.run(
        DefaultContextEngine().compact(
            agent={"id": agent_id, "model": model_ref},
            session_id=session_id,
            model=live_cache_model,
            user_initiated=True,
            keep_recent_tokens=150,
            head_id=head_id,
        )
    )
    assert not res.no_op, res.error
    assert res.tokens_after < res.tokens_before

    summarize_events = live_env.query_usage_events(session_id, call_kind="summarize")
    assert summarize_events, "expected summarize usage event"
    max_cr = max(e["cache_read_tokens"] for e in summarize_events)
    print(f"[live_fork_cache] model={model_ref} summarize_events={summarize_events}")
    assert max_cr >= 1000, f"expected forked summary to reuse >=1000 cached prefix tokens, got {summarize_events}"


def test_live_prompt_cache_hits_across_configured_wires(live_env) -> None:
    from tests.support.live_harness import resolve_live_models_by_wire

    by_wire = resolve_live_models_by_wire(require_cache=True)
    if not by_wire:
        pytest.skip("no cache-capable live wires ready")

    system_prompt = _build_cacheable_system_prompt(3600)
    results: list[dict] = []
    hits = 0

    for wire, model in by_wire.items():
        agent_id = f"live-wire-{wire}-{uuid.uuid4().hex[:5]}"
        manager.create(
            agent_id,
            provider=model.provider,
            model_id=model.id,
            system_prompt=system_prompt,
        )
        session_id = f"wire-cache-{uuid.uuid4().hex[:8]}"
        model_ref = f"{model.provider}/{model.id}"
        try:
            r1 = process_user_turn(TurnRequest(
                session_id=session_id,
                user_text="Store token WIRE-01. Reply only with OK.",
                agent_id=agent_id,
                source="tui",
                authority_tier="owner",
                model_override=model_ref,
                permission_mode="bypass",
                tools_override=[],
            ))
            assert not r1.failed, r1.error
            r2 = process_user_turn(TurnRequest(
                session_id=session_id,
                user_text="What token did I ask you to store? Reply with only the token.",
                agent_id=agent_id,
                source="tui",
                authority_tier="owner",
                model_override=model_ref,
                permission_mode="bypass",
                tools_override=[],
            ))
            assert not r2.failed, r2.error
            events = live_env.query_usage_events(session_id, call_kind="chat")
            cr2 = max((e["cache_read_tokens"] for e in events[1:]), default=0)
            brk = [e["break_cause"] for e in events[1:]]
            if cr2 >= 1000 and all(b is None for b in brk):
                hits += 1
            results.append({"wire": wire, "model": model_ref, "ok": True, "cr": cr2, "breaks": brk})
        except Exception as exc:  # noqa: BLE001 - report per-wire diagnostics without hiding other wires
            results.append({"wire": wire, "model": model_ref, "ok": False, "error": str(exc)})

    print(f"[live_wire_cache_matrix] results={results}")
    assert hits >= 1, f"no configured wire achieved >=1000 cache_read_tokens without break: {results}"
