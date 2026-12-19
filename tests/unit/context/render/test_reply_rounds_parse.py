"""A reply's stored blocks are parsed for a render only when they can carry round marks."""
from __future__ import annotations

import json
from types import SimpleNamespace

from openprogram.runtime.context.session_dag import render


def _reply(extra) -> SimpleNamespace:
    return SimpleNamespace(metadata={"extra": extra})


def _blocks(first: dict) -> list[dict]:
    return [first, {"type": "tool", "tool": "read", "result": "x" * 1000}]


def test_a_reply_written_without_marks_is_not_parsed(monkeypatch):
    extra = json.dumps({"blocks": _blocks({"type": "text", "text": "hello"})})
    monkeypatch.setattr(json, "loads", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("parsed")))
    assert render._reply_rounds(_reply(extra)) is None


def test_a_reply_written_with_marks_reads_the_same_from_text_and_from_an_object():
    stored = {"blocks": _blocks({"type": "text", "text": "hello", "round_start": True})}
    for written in (json.dumps(stored), json.dumps(stored, ensure_ascii=False, separators=(",", ":")), stored):
        rounds = render._reply_rounds(_reply(written))
        assert rounds is not None and rounds == render._reply_rounds(_reply(stored))


def test_the_words_in_a_result_do_not_make_a_reply_marked():
    stored = {"blocks": [{"type": "text", "text": 'it says "round_start" here'}]}
    assert render._reply_rounds(_reply(json.dumps(stored))) is None
