"""A chat is answered in the language its messages are written in."""
from __future__ import annotations

import pytest

from openprogram.host._platform import language
from openprogram.host._platform.language import speaking
from openprogram.interfaces.channels.inbound import _language, _limits, _question_bridge, _question_commands, _room

HERE = ("telegram", "a1", "701")


@pytest.fixture(autouse=True)
def nothing_stored(monkeypatch):
    monkeypatch.setattr(_language, "_of_conversation", lambda *_chat: "")


def test_the_language_of_the_messages_holds_for_the_commands_after_them(monkeypatch) -> None:
    monkeypatch.setenv("OPENPROGRAM_LANG", "en")
    assert _language.hear(*HERE, "/stop", command=True) == "en", "nothing said yet: the user's own setting"
    assert _language.hear(*HERE, "把报告发给我") == "zh"
    assert _language.hear(*HERE, "/research report pdf", command=True) == "zh"
    assert _language.hear(*HERE, "ok") == "zh", "one English word is no change of language"
    assert _language.hear(*HERE, "https://example.org/some/long/path-of-words `pip install x`") == "zh"
    assert _language.of_chat(*HERE) == "zh"
    assert _language.hear(*HERE, "please answer in English from now on") == "en"
    assert _language.hear(*HERE, "/research 量子计算的现状", command=True) == "zh"
    assert _language.hear("telegram", "a1", "702", "/help", command=True) == "en", "each chat has its own"


def test_after_a_restart_it_is_read_from_the_conversation(monkeypatch) -> None:
    monkeypatch.setenv("OPENPROGRAM_LANG", "en")
    monkeypatch.setattr(_language, "_of_conversation", lambda *_chat: "zh")
    assert _language.hear(*HERE, "/stop", command=True) == "zh"


def test_the_chats_kept_in_memory_are_bounded(monkeypatch) -> None:
    monkeypatch.setattr(_language, "MOST", 3)
    for number in range(10):
        _language.hear("telegram", "a1", str(number), "你好，在吗")
    assert [chat[2] for chat in _language._known] == ["7", "8", "9"]


@pytest.mark.parametrize("question", [
    {"kind": "approval", "prompt": "Run edit?", "prompt_zh": "允许执行 edit？", "reason": "Asked first.", "reason_zh": "需要先询问。",
     "options": ["Allow", "Deny"], "options_zh": ["允许", "拒绝"], "allow_custom": False},
    {"kind": "form", "schema": {"name": {"title": "Name"}}},
    {"kind": "secure_input", "secure_form": {"address": "https://example.org"}},
    {"kind": "ask_many", "questions": [{"prompt": "A?", "options": ["x"], "multi": True}, {"prompt": "B?"}]},
    {"kind": "ask"},
])
def test_a_question_comes_whole_in_one_language(question) -> None:
    def rendered(code: str) -> str:
        with speaking(code):
            return _question_bridge._render_question({"id": "q1", "prompt": "P?", **question})

    assert language.of_text(rendered("zh")) == "zh"
    assert not language._HAN.search(rendered("en")), rendered("en")
    assert question.get("reason", "\0") not in rendered("zh")


def test_help_and_receipts_have_both_languages() -> None:
    texts = [_room.help_text, _limits.usage, _limits.nothing_to_continue, _question_commands.not_yours_reply,
             lambda: _limits.limit_line({"state": "cancelled", "resets_at": 90_000.0}, now=1_000.0),
             lambda: _limits.limit_line({"state": "waiting", "continues_at": 9_000.0}, now=1_000.0)]
    for text in texts:
        with speaking("en"):
            assert not language._HAN.search(text())
        with speaking("zh"):
            assert language._HAN.search(text())
    with speaking("en"):
        assert all(name in _room.help_text() for name in _room.COMMANDS)
