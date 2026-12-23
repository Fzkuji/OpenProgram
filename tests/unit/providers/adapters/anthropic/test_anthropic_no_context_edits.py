"""No request carries server-side context edits (context/compaction.html,
"What is not done"): old tool results leave the context only through
compaction, as in Pi, Oh My Pi and Codex."""
import asyncio
from types import SimpleNamespace as NS

import pytest

from openprogram.models.providers.adapters.anthropic import anthropic
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions, ToolResultMessage, TextContent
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


def _sent(monkeypatch, model_id, options):
    """The parameters of a request with 80 tool results in its history."""
    params = {}

    def stream(**kwargs):
        params.update(sdk_body(kwargs))
        return _Stream()

    monkeypatch.setattr(anthropic, "_build_client",
                        lambda *args, **kwargs: (NS(messages=NS(stream=stream)), False))
    model = Model(id=model_id, name="test", provider="anthropic", api="anthropic-messages",
                  base_url="https://api.anthropic.com")

    async def run():
        # Many tool results: the count that used to start clearing them.
        messages = [ToolResultMessage(tool_call_id=f"t{i}", tool_name="read",
                                      content=[TextContent(text="x")], timestamp=0) for i in range(80)]
        return [event async for event in anthropic.stream_simple(model, Context(messages=messages), options)]

    asyncio.run(run())
    return params


@pytest.mark.parametrize("model_id", ["claude-opus-4-6[1m]", "claude-opus-4-6"])
def test_no_request_sends_context_management(monkeypatch, model_id):
    params = _sent(monkeypatch, model_id, SimpleStreamOptions(api_key="test"))
    assert "context_management" not in params
    assert "context_management" not in params
    assert not hasattr(SimpleStreamOptions(), "cache_edits")


@pytest.mark.parametrize("model_id, accepted", [
    ("claude-opus-4-6", True), ("claude-opus-4-8", True), ("claude-sonnet-4-6[1m]", True),
    ("claude-opus-5", True), ("claude-sonnet-5-6", True), ("claude-fable-5-2", True),
    ("claude-mythos-5", True), ("claude-mythos-preview", True), ("claude-haiku-5-5", True),
    ("claude-opus-4-5-20251101", False), ("claude-sonnet-4-5", False), ("claude-haiku-4-5-20251001", False),
    ("claude-opus-4-1", False), ("claude-opus-4-20250514", False), ("claude-haiku-5", False),
    ("claude-unlisted", False),
])
def test_a_requested_server_compaction_goes_only_to_models_that_accept_it(monkeypatch, model_id, accepted):
    """The Messages API answers the edit with HTTP 400 on every other model."""
    monkeypatch.delenv("OPENPROGRAM_ANTHROPIC_SERVER_COMPACT", raising=False)
    params = _sent(monkeypatch, model_id, SimpleStreamOptions(api_key="test", server_compaction=True))
    assert ("context_management" in params) is accepted
