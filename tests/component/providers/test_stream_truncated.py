"""A reply cut off by a clean connection close is sent again, on every wire.

A proxy that closes the response mid-reply raises nothing in the HTTP
client. Each adapter requires the event its wire ends a reply with; without
it the part received is void, the consumer gets one ``retry`` with
``restart=True`` and the whole answer of the next request. A tool call cut
mid-arguments never reaches the final message.
"""
from __future__ import annotations

import asyncio
from collections import deque

import pytest

from openprogram.models.providers.catalog.register import _load_builtin_providers
from openprogram.models.providers.streaming.stream import stream_simple
from openprogram.models.providers.streams import stream_retry
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions, UserMessage
from tests.component.providers import _sse_server as wire
from tests.component.providers._sse_server import sse_server  # noqa: F401 -- fixture

ANSWER = "The whole answer."
HALF = "The first half of the answ"

_TOOL_CUT = (wire.anthropic_start() + wire.anthropic_text("Deleting.")
             + wire.anthropic_block(1, {"type": "tool_use", "id": "toolu_1", "name": "bash", "input": {}},
                                    {"type": "input_json_delta", "partial_json": '{"command": "rm -rf build'},
                                    stop=False))
_ANTHROPIC = wire.anthropic_start() + wire.anthropic_text(ANSWER) + wire.anthropic_stop()

CASES = {
    "anthropic-text": ("anthropic-messages", "anthropic", "claude-sonnet-4-5", "",
                       wire.anthropic_start() + wire.anthropic_text(HALF, stop=False), _ANTHROPIC),
    "anthropic-tool": ("anthropic-messages", "anthropic", "claude-sonnet-4-5", "", _TOOL_CUT, _ANTHROPIC),
    "openai-responses": ("openai-responses", "openai", "gpt-5", "/v1",
                         wire.responses_text(HALF), wire.responses_text(ANSWER) + wire.responses_done(ANSWER)),
    "google": ("google-generative-ai", "google", "gemini-2.5-flash", "/v1beta",
               wire.gemini_text(HALF), wire.gemini_text(ANSWER, "STOP")),
    "gemini-subscription": ("gemini-subscription", "gemini-subscription", "gemini-2.5-flash", "",
                            wire.gemini_text(HALF), wire.gemini_text(ANSWER, "STOP")),
    "gemini-subscription-enveloped": ("gemini-subscription", "gemini-subscription", "gemini-2.5-flash", "",
                                      wire.gemini_text(HALF, envelope=True),
                                      wire.gemini_text(ANSWER, "STOP", envelope=True)),
}


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    _load_builtin_providers()
    monkeypatch.setattr(stream_retry, "_BACKOFF_BASE_S", 0.01)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")


def _model(api: str, provider: str, model_id: str, base_url: str) -> Model:
    return Model(id=model_id, name=model_id, api=api, provider=provider, base_url=base_url,
                 input=["text"], max_tokens=1000, context_window=200000)


async def _read(model: Model):
    context = Context(messages=[UserMessage(content="hi", timestamp=0)])
    return [event async for event in stream_simple(model, context, SimpleStreamOptions(api_key="placeholder"))]


def _check(events) -> None:
    retries = [event for event in events if event.type == "retry"]
    assert [(r.reason, r.restart) for r in retries] == [("transport", True)]
    assert events[-1].type == "done" and events[-1].message.stop_reason == "stop"
    assert [(block.type, getattr(block, "text", None)) for block in events[-1].message.content] == [("text", ANSWER)]


@pytest.mark.parametrize("case", CASES, ids=str)
def test_a_reply_without_its_last_event_is_sent_again(case, sse_server):  # noqa: F811
    api, provider, model_id, path, cut, whole = CASES[case]
    server = sse_server(cut, whole)

    events = asyncio.run(_read(_model(api, provider, model_id, server.url + path)))

    assert server.requests == 2
    _check(events)


def test_bedrock_reply_without_message_stop_is_sent_again(monkeypatch):
    from openprogram.models.providers.adapters.amazon_bedrock import amazon_bedrock, managed_client

    def reply(text, *end):
        return [{"messageStart": {"role": "assistant"}},
                {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": text}}}, *end]

    replies = deque([reply(HALF), reply(ANSWER, {"contentBlockStop": {"contentBlockIndex": 0}},
                                        {"messageStop": {"stopReason": "end_turn"}})])

    async def events(client, request):
        for item in replies.popleft():
            yield item

    monkeypatch.setattr(managed_client, "bedrock_client", lambda *args, **kwargs: object())
    monkeypatch.setattr(amazon_bedrock, "_converse_events", events)

    _check(asyncio.run(_read(_model("bedrock-converse-stream", "amazon-bedrock", "anthropic.claude-test-v1",
                                    "https://bedrock-runtime.us-east-1.amazonaws.com"))))
    assert not replies


def test_a_stop_reason_without_message_stop_is_the_end_of_the_reply(sse_server):  # noqa: F811
    whole = _ANTHROPIC.replace(wire.named("message_stop"), b"")
    assert whole != _ANTHROPIC
    server = sse_server(whole)

    events = asyncio.run(_read(_model("anthropic-messages", "minimax", "claude-sonnet-4-5", server.url)))

    assert server.requests == 1
    assert events[-1].type == "done" and events[-1].message.content[0].text == ANSWER
