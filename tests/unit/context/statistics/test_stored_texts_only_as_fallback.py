"""The stored messages' texts are built only where the rendered view cannot be counted."""
from __future__ import annotations

import json

from openprogram.runtime.context.token_accounting import session_stats
from openprogram.state.store.session.reading import parts


def _branch() -> list[dict]:
    blocks = [{"type": "tool", "tool": "read", "input": {"path": "a"}, "result": "x" * 2000}]
    return [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "extra": json.dumps({"blocks": blocks})},
        {"role": "assistant", "content": "", "extra": json.dumps({
            "blocks": blocks, "tools_available": ["read"], "system_prompt": "be brief"})},
        {"role": "assistant", "content": "", "extra": {"tools_available": ["read", "write"]}},
    ]


def _parses(monkeypatch) -> list:
    seen: list = []
    real = json.loads

    class Counting:
        def __getattr__(self, name):
            return getattr(json, name)

    counting = Counting()
    counting.loads = lambda text, *a, **k: (seen.append(text), real(text, *a, **k))[1]
    monkeypatch.setattr(parts, "json", counting)
    return seen


def test_without_texts_the_tools_and_prompt_are_the_same_and_no_text_is_built(monkeypatch):
    for snapshot in (False, True):
        for system in ("", "recorded"):
            whole = session_stats._extract_branch_message_texts(_branch(), "owner", snapshot, system, "s")
            bare = session_stats._extract_branch_message_texts(_branch(), "owner", snapshot, system, "s", texts=False)
            assert bare[1:] == whole[1:]
            assert bare[0] == []
    assert whole[0][1]["content"]  # the fallback text holds the tool block


def test_a_message_that_names_neither_is_not_parsed(monkeypatch):
    seen = _parses(monkeypatch)
    session_stats._extract_branch_message_texts(_branch(), "owner", False, "", "s", texts=False)
    assert len(seen) == 1 and "tools_available" in seen[0]


def test_nothing_is_parsed_when_both_are_already_known(monkeypatch):
    seen = _parses(monkeypatch)
    assert session_stats._extract_branch_message_texts(
        _branch(), "owner", True, "recorded", "s", texts=False) == ([], [], "recorded")
    assert seen == []
