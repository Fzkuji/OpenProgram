"""Cutting a summary's source to the window takes a few counts, not a search
over its characters: every count encodes its prefix anew."""
from __future__ import annotations

import asyncio
import threading

import pytest

from openprogram.models.providers.types import AssistantMessage, Model, SimpleStreamOptions, TextContent
from openprogram.runtime.context.compaction import bounded_summary

MODEL = Model(id="m", name="m", api="openai-completions", provider="openai",
              base_url="https://example.invalid", context_window=20_000, max_tokens=4_000)


def _summarize(monkeypatch, text, *, signal=None, tokens=lambda text: len(text) // 4, on_count=None):
    """``(chunks sent, tokens of each, counts made before each)``."""
    chunks, sizes, counts = [], [], []
    made = 0

    def count(messages):
        nonlocal made
        made += 1
        if on_count is not None:
            on_count()
        return tokens(messages[0].content[0].text)

    async def reply(model, context, _options, **_kwargs):
        nonlocal made
        assert signal is None or not signal.is_set(), "a request was sent after the stop"
        prompt = context.messages[0].content[0].text
        chunks.append(prompt.split("<source>\n", 1)[1].rsplit("\n</source>", 1)[0])
        sizes.append(tokens(prompt))
        counts.append(made)
        made = 0
        return AssistantMessage(content=[TextContent(text="recap " * 50)], api=model.api,
                                provider=model.provider, model=model.id, timestamp=0)

    monkeypatch.setattr(bounded_summary, "estimate_history_tokens", count)
    monkeypatch.setattr(bounded_summary, "summary_reply", reply)
    asyncio.run(bounded_summary.summarize_text(
        text, MODEL, SimpleStreamOptions(signal=signal), instruction="Summarize.", max_tokens=2_000))
    return chunks, sizes, counts


def _numbered(characters):
    return "".join(f"{i:07d} " for i in range(characters // 8))


def test_a_source_that_fits_is_counted_at_most_twice(monkeypatch):
    source = _numbered(60_000)
    chunks, _sizes, counts = _summarize(monkeypatch, source)
    assert chunks == [source]
    assert counts[0] <= 2


@pytest.mark.parametrize("tokens", [
    lambda text: len(text) // 4,
    # Digits weigh eight times what the rest does, and stand in one half.
    lambda text: sum(1 for ch in text if ch.isdigit()) + len(text) // 8,
], ids=["even", "uneven"])
def test_a_long_source_is_cut_in_a_few_counts(monkeypatch, tokens):
    source = _numbered(200_000) + "word " * 40_000
    chunks, sizes, counts = _summarize(monkeypatch, source, tokens=tokens)
    assert "".join(chunks) == source
    assert max(counts) <= 4
    # The window less the reply, the margin and the instruction.
    limit = 20_000 - 2_000 - 1_000
    assert max(sizes) <= limit
    assert min(sizes[:-1]) >= limit // 2


def test_a_stop_during_the_counts_sends_nothing(monkeypatch):
    signal = threading.Event()
    with pytest.raises(asyncio.CancelledError):
        _summarize(monkeypatch, _numbered(400_000), signal=signal, on_count=signal.set)
