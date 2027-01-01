"""Pure unit tests for streaming inline <think>...</think> / <thought>...</thought> parsing."""
from __future__ import annotations

from openprogram.models.providers.streams.think_tag_stream import InlineThinkStreamParser


def _drain(chunks: list[str]) -> tuple[str, str]:
    parser = InlineThinkStreamParser()
    thinking: list[str] = []
    text: list[str] = []
    for chunk in chunks:
        for kind, piece in parser.feed(chunk):
            (thinking if kind == "thinking" else text).append(piece)
    for kind, piece in parser.flush():
        (thinking if kind == "thinking" else text).append(piece)
    return "".join(thinking), "".join(text)


def test_single_chunk_and_char_by_char_think_tag():
    full = "<think>step 1\nstep 2</think>\n\nFinal answer."
    for chunks in ([full], list(full), ["<th", "ink>step ", "1\nstep 2</th", "ink>\n\nFinal ", "answer."]):
        thinking, text = _drain(chunks)
        assert thinking == "step 1\nstep 2"
        assert text == "Final answer."


def test_thought_tag_and_case_insensitivity():
    thinking, text = _drain(["  \n<THOUGHT>", "reasoning here", "</THOUGHT>\nDone."])
    assert thinking == "reasoning here"
    assert text == "Done."


def test_leading_whitespace_without_think_is_preserved():
    thinking, text = _drain(["  ", "hello world"])
    assert thinking == ""
    assert text == "  hello world"


def test_think_tag_inside_code_block_or_prose_is_never_misparsed():
    raw = "Here is an example:\n```xml\n<think>literal tag</think>\n```\nDone."
    thinking, text = _drain([raw[:12], raw[12:30], raw[30:]])
    assert thinking == ""
    assert text == raw


def test_think_tag_in_code_after_real_thinking_block_stays_text():
    raw = "<think>private plan</think>\nUse `<think>x</think>` literally."
    thinking, text = _drain(list(raw))
    assert thinking == "private plan"
    assert text == "Use `<think>x</think>` literally."


def test_unclosed_think_tag_flushes_cleanly_on_abort_or_eof():
    thinking, text = _drain(["<think>still thinking", " when cut off"])
    assert thinking == "still thinking when cut off"
    assert text == ""


def test_disable_forces_passthrough_when_structured_reasoning_present():
    parser = InlineThinkStreamParser()
    parser.disable()
    out = parser.feed("<think>literal</think>") + parser.flush()
    assert out == [("text", "<think>literal</think>")]
