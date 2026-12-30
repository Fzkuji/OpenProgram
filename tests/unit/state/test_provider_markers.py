"""Stripping OpenAI Private Use Area control markers from Python display text.

Raw stored ``part.text`` stays untouched so prompt-cache replay sends the exact
bytes the model emitted, while flat display surfaces (``reply_text``,
``stream_text``, stored ``content``, CLI/channel/ACP/OpenAI-compatible streams)
strip ``\\ue200...\\ue201`` envelopes outside fenced and inline code.
"""
from __future__ import annotations

import json

import pytest

from openprogram.models.providers.types import TextContent
from openprogram.state.messages.provider_markers import (
    ProviderMarkerStreamFilter,
    has_provider_markers,
    strip_provider_markers,
)
from openprogram.state.messages.reply_text import ReplyText, StreamText, opening_separator, reply_text, stream_text
from tests.support.request_bytes import assert_extends, install_bench, lookup_tool, reply


def test_strip_provider_markers_handles_envelopes_entities_and_code() -> None:
    assert has_provider_markers("plain text") is False
    assert has_provider_markers("cited\ue200cite\ue202turn1view0\ue201") is True

    # Real OpenAI multi-ref citation and visualize envelopes.
    cited = "论文被选为 Spotlight。\ue200cite\ue202turn842393view1\ue202turn415891search0\ue201"
    assert strip_provider_markers(cited) == "论文被选为 Spotlight。"

    viz = 'Result ready.\ue200visualize\ue202{"path":"/tmp/plot.png"}\ue201 Done.'
    assert strip_provider_markers(viz) == "Result ready. Done."

    # Entity envelopes unwrap to their display name.
    ent = 'Read \ue200entity\ue202["org","OpenAI","desc"]\ue201 docs.'
    assert strip_provider_markers(ent) == "Read OpenAI docs."
    assert strip_provider_markers("Bad \ue200entity\ue202{broken\ue201 end") == "Bad  end"

    # Stray PUA highlight/turn delimiters.
    assert strip_provider_markers("a\ue203b\ue204c\ue206d") == "abcd"

    # Incomplete trailing envelope during streaming.
    assert strip_provider_markers("hello\ue200cite\ue202turn1") == "hello"
    assert strip_provider_markers("hello\ue200cite\ue202turn1", strip_trailing_open=False) == "hello\ue200cite\ue202turn1"

    # Fenced code blocks and inline code spans remain untouched.
    fenced = "Before\ue200cite\ue202t1\ue201\n```python\ns = '\ue200cite\ue202t2\ue201'\n```\nAfter\ue200cite\ue202t3\ue201"
    assert strip_provider_markers(fenced) == "Before\n```python\ns = '\ue200cite\ue202t2\ue201'\n```\nAfter"

    tilded = "~~~\n\ue200cite\ue202keep\ue201\n~~~\nDrop\ue200cite\ue202x\ue201"
    assert strip_provider_markers(tilded) == "~~~\n\ue200cite\ue202keep\ue201\n~~~\nDrop"

    inline = "Use `\ue200cite\ue202keep\ue201` and ``a `\ue200cite\ue202keep2\ue201` b`` now\ue200cite\ue202drop\ue201."
    assert strip_provider_markers(inline) == "Use `\ue200cite\ue202keep\ue201` and ``a `\ue200cite\ue202keep2\ue201` b`` now."

    # An unmatched backtick does not suppress stripping.
    assert strip_provider_markers("unmatched ` tick \ue200cite\ue202drop\ue201.") == "unmatched ` tick ."


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 7, 19])
def test_stream_filter_matches_batch_stripping_for_every_split(chunk_size: int) -> None:
    sample = (
        "Alpha\ue200cite\ue202turn1view0\ue202turn2search3\ue201 beta "
        '\ue200entity\ue202["org","OpenProgram"]\ue201.\n'
        "```js\nconst raw = '\ue200cite\ue202kept\ue201';\n```\n"
        "Inline `\ue200cite\ue202kept_inline\ue201` and outer\ue200cite\ue202drop\ue201\n"
        "Double ``a `\ue200cite\ue202kept_double\ue201` b`` then\ue200cite\ue202drop2\ue201\n"
        "Unclosed ` tick \ue200cite\ue202also_drop\ue201\n"
        "Tail\ue200cite\ue202unfinished"
    )
    filt = ProviderMarkerStreamFilter()
    out = [filt.feed(sample[i:i + chunk_size]) for i in range(0, len(sample), chunk_size)]
    out.append(filt.flush())
    assert "".join(out) == strip_provider_markers(sample, strip_trailing_open=True)


def test_stream_filter_emits_normal_prose_immediately_and_resets_on_restart() -> None:
    filt = ProviderMarkerStreamFilter()
    assert filt.feed("Hello ") == "Hello "
    assert filt.feed("world") == "world"
    assert filt.feed("!\ue200cite\ue202turn") == "!"
    filt.reset()
    assert filt.feed("Fresh start") == "Fresh start"
    assert filt.flush() == ""


def test_reply_text_strips_pua_markers_and_preserves_passage_rules() -> None:
    tool = {"type": "tool", "tool": "web_search", "tool_call_id": "t1"}

    # Complete marker inside a block, and marker split across adjacent text blocks.
    assert reply_text([
        {"type": "text", "text": "Part one.\ue200cite\ue202turn1\ue201"},
        tool,
        {"type": "text", "text": "Part two\ue200cite"},
        {"type": "text", "text": "\ue202turn2\ue201."},
    ]) == "Part one.\n\nPart two."

    # Trailing space before cite marker means boundary already has whitespace.
    assert reply_text([
        {"type": "text", "text": "Check this. \ue200cite\ue202turn1\ue201"},
        tool,
        {"type": "text", "text": "Next."},
    ]) == "Check this. Next."

    # Marker-only first block does not leave a leading blank line.
    assert reply_text([
        {"type": "text", "text": "\ue200cite\ue202turn1\ue201"},
        tool,
        {"type": "text", "text": "Visible."},
    ]) == "Visible."

    # Unshown runtime notes do not split passages.
    assert reply_text([
        {"type": "text", "text": "One"},
        {"type": "note", "text": "Note from the runtime"},
        {"type": "text", "text": "Two"},
    ]) == "OneTwo"

    # opening_separator uses stripped visible boundary text.
    blocks = [{"type": "text", "text": "One. \ue200cite\ue202t1\ue201"}, tool, {"type": "text", "text": ""}]
    assert opening_separator(blocks, 2, "Two") == ""

    # ReplyText.add returns incremental cleaned additions.
    rt = ReplyText()
    assert rt.add({"type": "text", "text": "See "}) == "See "
    assert rt.add({"type": "text", "text": "\ue200entity\ue202[\"org\",\"Acme\"]\ue201"}) == "Acme"
    assert rt.add(tool) == ""
    assert rt.add({"type": "text", "text": "Done.\ue200cite\ue202t1\ue201"}) == "\n\nDone."
    assert rt.text == "See Acme\n\nDone."

    # stream_text strips complete markers statelessly and split markers with a filter.
    assert stream_text({"type": "text", "text": "Hi\ue200cite\ue202t1\ue201!", "separator": "\n\n"}) == "\n\nHi!"
    sf = ProviderMarkerStreamFilter()
    assert stream_text({"type": "text", "text": "Hi\ue200cite", "separator": "\n\n"}, marker_filter=sf) == "\n\nHi"
    assert stream_text({"type": "text", "text": "\ue202t1\ue201!"}, marker_filter=sf) == "!"

    # StreamText coordinates deltas, tool/retry flushes, and restart resets.
    st = StreamText()
    assert st.event({"type": "text", "text": "Hello\ue200cite"}) == "Hello"
    assert st.event({"type": "text", "text": "\ue202t1\ue201 world\ue200cite\ue202unclosed"}) == " world"
    assert st.event({"type": "tool_use", "tool": "read"}) == ""
    assert st.event({"type": "text", "text": "Again\ue200cite", "separator": "\n\n"}) == "\n\nAgain"
    assert st.event({"type": "retry", "restart": True}) == ""
    assert st.event({"type": "text", "text": "Fresh"}) == "Fresh"
    assert st.flush() == ""


def test_pua_markers_are_cleaned_in_display_text_while_prompt_cache_keeps_raw_bytes(
    monkeypatch, tmp_path,
) -> None:
    """Display surfaces (TurnResult.final_text, stored content, reloaded content)
    strip OpenAI PUA markers, while stored part.text and Turn 2's replayed
    request keep the exact raw bytes so the provider's prompt cache extends.
    User-typed literal PUA text is never altered."""
    from openprogram.runtime.context.session_database import SessionDB

    bench = install_bench(monkeypatch, tmp_path, "codex", [lookup_tool()])
    raw_reply = "论文被选为 Spotlight。\ue200cite\ue202turn842393view1\ue202turn415891search0\ue201"
    user_literal = "Explain \ue200cite\ue202user_literal\ue201 please"

    first = bench.turn(user_literal, reply(bench.model, TextContent(text=raw_reply)))
    assert first.final_text == "论文被选为 Spotlight。"

    stored = bench.db.get_messages("c1")
    user_row = next(m for m in stored if m["role"] == "user")
    assistant_row = next(m for m in stored if m["role"] == "assistant")
    assert user_row["content"] == user_literal
    assert assistant_row["content"] == "论文被选为 Spotlight。"
    assert "\ue200" not in assistant_row["content"]

    reloaded = SessionDB(tmp_path / "sessions-git").get_messages("c1")
    assert next(m for m in reloaded if m["role"] == "user")["content"] == user_literal
    assert next(m for m in reloaded if m["role"] == "assistant")["content"] == "论文被选为 Spotlight。"

    # Turn 2 replays Turn 1's raw text byte-for-byte for KV prompt-cache hit.
    bench.turn("next", reply(bench.model, TextContent(text="ok")))
    assert_extends(bench.history(0), bench.history(1))
    assert any(raw_reply in item or raw_reply in json.dumps(item) for item in bench.history(1))
    assert any(user_literal in item or user_literal in json.dumps(item) for item in bench.history(1))
