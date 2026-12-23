"""A summary never forks a request that history was left out of.

A request over the window is fitted for that send only: older steps leave it
behind a note, or a short checkpoint stands in for them. Forked, it would
write a summary of turns it does not show, and the user's instructions in
them would be gone from every later request.
"""
from __future__ import annotations

import asyncio
import pytest

from openprogram.models.providers.types import (
    AssistantMessage, CompactionContent, EventDone, Model, TextContent, UserMessage,
)
from openprogram.runtime.agent.loop import agent_loop
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
from openprogram.runtime.context.compaction import fork
from openprogram.runtime.context.compaction.request import RequestCompactor

MODEL = Model(id="m", name="m", api="openai-responses", provider="openai",
              base_url="https://example.invalid", context_window=40_000, max_tokens=4_000)

RULE = "Never touch the billing table."


class _Turn:
    """The ``compact_turn`` of a turn that compacts nothing."""

    anchor_id, branch_id = "u9", "main"

    async def __call__(self, _messages, _trigger):
        return None


@pytest.fixture(autouse=True)
def _nothing_remembered():
    fork.forget()
    yield
    fork.forget()


def _answer(text, *extra):
    return AssistantMessage(content=[*extra, TextContent(text=text)], api=MODEL.api,
                            provider=MODEL.provider, model=MODEL.id, timestamp=0)


def _remembered(history, monkeypatch):
    """The turns whose request can be forked after ``history``, and whether
    the user's first message was in what was sent."""
    sent = []

    async def no_checkpoint(*_args, **_kwargs):
        return None

    async def stream(_model, context, _options):
        sent.append(context.messages)
        yield EventDone(reason="stop", message=_answer("done"))

    monkeypatch.setattr(RequestCompactor, "_summarized", no_checkpoint)

    async def run():
        await agent_loop(
            [UserMessage(content="go on", timestamp=0)],
            AgentContext(messages=history, tools=[], memory_prefetch=""),
            AgentLoopConfig(model=MODEL, session_id="c", max_tokens=512, convert_to_llm=lambda m: m,
                            compact_turn=_Turn()),
            stream_fn=stream).result()

    asyncio.run(run())
    said = [block if isinstance(block, str) else block.text for message in sent[0]
            for block in ([message.content] if isinstance(message.content, str) else message.content)
            if isinstance(block, str) or block.type == "text"]
    return [source.anchor_id for source in fork._requests.values()], RULE in said


def _history(words):
    history = [UserMessage(content=RULE, timestamp=0), _answer("understood")]
    for i in range(6):
        history += [UserMessage(content=f"request {i}", timestamp=0), _answer("finding " * words)]
    return history


def test_a_request_that_fits_is_kept_to_fork(monkeypatch):
    kept, rule_sent = _remembered(_history(200), monkeypatch)
    assert rule_sent and kept == ["u9"]


def test_a_request_whose_oldest_steps_were_left_out_is_not(monkeypatch):
    kept, rule_sent = _remembered(_history(8_000), monkeypatch)
    assert not rule_sent, "the request was not cut to fit"
    assert kept == []


def test_a_request_the_provider_compacted_is_not(monkeypatch):
    """The provider reads nothing before a compaction block."""
    history = [*_history(200), UserMessage(content="next", timestamp=0),
               _answer("ok", CompactionContent(content="the provider's summary"))]
    kept, _rule_sent = _remembered(history, monkeypatch)
    assert kept == []
