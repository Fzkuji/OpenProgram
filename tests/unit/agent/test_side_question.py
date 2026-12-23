"""A side question is answered from the conversation's text and changes nothing in it."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from openprogram.runtime.conversation.turn_runtime import side_question


@pytest.fixture
def history(monkeypatch):
    rows: list[dict] = []
    import openprogram.runtime.context.session_database as session_db

    # No method that writes: a side question that tried would fail here.
    monkeypatch.setattr(session_db, "default_db", lambda: SimpleNamespace(
        get_branch=lambda _sid: rows, get_session=lambda _sid: {"agent_id": "main"}))
    return rows


def test_it_reads_the_conversation_and_the_earlier_side_questions(history):
    history.extend([{"role": "user", "content": "port the parser"},
                    {"role": "code", "content": "ran tests"},
                    {"role": "assistant", "content": "Working on it."}])
    seen = {}

    def llm(system, user):
        seen.update(system=system, user=user)
        return " A recursive one. "

    said = side_question.answer("s", " which parser? ", [{"question": "why", "answer": "speed"}, {"bad": 1}], llm=llm)
    assert said == "A recursive one."
    assert "USER: port the parser" in seen["user"] and "ASSISTANT: Working on it." in seen["user"]
    assert "ran tests" not in seen["user"]
    assert "SIDE QUESTION: why\nANSWER: speed" in seen["user"]
    assert seen["user"].endswith("Side question: which parser?")
    assert "no tools" in seen["system"]


def test_the_latest_messages_are_kept_within_the_limit(history):
    history.extend({"role": "user", "content": f"{number} " + "x" * 20_000} for number in range(40))
    text = side_question.conversation_text(history)
    assert len(text) < side_question._MAX_CONVERSATION_CHARS + 1000
    assert "USER: 39 " in text and "USER: 0 " not in text and "[...]" in text


@pytest.mark.parametrize("session, question, rows, code", [
    ("s", "  ", 1, "no_question"),
    ("s", None, 1, "no_question"),
    ("s", "x" * (side_question.MAX_QUESTION_CHARS + 1), 1, "too_long"),
    ("", "why", 1, "no_conversation"),
    ("s", "why", 0, "no_conversation"),
])
def test_what_cannot_be_answered_says_why(history, session, question, rows, code):
    history.extend([{"role": "user", "content": "hi"}] * rows)
    with pytest.raises(side_question.SideQuestionError) as refused:
        side_question.answer(session, question, llm=lambda *_: "x")
    assert refused.value.code == code


def test_it_runs_on_the_conversations_model_else_the_last_used(history, monkeypatch):
    from openprogram.models.providers.streaming import background_llm
    from openprogram.runtime.conversation.session_settings import session_model

    history.append({"role": "user", "content": "hi"})
    built = []

    def build(call_kind, max_tokens, *, pair=None, session_id=None):
        built.append((call_kind, pair, session_id))
        return None if pair == ("codex", "native") else (lambda _system, _user: "ok")

    monkeypatch.setattr(background_llm, "build_background_llm", build)
    monkeypatch.setattr(session_model, "ensure_session_chat_model", lambda _sid, _agent: ("openai", "m"))
    assert side_question.answer("s", "why") == "ok"
    monkeypatch.setattr(session_model, "ensure_session_chat_model", lambda _sid, _agent: ("codex", "native"))
    assert side_question.answer("s", "why") == "ok"
    assert built == [("side_question", ("openai", "m"), "s"), ("side_question", ("codex", "native"), "s"),
                     ("side_question", None, "s")]


@pytest.mark.parametrize("raised, expected", [
    (None, {"text": "because"}),
    (side_question.SideQuestionError("no_model"), {"error_code": "no_model"}),
    (RuntimeError("secret detail"), {"error_code": "failed"}),
])
def test_the_answer_goes_to_the_asking_socket_with_its_request(monkeypatch, raised, expected):
    from openprogram.interfaces.server.websocket_actions.session.lifecycle import handle_side_question

    def answer(_session, _question, _earlier):
        if raised is not None:
            raise raised
        return "because"

    monkeypatch.setattr(side_question, "answer", answer)
    sent = []

    class Socket:
        async def send_text(self, text):
            sent.append(json.loads(text))

    async def run():
        task = await handle_side_question(Socket(), {"session_id": "s", "question": "why", "request_id": "r"})
        await task

    asyncio.run(run())
    assert sent == [{"type": "side_question_answer", "data": {
        "action": "side_question", "session_id": "s", "request_id": "r", **expected}}]


def test_it_runs_beside_the_ordered_actions():
    from openprogram.interfaces.server import rbac
    from openprogram.interfaces.server.server_runtime import websocket_dispatch

    assert "side_question" in websocket_dispatch.CONCURRENT_ACTIONS
    assert "side_question" in rbac.WS_CHAT_WRITE_ACTIONS
