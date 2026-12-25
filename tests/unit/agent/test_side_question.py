"""A side question is answered from the conversation's text and changes nothing in it."""
from __future__ import annotations

import asyncio
import json
import time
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


def test_it_reads_the_reply_still_being_written_and_what_its_tools_returned(tmp_path):
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("s", "main")
        store.append_message("s", {"id": "u", "role": "user", "content": "port the parser"})
        store.append_message("s", {"id": "r", "role": "assistant", "content": "", "status": "running", "predecessor": "u",
                                   "extra": json.dumps({"blocks": [], "stream_seq": 0})})
        assert side_question.conversation_text(store.get_branch("s")).endswith(
            "ASSISTANT (still being written): (nothing yet)")
        call = {"type": "tool", "tool": "bash", "tool_call_id": "k1", "input": {"command": "pytest -q"},
                "result": "start\n" + "x" * 5000 + "\n3 failed", "is_error": False}
        open_call = {"type": "tool", "tool": "read", "tool_call_id": "k2", "input": {"path": "a.py"}, "result": None}
        store.update_stream_progress("s", "r", change={
            "from": 0, "blocks": [{"type": "text", "text": "First the "}], "stream_seq": 1})
        store.update_stream_progress("s", "r", change={"text": [0, "tests."], "stream_seq": 2})
        store.update_stream_progress("s", "r", change={"from": 1, "blocks": [call, open_call], "stream_seq": 3})
        text = side_question.conversation_text(store.get_branch("s"))
    finally:
        store.close()
    reply = text.split("ASSISTANT (still being written): ")[1].split("\n")
    assert reply[0] == "First the tests."
    assert reply[1].startswith('[tool call] bash {"command": "pytest -q"} -> start xxx') and reply[1].endswith("3 failed")
    assert len(reply[1]) < 800
    assert reply[2] == '[tool call] read {"path": "a.py"} -> still running'


def test_a_long_working_reply_keeps_what_it_did_last():
    blocks = [{"type": "tool", "tool": "bash", "tool_call_id": f"k{at}", "input": f"step {at}", "result": "y" * 300}
              for at in range(400)]
    text = side_question.conversation_text([
        {"role": "assistant", "content": "", "status": "done", "extra": json.dumps({"blocks": blocks})}])
    assert "step 0 " in text and "step 399 " in text and "step 200 " not in text
    assert len(text) < side_question._MAX_CHARS_PER_WORKING_REPLY + 100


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

    def build(call_kind, max_tokens, *, pair=None, session_id=None, stopped=None):
        built.append((call_kind, pair, session_id))
        return None if pair == ("codex", "native") else (lambda _system, _user: "ok")

    monkeypatch.setattr(background_llm, "build_background_llm", build)
    monkeypatch.setattr(background_llm, "background_model", lambda: ("openai", "last"))
    monkeypatch.setattr(session_model, "new_session_chat_model", lambda _agent: ("openai", "m"))
    monkeypatch.setattr(session_model, "ensure_session_chat_model", lambda _sid, _agent: ("openai", "m"))
    assert side_question.answer("s", "why") == "ok"
    monkeypatch.setattr(session_model, "ensure_session_chat_model", lambda _sid, _agent: ("codex", "native"))
    assert side_question.answer("s", "why") == "ok"
    assert built == [("side_question", ("openai", "m"), "s"), ("side_question", ("codex", "native"), "s"),
                     ("side_question", ("openai", "last"), "s")]


def test_on_auto_the_next_model_answers_and_the_answer_names_it(history, monkeypatch):
    from openprogram.models.auto_ref import AUTO_PAIR
    from openprogram.models.listing import auto_model
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    from openprogram.models.providers.streaming import background_llm
    from openprogram.runtime.conversation.session_settings import session_model

    history.append({"role": "user", "content": "hi"})
    first, second = SimpleNamespace(provider="a", id="one"), SimpleNamespace(provider="b", id="two")
    monkeypatch.setattr(session_model, "read_session_chat_model", lambda _sid: AUTO_PAIR)
    monkeypatch.setattr(auto_model, "choice_for", lambda **_: auto_model.Choice(first, "fast", "easy", [second]))
    limit = LLMError(message="slow down", reason=ErrorReason.RATE_LIMIT, retryable=True)
    failing = {"a"}

    def build(pair, **_):
        def call(_system, _user):
            if pair[0] in failing:
                raise limit
            return "ok"
        return call

    monkeypatch.setattr(background_llm, "build_background_llm", build)
    assert side_question.answer_by_model("s", "why") == ("ok", "b/two")
    failing.add("b")
    with pytest.raises(side_question.SideQuestionError) as failed:
        side_question.answer("s", "why")
    assert (failed.value.code, failed.value.model, failed.value.reason) == ("failed", "b/two", "rate_limit")

    def none_left(**_):
        raise LLMError(message="none", reason=ErrorReason.INVALID_REQUEST, retryable=False)

    monkeypatch.setattr(auto_model, "choice_for", none_left)
    with pytest.raises(side_question.SideQuestionError) as failed:
        side_question.answer("s", "why")
    assert failed.value.code == "no_model"


def test_a_request_nobody_waits_for_ends(monkeypatch):
    import openprogram.models.providers as providers
    from openprogram.models.providers.catalog import models
    from openprogram.models.providers.streaming import background_llm

    ended = []

    async def never(*_args):
        try:
            await asyncio.Event().wait()
            yield None
        finally:
            ended.append(True)

    monkeypatch.setattr(models, "get_model", lambda *_: object())
    monkeypatch.setattr(providers, "stream_simple", never)
    asked = []
    call = background_llm.build_background_llm("side_question", pair=("a", "b"),
                                               stopped=lambda: asked.append(1) or len(asked) > 1)
    with pytest.raises(background_llm.Stopped):
        call("", "why")
    assert ended == [True]


@pytest.mark.parametrize("closed", [False, True])
def test_the_page_that_asked_can_end_it(monkeypatch, closed):
    from openprogram.interfaces.server.websocket_actions.session import lifecycle

    def answer(_session, _question, _earlier, *, stopped):
        for _ in range(500):
            if stopped():
                raise side_question.SideQuestionError("stopped")
            time.sleep(0.01)
        return "too late", None

    monkeypatch.setattr(side_question, "answer_by_model", answer)
    sent = []

    class Socket:
        async def send_text(self, text):
            sent.append(json.loads(text)["data"]["error_code"])

    async def run():
        socket = Socket()
        task = await lifecycle.handle_side_question(socket, {"session_id": "s", "question": "why", "question_id": "q"})
        await lifecycle.handle_side_question(Socket(), {"stop": "q"})
        assert not task.done()
        if closed:
            lifecycle.stop_side_questions(socket)
        else:
            assert await lifecycle.handle_side_question(socket, {"stop": "q"}) is None
        await task

    asyncio.run(run())
    assert sent == ["stopped"] and not lifecycle._side_questions


@pytest.mark.parametrize("raised, expected", [
    (None, {"text": "because", "model": "a/b"}),
    (side_question.SideQuestionError("failed", model="a/b", reason="rate_limit"),
     {"error_code": "failed", "model": "a/b", "error_reason": "rate_limit"}),
    (side_question.SideQuestionError("no_model"), {"error_code": "no_model"}),
    (RuntimeError("secret detail"), {"error_code": "failed"}),
])
def test_the_answer_goes_to_the_asking_socket_with_its_request(monkeypatch, raised, expected):
    from openprogram.interfaces.server.websocket_actions.session.lifecycle import handle_side_question

    def answer(_session, _question, _earlier, *, stopped):
        if raised is not None:
            raise raised
        return "because", "a/b"

    monkeypatch.setattr(side_question, "answer_by_model", answer)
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
