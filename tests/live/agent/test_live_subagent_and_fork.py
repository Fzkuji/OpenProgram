"""Real local functional tests for forked sub-agent prefix cache sharing."""
from __future__ import annotations

import uuid

import pytest

from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.agent_registry import manager
from openprogram.runtime.conversation.turn_runtime import process_user_turn
from tests.live.context.test_live_prompt_cache import _build_cacheable_system_prompt

pytestmark = [pytest.mark.live, pytest.mark.slow]


def test_live_forked_subagent_reuses_parent_prefix_cache_without_moving_head(
    live_env, live_cache_model,
) -> None:
    system_prompt = _build_cacheable_system_prompt(3600)
    agent_id = f"live-fork-sub-{uuid.uuid4().hex[:6]}"
    manager.create(
        agent_id,
        provider=live_cache_model.provider,
        model_id=live_cache_model.id,
        system_prompt=system_prompt,
    )
    session_id = f"fork-sub-{uuid.uuid4().hex[:8]}"
    model_ref = f"{live_cache_model.provider}/{live_cache_model.id}"

    parent = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text="Store parent project codename ORION-904 for downstream inspection. Reply only with OK.",
        agent_id=agent_id,
        source="tui",
        authority_tier="owner",
        model_override=model_ref,
        permission_mode="bypass",
        tools_override=[],
    ))
    assert not parent.failed, parent.error

    parent_head = (live_env.store.get_session(session_id) or {}).get("head_id")
    assert parent_head, "expected non-empty parent head_id"

    child = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text="Repeat the exact codename stored in the parent turn. Reply with only the codename.",
        agent_id=agent_id,
        source="agent_spawn",
        branch_from=parent_head,
        advance_head=False,
        authority_tier="owner",
        model_override=model_ref,
        permission_mode="bypass",
        tools_override=[],
    ))
    assert not child.failed, child.error
    assert "ORION-904" in child.final_text, f"forked child lost parent context: {child.final_text!r}"

    current_head = (live_env.store.get_session(session_id) or {}).get("head_id")
    assert current_head == parent_head, f"forked child moved session head from {parent_head} to {current_head}"

    events = live_env.query_usage_events(session_id, call_kind="chat")
    assert len(events) >= 2, f"expected parent + child chat usage events, got {events}"
    child_cr = events[-1]["cache_read_tokens"]
    print(f"[live_subagent_fork] model={model_ref} events={events}")
    assert child_cr >= 1000, f"expected >=1000 cached prefix tokens on forked child turn, got {events}"
