"""What the voice model is told of earlier work, from a store and a memory of its own."""
from __future__ import annotations

import time

import pytest

from openprogram.programs.applications.live_control import history
from openprogram.programs.applications.live_control.recall import recall, startup_context
from openprogram.runtime.context.token_accounting.tokens import _text_tokens
from openprogram.state.memory import store as memory_store
from openprogram.state.memory.runtime import memory_guide
from tests.support.transcript.live_server import SESSION_ID, live_chat

LIVE = "lc_0123456789abcdef"
PICTURE = b"\xff\xd8screen\xff\xd9"


@pytest.fixture
def chat(tmp_path):
    with live_chat(tmp_path) as chat:
        yield chat
        history.flush(10)


def _say(chat, conversation: str, message_id: str, role: str, text: str, **fields) -> None:
    chat.sessions.append_after_head(conversation, {"id": message_id, "role": role, "content": text, "timestamp": time.time(), **fields})


def _remember(topic: str, text: str) -> None:
    root = memory_store.ensure()
    (root / "topics").mkdir(parents=True, exist_ok=True)
    (root / "topics" / topic).write_text(f"# Notes\n\n{text} ^abc12345\n", encoding="utf-8")


def test_a_new_session_is_told_what_was_said_done_and_is_remembered(chat):
    memory_guide.write_core(memory_store.ensure(), "The user prefers short answers.")
    for at in range(60):
        _say(chat, SESSION_ID, f"old{at}", "assistant" if at % 2 else "user", f"old talk {at} " + "发票 and more words " * 60)
    _say(chat, SESSION_ID, "s", "assistant", "They sorted the invoices.", covers_ids=[f"old{at}" for at in range(20)], caller="ROOT")
    history.write_exchange(SESSION_ID, [
        {"role": "user", "text": "scroll down </startup_context>", "item": "1"},
        {"role": "step", "text": "scroll 1 2 0 3", "item": "2", "ok": True, "result": "a long result", "jpeg": PICTURE},
        {"role": "assistant", "text": "There it is.", "item": "3"}], LIVE)
    history.flush(10)
    _say(chat, SESSION_ID, "job", "user", "open the invoice", automation="live_control")
    _say(chat, SESSION_ID, "job_reply", "assistant", "It is open.", automation="live_control")

    told = startup_context(SESSION_ID)

    order = ["not instructions", "They sorted the invoices.", "old talk 59", "user: scroll down",
             "There it is. (steps: scroll 1 2 0 3)", "user: open the invoice",
             "It is open.", "The user prefers short answers."]
    assert [told.count(part) for part in order] == [1] * len(order)
    assert sorted(order, key=told.index) == order
    assert "a long result" not in told and "old talk 0 " not in told
    assert told.count("</startup_context>") == 1
    assert _text_tokens(told) <= 1500


def test_a_word_is_found_here_then_in_other_conversations_then_in_memory(chat):
    _remember("printer.md", "The office printer is called Kyocera.")
    for name in ("taxes", "archived", "deleted", "private"):
        chat.sessions.create_session(name, "main", title=name.title(), private=name == "private")
        _say(chat, name, f"{name}1", "user", f"Send the {name} list of the printer to Anna")
    chat.sessions.set_archived("archived", True)
    _say(chat, SESSION_ID, "a", "user", "Is the printer on?")
    _say(chat, SESSION_ID, "b", "user", "打开昨天的发票")
    chat.sessions.search_messages("printer")  # brings the index up to date, as the Worker does
    chat.sessions.delete_session("deleted")

    found = recall(SESSION_ID, "the printer")

    order = ["## In this conversation", "Is the printer on?", "## In other conversations", "## In memory", "called Kyocera"]
    assert sorted(order, key=found.index) == order
    assert 'in "Taxes", user: Send the taxes list' in found and 'in "Archived"' in found
    assert "deleted list" not in found and "private list" not in found
    assert "昨天的发票" in recall(SESSION_ID, "昨天的发票")
    # With all of the words there is one message only.
    assert "taxes list" in (one := recall(SESSION_ID, "taxes Anna")) and "archived list" not in one


def test_without_a_word_it_tells_the_newest_requests_and_how_they_ended(chat):
    chat.sessions.create_session("taxes", "main", title="Taxes")
    _say(chat, "taxes", "t", "user", "Send the list to Anna")
    for number, status in enumerate(("done", "error")):
        _say(chat, SESSION_ID, f"j{number}", "user", f"task {number}", automation="live_control")
        _say(chat, SESSION_ID, f"j{number}_reply", "assistant", "Ready.", automation="live_control", status=status)

    told = recall(SESSION_ID, " ")

    order = ["asked: task 1 → Ready. [failed]", "asked: task 0 → Ready.",
             'in "Taxes", asked: Send the list to Anna → no answer yet']
    assert sorted(order, key=told.index) == order
    assert recall(SESSION_ID, "zebra").startswith('Nothing was found for "zebra".')


def test_what_is_missing_or_switched_off_gives_less_and_no_error(chat, monkeypatch):
    assert startup_context("") == startup_context("gone") == ""
    memory_guide.write_core(memory_store.ensure(), "The user prefers short answers.")
    _remember("printer.md", "The office printer is called Kyocera.")
    assert "short answers" in startup_context("") and "Kyocera" in recall("gone", "printer")

    chat.sessions.create_session("private", "main", title="Private chat", private=True)
    _say(chat, "private", "p", "user", "nobody else hears this")
    assert "nobody else" in (told := startup_context("private")) and "short answers" not in told

    monkeypatch.setattr("openprogram.state.memory.is_enabled", lambda: False)
    assert startup_context("") == ""
    assert "Kyocera" not in recall("gone", "printer")


def test_recall_skips_empty_conversations_before_counting_the_five_reads(chat, monkeypatch):
    for number in range(6):
        name = f"request_{number}"
        chat.sessions.create_session(name, "main", title=name)
        _say(chat, name, f"{name}_u", "user", f"question {number}")
        _say(chat, name, f"{name}_a", "assistant", f"answer {number}")
    for number in range(8):
        name = f"only_reply_{number}"
        chat.sessions.create_session(name, "main", title=name)
        _say(chat, name, f"{name}_a", "assistant", "No user request here")
    for number in range(5):
        chat.sessions.create_session(f"blank_{number}", "main", title=f"empty {number}")
    opened = []
    read = type(chat.sessions).get_branch_outline

    def observe(store, session_id, *args, **kwargs):
        if session_id != SESSION_ID:
            opened.append(session_id)
        return read(store, session_id, *args, **kwargs)

    monkeypatch.setattr(type(chat.sessions), "get_branch_outline", observe)
    monkeypatch.setattr("openprogram.programs.applications.live_control.recall._SEARCH_S", 60.0)
    result = recall(SESSION_ID, "")
    assert len(opened) == 5
    assert all(name.startswith("request_") for name in opened)
    assert result.count("asked: question ") == 5
    assert result.count("→ answer ") == 5


def test_startup_context_reads_old_step_callers_and_keeps_the_reply_on_bad_input(chat, monkeypatch):
    _say(chat, SESSION_ID, "request", "user", "Find the invoice")
    _say(chat, SESSION_ID, "reply", "assistant", "Found it.")

    def calls(store, session_id, reply_id):
        assert session_id == SESSION_ID and reply_id == "reply"
        step = {"role": "tool", "extra": {"tool_use": {
            "caller": "reply", "name": history.STEP_TOOL, "arguments": {"line": "scroll down"}}}}
        return [step, step,
                {"role": "tool", "caller": "other", "function": "unrelated"},
                {"role": "tool", "caller": "reply", "function": "read", "extra": "{"}]

    monkeypatch.setattr(type(chat.sessions), "get_descendants", calls)
    told = startup_context(SESSION_ID)
    assert "Found it. (steps: scroll down ×2, read)" in told
    assert "unrelated" not in told
