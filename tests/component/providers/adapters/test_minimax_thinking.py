"""MiniMax reasons as it likes, so an effort picked for it sends no thinking
field; a Claude model that takes a budget still gets one."""
import asyncio

from openprogram.models.providers.adapters.anthropic import anthropic
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions


def _sent(monkeypatch, provider: str, model_id: str, base_url: str) -> dict:
    captured: dict = {}

    class Captured(Exception):
        pass

    def on_payload(params, model):
        captured.update(params)
        raise Captured

    monkeypatch.setattr(anthropic, "_build_client", lambda *args, **kwargs: (object(), False))
    model = Model(id=model_id, name=model_id, api="anthropic-messages", provider=provider,
                  base_url=base_url, reasoning=True, max_tokens=32000)

    async def consume():
        async for _ in anthropic.stream_simple(
                model, Context(), SimpleStreamOptions(api_key="k", reasoning="high", on_payload=on_payload)):
            pass
    try:
        asyncio.run(consume())
    except Captured:
        pass
    return captured


def test_minimax_gets_no_thinking_field(monkeypatch) -> None:
    sent = _sent(monkeypatch, "minimax-cn-coding-plan", "MiniMax-M4", "https://api.minimaxi.com/anthropic")
    assert sent, "the request was built"
    assert "thinking" not in sent
    assert "effort" not in (sent.get("output_config") or {})


def test_a_budgeted_claude_model_still_gets_its_budget(monkeypatch) -> None:
    sent = _sent(monkeypatch, "anthropic", "claude-sonnet-4-5", "https://api.anthropic.com")
    assert sent["thinking"]["type"] == "enabled"
    assert sent["thinking"]["budget_tokens"] > 0
