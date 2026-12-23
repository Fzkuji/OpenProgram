"""One size for a request everywhere it is asked (``token_accounting.measure``)."""
from __future__ import annotations

import json
from types import SimpleNamespace

from openprogram.models.providers.types import (
    AssistantMessage, CompactionContent, ServerToolUse, TextContent, ThinkingContent, Usage,
)
from openprogram.runtime.context.token_accounting import measure
from openprogram.runtime.context.token_accounting.tokens import estimate_message_tokens


def _reply(*blocks, prompt=50_000, stop="stop", cache_write=0):
    return AssistantMessage(
        content=[TextContent(text="ok"), *blocks], api="openai-responses", provider="x",
        model="m", stop_reason=stop, timestamp=0,
        usage=Usage(input=prompt, cache_write=cache_write, output=10, tokens_reported=True))


def test_the_size_is_the_last_count_plus_the_change():
    anchor = measure.anchor_from(_reply(prompt=52_000), 50_000, 256_000)
    assert anchor is not None and anchor.offset == 2_000
    assert measure.request_size(60_000, anchor) == 62_000
    assert measure.request_size(60_000, None) == 60_000


def test_a_reply_that_ran_provider_tools_is_no_anchor():
    """xAI and OpenAI report a reply's search passes summed: 3 passes read
    as three times the prompt."""
    search = ServerToolUse(id="ws", name="web_search", input={})
    assert measure.anchor_from(_reply(search, prompt=150_000), 50_000, 256_000) is None


def test_implausible_or_failed_counts_are_no_anchor():
    assert measure.anchor_from(_reply(prompt=300_000), 280_000, 256_000) is None
    assert measure.anchor_from(_reply(prompt=200_000), 60_000, 256_000) is None
    assert measure.anchor_from(_reply(stop="error"), 50_000, 256_000) is None


def test_a_request_the_provider_compacted_is_no_anchor():
    """The count leaves out what the compaction block replaced; the estimate
    includes it. Used as an anchor, it halves the size of the next request."""
    block = CompactionContent(content="summary")
    reply = _reply(block, prompt=60_000)
    assert measure.anchor_from(reply, 760_841, 1_000_000) is None
    assert measure.holds_compaction([reply])
    assert not measure.holds_compaction([_reply(CompactionContent(content=""))])
    # The next step sends the block back: its request has no estimate to pair.
    assert measure.anchor_from(_reply(prompt=61_000), 0, 1_000_000) is None


def test_a_cache_write_is_part_of_the_prompt():
    anchor = measure.anchor_from(_reply(prompt=1_000, cache_write=40_000), 40_000, 200_000)
    assert anchor is not None and anchor.measured == 41_000


def test_a_budget_takes_the_anchor_in_its_history_slot():
    budget = SimpleNamespace(system_prompt=1_000, tools_schema=2_000, history=10_000)
    measure.apply(budget, measure.Anchor(measured=15_000, estimate=13_000))
    assert budget.history == 12_000


def test_reasoning_sent_back_is_counted():
    """A reasoning model's replies go back with their reasoning; an estimate
    without it read the history a fifth short."""
    plain = _reply()
    reasoning = _reply(ThinkingContent(thinking="step " * 200, thinking_signature="x" * 4_000))
    assert estimate_message_tokens(reasoning) - estimate_message_tokens(plain) >= 1_000


def test_a_responses_reasoning_item_counts_its_encrypted_payload_once():
    """The stored item repeats its summary, which the block's text already
    counts; only the encrypted payload is added."""
    import json
    summary = "推理摘要" * 300
    item = json.dumps({"type": "reasoning", "summary": [{"text": summary}],
                       "encrypted_content": "e" * 8_000})
    plain = _reply()
    reasoning = _reply(ThinkingContent(thinking=summary, thinking_signature=item))
    with_text_only = _reply(ThinkingContent(thinking=summary))
    assert (estimate_message_tokens(reasoning) - estimate_message_tokens(with_text_only)) == 2_000
    assert estimate_message_tokens(with_text_only) > estimate_message_tokens(plain)


def test_a_counted_call_is_not_written_out_again():
    """A step counts the whole history several times over."""
    written = []

    class Arguments(dict):
        def __repr__(self):
            written.append(1)
            return super().__repr__()

    arguments = Arguments(path="/a/counted-once.py", edits=[{"old": "x", "new": "y"}])
    message = {"role": "assistant", "content": [{"type": "toolCall", "name": "edit", "arguments": arguments}]}
    first = estimate_message_tokens(message)
    assert [estimate_message_tokens(message) for _ in range(5)] == [first] * 5
    assert len(written) == 1
    # Changed in place, deep inside: counted anew.
    arguments["edits"][0]["new"] = "word " * 400
    assert estimate_message_tokens(message) > first + 300


def test_a_counted_reasoning_item_is_not_parsed_again(monkeypatch):
    signature = json.dumps({"type": "reasoning", "id": "counted-once", "encrypted_content": "e" * 800})
    reply = _reply(ThinkingContent(thinking="", thinking_signature=signature))
    parsed, loads = [], json.loads
    monkeypatch.setattr(json, "loads", lambda text, *a, **k: parsed.append(1) or loads(text, *a, **k))
    assert len({estimate_message_tokens(reply) for _ in range(5)}) == 1
    assert len(parsed) == 1


def test_arguments_that_are_not_plain_data_are_still_counted():
    looped: dict = {"a": 1}
    looped["self"] = looped
    for arguments in ({"when": object()}, looped):
        assert estimate_message_tokens(
            {"role": "assistant", "content": [{"type": "toolCall", "name": "t", "arguments": arguments}]}) > 4


def test_a_history_already_counted_is_not_counted_again(monkeypatch):
    from openprogram.runtime.context.token_accounting import budget

    monkeypatch.setattr(budget, "estimate_history_tokens", lambda _messages: 1 / 0)
    allocation = budget.default_allocator.allocate(
        context_window=1_000, system_prompt="", history=[{"role": "user", "content": "hi"}], history_tokens=7)
    assert allocation.history == 7
