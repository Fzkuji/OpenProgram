"""What is said and done with Live Control is in the conversation: in its transcript and in what the next turn reads."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from openprogram.programs.applications.live_control import history
from openprogram.programs.applications.live_control.talk import Talk
from openprogram.runtime.execution import branch_holder
from tests.component.providers.scripted_provider import ScriptedText
from tests.support.transcript.live_server import SESSION_ID, live_chat

LIVE = "lc_0123456789abcdef"
ASKED = {"role": "user", "text": "scroll down", "item": "1"}
STEP = {"role": "step", "text": "scroll down 3", "item": "3-1", "ok": True, "result": "scrolled", "jpeg": b"\xff\xd8\xff\xe0screen\xff\xd9"}
BEGUN = {"role": "assistant", "text": "One moment.", "item": "2"}
ANSWER = {"role": "assistant", "text": "There it is.", "item": "4"}


@pytest.fixture
def chat(tmp_path):
    with live_chat(tmp_path) as chat:
        yield chat
        history.flush(10)


def _rows(chat) -> list[dict]:
    loaded = next(frame["data"] for frame in chat.read() if frame["type"] == "session_loaded")
    return [row for turn in loaded["turns"] for row in turn["rows"]]


def test_an_exchange_is_in_the_chat_and_in_what_the_next_turn_reads(chat):
    assert history.ensure_conversation(SESSION_ID, "scroll down", draft_id="draft") == SESSION_ID

    for _ in range(2):  # written once, however often it is given
        history.write_exchange(SESSION_ID, [ASKED, BEGUN, STEP, ANSWER], LIVE)
    history.write_exchange(SESSION_ID, [{**ASKED, "text": "thanks", "item": "5"}, {**ANSWER, "text": "Any time.", "item": "6"}], LIVE)
    history.flush(10)

    rows = _rows(chat)
    assert [(row["role"], row["content"], row["live_control"]) for row in rows] == [
        (role, text, {"session": LIVE}) for role, text in (
            ("user", "scroll down"), ("assistant", "One moment.\n\nThere it is."), ("user", "thanks"), ("assistant", "Any time."))]
    before, call, after = rows[1]["blocks"]
    assert (before["text"], after["text"]) == ("One moment.", "There it is.")
    assert (call["tool"], call["result"], call["state"]) == ("live_control", "scrolled", "done")

    chat.model.add(ScriptedText("I see."))
    with patch.object(chat.model, "stream_simple", wraps=chat.model.stream_simple) as request:
        chat.send("what did I ask?")
        chat.wait_finished()
    messages = request.call_args.args[1].messages
    assert [message.role for message in messages] == [
        "user", "assistant", "toolResult", "assistant", "user", "assistant", "user"]
    assert "scroll down" in messages[0].content[0].text
    assert messages[1].content[0].text == "One moment."
    assert [block.type for block in messages[2].content] == ["text", "image"]
    assert messages[3].content[0].text == "There it is."


def test_a_draft_becomes_the_chat_it_was_opened_as(chat):
    made = history.ensure_conversation("", "open my mail\nplease", draft_id="local_draft", project_id="a project that is gone")

    assert made == "local_draft" == history.ensure_conversation("", "again", draft_id="local_draft")
    assert chat.sessions.get_session_meta(made)["title"] == "open my mail"
    chat.sessions.update_session(made, archived=True)
    other = history.ensure_conversation(made, "open my mail", draft_id=made)
    assert other != made and chat.sessions.is_created(other)


def test_a_private_draft_becomes_a_private_chat(chat):
    made = history.ensure_conversation("", "open my mail", draft_id="local_private", private=True)
    meta = chat.sessions.get_session_meta(made)
    assert meta["private"] is True and meta["title"] == "Private chat"


def test_talk_waits_until_the_turn_that_runs_has_ended(chat):
    turn = branch_holder.take(SESSION_ID, owner="turn")
    try:
        history.write_exchange(SESSION_ID, [ASKED, ANSWER], LIVE)
        history.flush(0.1)
        assert _rows(chat) == []
        chat.sessions.append_after_head(SESSION_ID, {"id": "job", "role": "user", "content": "the job"})
        chat.sessions.append_after_head(SESSION_ID, {"id": "job_reply", "role": "assistant", "content": "the result"})
    finally:
        turn.release()
    history.flush(10)

    assert [row["content"] for row in _rows(chat)] == ["the job", "the result", "scroll down", "There it is."]


def test_a_message_that_is_stored_later_is_marked_too(chat):
    history.mark_spoken(SESSION_ID, "job", LIVE)  # before the turn has stored its message
    chat.sessions.append_after_head(SESSION_ID, {"id": "job", "role": "user", "content": "open a note"})
    history.flush(10)
    assert [row["live_control"] for row in _rows(chat)] == [{"session": LIVE}]


def test_talk_keeps_its_order_and_leaves_a_request_to_its_job():
    settled = []
    talk = Talk(lambda entries: settled.append([(entry["role"], entry["text"]) for entry in entries]))

    # The answer begins before the words are written down.
    talk.speech_begins("a")
    talk.said("assistant", "It is ", "b")
    talk.said("assistant", "noon.", "b")
    talk.settle()
    assert settled == []
    talk.said("user", "What time is it?", "a")
    assert settled.pop() == [("user", "What time is it?"), ("assistant", "It is noon.")]

    # A job takes these words, and what the voice says of the job is not written.
    talk.said("user", "Open my mail", "c")
    talk.said("assistant", "On it", "d")
    assert talk.take_request() == "Open my mail"
    talk.said("assistant", " now.", "d")
    talk.settle()
    talk.said("assistant", "Your mail is open.", "e")
    talk.speech_begins("f")
    assert talk.take_request() == ""
    talk.said("user", "And close it", "f")
    talk.settle()

    talk.line("user", "scroll down")
    talk.step("scroll down 3", ok=True)
    talk.step("scroll down 3", ok=False)
    talk.settle(final=True)
    assert settled == [[("user", "scroll down"), ("step", "scroll down 3"), ("step", "scroll down 3")]]
    assert [(entry["role"], entry["text"]) for entry in talk.entries()] == [
        ("user", "What time is it?"), ("assistant", "It is noon."), ("user", "Open my mail"), ("assistant", "On it now."),
        ("assistant", "Your mail is open."), ("user", "And close it"), ("user", "scroll down"), ("step", "scroll down 3")]
