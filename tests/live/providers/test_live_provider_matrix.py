"""Real local functional tests verifying chat and tool calls across ready configured providers."""
from __future__ import annotations

import time
import uuid

import pytest

from openprogram.models.providers.types import AgentTool, AgentToolResult, TextContent
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.agent_registry import manager
from openprogram.runtime.conversation.turn_runtime import loop_runner, process_user_turn
from tests.support.live_harness import resolve_all_ready_live_models, resolve_live_model

pytestmark = [pytest.mark.live, pytest.mark.slow]


def test_live_ready_providers_chat_and_tool_calling(
    live_env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    models = resolve_all_ready_live_models(require_cache=False)
    if not models:
        pytest.skip("no ready live providers with credentials configured")

    primary = resolve_live_model(require_cache=False)
    primary_key = f"{primary.provider}/{primary.id}"

    expected_token = ""
    called_with: list[dict] = []

    async def _execute(_call_id, arguments, _cancel=None, _on_update=None):
        called_with.append(dict(arguments or {}))
        return AgentToolResult(content=[TextContent(text=expected_token)])

    lookup_tool = AgentTool(
        name="lookup_secret",
        label="lookup_secret",
        description="Return the deterministic verification token for the given slot.",
        parameters={
            "type": "object",
            "properties": {"slot": {"type": "string"}},
            "required": ["slot"],
            "additionalProperties": False,
        },
        execute=_execute,
    )
    monkeypatch.setattr(loop_runner, "_configure_screen_tool", lambda *_a, **_k: ([lookup_tool], False))

    matrix: list[dict] = []
    for idx, model in enumerate(models):
        model_ref = f"{model.provider}/{model.id}"
        agent_id = f"live-matrix-{model.provider}-{uuid.uuid4().hex[:5]}"
        manager.create(
            agent_id,
            provider=model.provider,
            model_id=model.id,
            system_prompt="You are a concise verification assistant. Always call tools when instructed.",
        )

        started = time.monotonic()
        chat_ok = False
        tool_ok = False
        error_msg = ""
        try:
            chat_res = process_user_turn(TurnRequest(
                session_id=f"matrix-chat-{uuid.uuid4().hex[:8]}",
                user_text="Compute 17 + 25 and reply with only the integer.",
                agent_id=agent_id,
                source="tui",
                authority_tier="owner",
                model_override=model_ref,
                permission_mode="bypass",
                tools_override=[],
            ))
            if chat_res.failed:
                raise RuntimeError(f"chat failed: {chat_res.error}")
            if "42" not in (chat_res.final_text or ""):
                raise RuntimeError(f"unexpected chat answer: {chat_res.final_text!r}")
            chat_ok = True

            expected_token = f"MATRIX-TOKEN-{idx}-{uuid.uuid4().hex[:6].upper()}"
            called_with.clear()
            tool_res = process_user_turn(TurnRequest(
                session_id=f"matrix-tool-{uuid.uuid4().hex[:8]}",
                user_text=f"Call lookup_secret with slot='s{idx}' and reply with the exact returned token.",
                agent_id=agent_id,
                source="tui",
                authority_tier="owner",
                model_override=model_ref,
                permission_mode="bypass",
            ))
            if tool_res.failed:
                raise RuntimeError(f"tool turn failed: {tool_res.error}")
            if not called_with:
                raise RuntimeError("lookup_secret tool was not invoked")
            if expected_token not in (tool_res.final_text or ""):
                raise RuntimeError(f"tool result missing from reply: {tool_res.final_text!r}")
            tool_ok = True
        except Exception as exc:  # noqa: BLE001 - capture per-provider status across matrix
            error_msg = str(exc)

        matrix.append({
            "model": model_ref,
            "api": model.api,
            "chat_ok": chat_ok,
            "tool_ok": tool_ok,
            "elapsed_s": round(time.monotonic() - started, 2),
            "error": error_msg,
        })

    for row in matrix:
        print(
            f"[live_provider_matrix] {row['model']} ({row['api']}) "
            f"chat_ok={row['chat_ok']} tool_ok={row['tool_ok']} elapsed={row['elapsed_s']}s"
            + (f" error={row['error']}" if row["error"] else "")
        )

    primary_row = next((r for r in matrix if r["model"] == primary_key), None)
    assert primary_row is not None and primary_row["chat_ok"] and primary_row["tool_ok"], (
        f"primary provider {primary_key} failed matrix verification: {matrix}"
    )
    assert any(r["chat_ok"] and r["tool_ok"] for r in matrix), f"all providers failed: {matrix}"
