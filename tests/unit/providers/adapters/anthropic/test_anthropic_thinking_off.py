"""First-party Anthropic Messages API thinking-off wire contract.

Verified against ``GET /v1/models/{id}`` ``capabilities.thinking.types``:
omitting ``thinking`` lets adaptive models (e.g. ``claude-haiku-5-5``) think
anyway, while sending ``"disabled"`` to models that disallow it returns HTTP 400.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

from openprogram.models.providers.adapters.anthropic import anthropic
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions, TextContent, UserMessage
from tests.support.request_wire import sdk_body


class _Stream:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration

    async def get_final_message(self):
        return NS(usage=NS(input_tokens=1, output_tokens=1), stop_reason="end_turn")


def _sent(monkeypatch, model_id, options, *, provider="anthropic",
          base_url="https://api.anthropic.com", reasoning=True):
    params = {}

    def stream(**kwargs):
        params.update(sdk_body(kwargs))
        return _Stream()

    monkeypatch.setattr(anthropic, "_build_client",
                        lambda *args, **kwargs: (NS(messages=NS(stream=stream)), False))
    model = Model(id=model_id, name=model_id, provider=provider, api="anthropic-messages",
                  base_url=base_url, reasoning=reasoning)

    async def run():
        messages = [UserMessage(content=[TextContent(text="hi")], timestamp=0)]
        return [event async for event in anthropic.stream_simple(model, Context(messages=messages), options)]

    asyncio.run(run())
    return params


@pytest.mark.parametrize("model_id, expected", [
    ("claude-haiku-5-5", {"type": "disabled"}),
    ("claude-haiku-5-5[1m]", {"type": "disabled"}),
    ("claude-haiku-4-5-20251001", {"type": "disabled"}),
    ("claude-opus-4-6", {"type": "disabled"}),
    ("claude-opus-4-7", {"type": "disabled"}),
    ("claude-opus-4-8", {"type": "disabled"}),
    ("claude-sonnet-4-6", {"type": "disabled"}),
    ("claude-opus-5", {"type": "disabled"}),
    ("claude-sonnet-5", {"type": "disabled"}),
    ("claude-sonnet-5-5", {"type": "between_tools"}),
    ("claude-opus-5-5", None),
    ("claude-opus-5-6", None),
    ("claude-sonnet-5-6", None),
    ("claude-fable-5", None),
    ("claude-fable-5-2", None),
])
def test_reasoning_off_sends_model_supported_thinking_type(monkeypatch, model_id, expected):
    params = _sent(monkeypatch, model_id, SimpleStreamOptions(api_key="test", reasoning="off"))
    assert params.get("thinking") == expected


def test_reasoning_none_omits_thinking_field(monkeypatch):
    params = _sent(monkeypatch, "claude-haiku-5-5", SimpleStreamOptions(api_key="test", reasoning=None))
    assert "thinking" not in params


def test_third_party_and_non_reasoning_models_never_receive_thinking_disabled(monkeypatch):
    off = SimpleStreamOptions(api_key="test", reasoning="off")
    assert "thinking" not in _sent(monkeypatch, "claude-haiku-5-5", off, reasoning=False)
    assert "thinking" not in _sent(monkeypatch, "claude-haiku-5-5", off, provider="openrouter",
                                   base_url="https://openrouter.ai/api")
    assert "thinking" not in _sent(monkeypatch, "claude-haiku-5-5", off,
                                   base_url="https://proxy.example.com")
    assert "thinking" not in _sent(monkeypatch, "MiniMax-M4", off, provider="minimax",
                                   base_url="https://api.minimax.io/anthropic")
