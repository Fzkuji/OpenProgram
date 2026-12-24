"""``run(on_question=...)`` does not hand a program the form a person has to fill in."""
from __future__ import annotations

import asyncio

import pytest

from openprogram.interfaces.sdk import events as ev
from openprogram.interfaces.sdk.client import AsyncSession
from openprogram.interfaces.sdk.sync import Session


@pytest.mark.parametrize("kind, sent", [(ev.PROTECTED_FORM, ("decline", None)), ("ask", ("answer", "hunter2"))])
@pytest.mark.parametrize("mode", ["async", "sync"])
def test_the_form_is_declined_without_asking_the_handler(kind, sent, mode):
    answers, asked = [], []

    def on_question(question):
        asked.append(question.kind)
        return "hunter2"

    class Turn:
        def __init__(self, questions):
            self.questions = questions

        def __iter__(self):
            return iter(self.questions)

        async def __aiter__(self):
            for question in self.questions:
                yield question

        def result(self):
            async def ended():
                return "done"
            return ended() if mode == "async" else "done"

    async def note(_question, how, value):
        answers.append((how, value))

    def note_now(_question, how, value):
        answers.append((how, value))

    turn = Turn([ev.Question("s1", id="w1", kind=kind, prompt="?", _answer=note if mode == "async" else note_now)])
    if mode == "async":
        async def send(_text, **_options):
            return turn
        session = AsyncSession.__new__(AsyncSession)
        session.send = send
        assert asyncio.run(session.run("hi", on_question=on_question)) == "done"
    else:
        session = Session.__new__(Session)
        session.send = lambda _text, **_options: turn
        assert session.run("hi", on_question=on_question) == "done"
    assert answers == [sent] and asked == ([] if kind == ev.PROTECTED_FORM else ["ask"])
