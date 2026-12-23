"""A turn the Messages API pauses is resumed as one reply.

``pause_turn`` ends a response in the middle of the API's own tool calls. The
request is sent again with that response's content, unchanged, as its last
message, until the turn ends or the bound on continuations is reached.
"""
from __future__ import annotations

import asyncio

import pytest

from openprogram.models.providers.adapters.anthropic import anthropic
from openprogram.models.providers.catalog.register import _load_builtin_providers
from openprogram.models.providers.streaming import budget
from openprogram.models.providers.streaming.stream import stream_simple
from openprogram.models.providers.streams import stream_retry
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions, UserMessage
from tests.component.providers import _sse_server as wire
from tests.component.providers._sse_server import sse_server  # noqa: F401 -- fixture

SEARCH = {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {}}
FOUND = {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": [
    {"type": "web_search_result", "url": "https://example.com/a", "title": "A", "encrypted_content": "xyz"}]}
PAUSED = (
    wire.anthropic_start()
    + wire.anthropic_block(0, {"type": "thinking", "thinking": "", "signature": ""},
                           {"type": "thinking_delta", "thinking": "Search first."},
                           {"type": "signature_delta", "signature": "sig-1"})
    + wire.anthropic_text("Searching.", 1)
    + wire.anthropic_block(2, SEARCH, {"type": "input_json_delta", "partial_json": '{"query": "a"}'})
    + wire.anthropic_stop("pause_turn"))
ANSWERED = (
    wire.anthropic_start() + wire.anthropic_block(0, FOUND)
    + wire.anthropic_text("The answer.", 1) + wire.anthropic_stop())


@pytest.fixture(autouse=True)
def _adapters(monkeypatch):
    _load_builtin_providers()
    monkeypatch.setattr(stream_retry, "_BACKOFF_BASE_S", 0.01)


def _send(server, **options) -> list:
    model = Model(id="claude-sonnet-4-5", name="x", api="anthropic-messages", provider="anthropic",
                  base_url=server.url, input=["text"], max_tokens=1000, context_window=200000)

    async def go():
        return [event async for event in stream_simple(
            model, Context(messages=[UserMessage(content="hi", timestamp=0)]),
            SimpleStreamOptions(api_key="k", web_search=True, **options))]

    return asyncio.run(go())


def test_a_paused_turn_goes_on_as_the_same_reply(sse_server):  # noqa: F811
    server = sse_server(PAUSED, ANSWERED)
    events = _send(server)
    first, second = server.bodies
    assert second["messages"] == [*first["messages"], {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "Search first.", "signature": "sig-1"},
        {"type": "text", "text": "Searching."},
        {**SEARCH, "input": {"query": "a"}},
    ]}]
    assert {**second, "messages": None} == {**first, "messages": None}

    assert [event.type for event in events].count("start") == 1 and events[-1].type == "done"
    reply = events[-1].message
    assert reply.stop_reason == "stop"
    assert [block.type for block in reply.content] == ["thinking", "text", "serverToolUse", "text"]
    search = reply.content[2]
    assert (search.status, search.input, [r["url"] for r in search.results]) == (
        "completed", {"query": "a"}, ["https://example.com/a"])
    assert reply.content[3].text == "The answer."
    assert (reply.usage.input, reply.usage.output, reply.usage.total_tokens) == (20, 10, 30)


def test_other_server_tools_and_their_container_are_sent_back(sse_server):  # noqa: F811
    run = {"type": "server_tool_use", "id": "srvtoolu_2", "name": "bash_code_execution",
           "input": {"command": "ls"}}
    ran = {"type": "bash_code_execution_tool_result", "tool_use_id": "srvtoolu_2", "content": {
        "type": "bash_code_execution_result", "stdout": "a.py", "stderr": "", "return_code": 0, "content": []}}
    start = wire.named("message_start", message={
        "id": "m", "type": "message", "role": "assistant", "content": [], "model": "x", "stop_reason": None,
        "stop_sequence": None, "container": {"id": "container_1", "expires_at": "2030-01-01T00:00:00Z"},
        "usage": {"input_tokens": 10, "output_tokens": 1}})
    server = sse_server(
        start + wire.anthropic_block(0, run) + wire.anthropic_block(1, ran) + wire.anthropic_stop("pause_turn"),
        wire.anthropic_start() + wire.anthropic_text("Done.") + wire.anthropic_stop())
    assert _send(server)[-1].message.stop_reason == "stop"
    assert server.bodies[1]["messages"][-1]["content"] == [run, ran]
    assert server.bodies[1]["container"] == "container_1" and "container" not in server.bodies[0]


def test_a_turn_paused_without_end_stops_as_incomplete(sse_server):  # noqa: F811
    server = sse_server(PAUSED)
    reply = _send(server)[-1].message
    assert server.requests == 1 + anthropic.MAX_PAUSE_CONTINUATIONS
    assert reply.stop_reason == "length"
    assert reply.usage.input == 10 * server.requests


def test_a_governed_request_is_not_continued(sse_server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(budget, "provider_retry_attempts", lambda _default: 1)
    server = sse_server(PAUSED, ANSWERED)
    reply = _send(server)[-1].message
    assert server.requests == 1 and reply.stop_reason == "length"


def test_a_continuation_that_breaks_off_is_not_a_complete_reply(sse_server):  # noqa: F811
    broken = wire.anthropic_start() + wire.anthropic_text("The ans", stop=False)
    server = sse_server(PAUSED, broken, PAUSED, ANSWERED)
    # The API has begun the search, so the request is not sent a second time.
    with pytest.raises(stream_retry.ProviderStreamError, match="ended before message_stop") as failed:
        _send(server)
    assert server.requests == 2 and failed.value.replay_blocked
