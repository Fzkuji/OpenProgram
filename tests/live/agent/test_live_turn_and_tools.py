"""Real local functional tests for agent tool execution, DAG persistence, and structured output."""
from __future__ import annotations

import hashlib
import uuid

import pytest

from openprogram.models.providers.structured_output import JsonSchemaOutput
from openprogram.models.providers.types import AgentTool, AgentToolResult, TextContent
from openprogram.runtime.agent.runtime.factory import create_runtime
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.agent_registry import manager
from openprogram.runtime.conversation.turn_runtime import loop_runner, process_user_turn

pytestmark = [pytest.mark.live, pytest.mark.slow]


def test_live_turn_executes_tool_and_persists_dag(
    live_env, live_model, monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_id = f"live-agent-{uuid.uuid4().hex[:6]}"
    manager.create(
        agent_id,
        provider=live_model.provider,
        model_id=live_model.id,
        system_prompt="You are a precise assistant. Always use tools when asked.",
    )

    seed_value = f"openprogram-{uuid.uuid4().hex[:8]}"
    expected_tag = "TAG-" + hashlib.sha256(seed_value.encode("utf-8")).hexdigest()[:10].upper()
    seen_args: list[dict] = []

    async def _execute(_call_id, arguments, _cancel=None, _on_update=None):
        seen_args.append(dict(arguments or {}))
        raw = str((arguments or {}).get("seed") or "")
        tag = "TAG-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10].upper()
        return AgentToolResult(content=[TextContent(text=tag)])

    tool = AgentTool(
        name="compute_token_tag",
        label="compute_token_tag",
        description="Compute the deterministic verification tag for a given seed string.",
        parameters={
            "type": "object",
            "properties": {"seed": {"type": "string"}},
            "required": ["seed"],
            "additionalProperties": False,
        },
        execute=_execute,
    )
    monkeypatch.setattr(loop_runner, "_configure_screen_tool", lambda *_a, **_k: ([tool], False))

    session_id = f"agent-tool-{uuid.uuid4().hex[:8]}"
    res = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text=f"Call compute_token_tag with seed={seed_value!r} and reply with the returned tag.",
        agent_id=agent_id,
        source="tui",
        authority_tier="owner",
        model_override=f"{live_model.provider}/{live_model.id}",
        permission_mode="bypass",
    ))

    assert not res.failed, res.error
    assert seen_args == [{"seed": seed_value}]
    assert expected_tag in res.final_text

    branch = live_env.store.get_branch(session_id)
    roles = [msg.get("role") for msg in branch]
    assert roles == ["user", "assistant"]
    nodes = live_env.store.get_nodes(session_id)
    assert any(getattr(n, "name", None) == "compute_token_tag" for n in nodes), (
        "tool node not persisted in DAG"
    )


def test_live_structured_output_conforms_to_json_schema(live_env, live_model) -> None:
    schema = {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["ready", "blocked"]},
            "port": {"type": "integer"},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["status", "port", "tags"],
        "additionalProperties": False,
    }
    output_spec = JsonSchemaOutput(
        schema=schema,
        name="live_health_report",
        fallback="prompt",
        max_validation_retries=1,
    )
    rt = create_runtime(provider=live_model.provider, model=live_model.id)
    try:
        result = rt.exec(
            content=[{
                "type": "text",
                "text": (
                    "Produce a JSON object with status='ready', port=18200, "
                    "and tags=['local', 'live']."
                ),
            }],
            toolset="none",
            response_format=output_spec,
            timeout_s=90,
        )
    finally:
        rt.close()

    assert isinstance(result, dict)
    assert result["status"] == "ready"
    assert result["port"] == 18200
    assert isinstance(result["tags"], list) and "local" in result["tags"]
