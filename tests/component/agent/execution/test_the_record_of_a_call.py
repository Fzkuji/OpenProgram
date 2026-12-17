"""The one record a call of a reply's model has in the conversation.

A Program writes it from a process of its own, with what it ran with and what
it returned. Whoever runs the call adds what the model sent and read, or
writes the record when the Program never did. Which of them comes first is
not settled: a stop can answer a call whose process is still starting.
"""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from openprogram.models.providers.types import AssistantMessage, TextContent, ToolCall, ToolResultMessage
from openprogram.runtime.agent.scopes.call import CallScope
from openprogram.runtime.context.scope import _call_id
from openprogram.runtime.context.session_dag.render import render_dag_messages
from openprogram.runtime.conversation.turn_runtime.call_records import record_call, record_interrupted
from openprogram.runtime.tool_calls import identity
from openprogram.state.store import SessionNodeWriter, _store
from openprogram.state.store.session.nodes import ROLE_LLM, ROLE_USER, Call
from openprogram.state.store.session.reading.visibility import render_context
from openprogram.state.store.session.session_store import SessionStore

SENT = {"program": "report", "args": {"topic": "a"}}
REQUEST = SimpleNamespace(session_id="s")


class Reply:
    """A reply whose model called ``program`` to run the Program ``report``."""

    def __init__(self, store: SessionStore) -> None:
        self.store, self.writer = store, SessionNodeWriter(store, "s")
        store.create_session("s", "main")
        self.writer.append(Call(id="ask", role=ROLE_USER, output="go", predecessor="ROOT"))
        self.writer.append(Call(id="reply", role=ROLE_LLM, output="done", predecessor="ask"))

    @contextmanager
    def program(self, expose: str = "io"):
        """What the Program's process does with the record while the body of the ``with`` is its work."""
        bound = [(_store, _store.set(self.writer)), (_call_id, _call_id.set("reply")),
                 (identity._current_tool_call_id, identity._current_tool_call_id.set("c1")),
                 *((variable, variable.set(None)) for variable in (
                     identity._current_tool_call_occurrence_id, identity._inside_tool_call_id))]
        try:
            identity.take_over({"occurrence_id": "occ_1", "inside": None})
            with CallScope("report", arguments={"topic": "a"}, expose=expose, capture_io=True) as call:
                yield call
        finally:
            for variable, token in reversed(bound):
                variable.reset(token)

    def answer(self, text: str, expose: str = "io", **end) -> None:
        """The model gets ``text`` for its call."""
        record_call(self.store, REQUEST, "reply", "c1", name="program", sent=SENT, result=text,
                    programs={"program": expose}, **{"is_error": False, "outcome": "completed", **end})

    def records(self) -> list[Call]:
        return [node for node in self.store.get_nodes("s") if node.is_code()]

    def in_later_requests(self) -> list[tuple]:
        """The call and its result as every later request sends them."""
        graph = self.writer.load()
        messages = render_dag_messages(graph, render_context(graph, head_id="reply", frame_entry_seq=-1))
        calls = [(part.name, part.arguments) for message in messages if message.role == "assistant"
                 for part in message.content if part.type == "toolCall"]
        return [*calls, *(message.content[0].text for message in messages if message.role == "toolResult")]


@pytest.fixture
def reply(tmp_path) -> Reply:
    return Reply(SessionStore(tmp_path / "sessions"))


def test_what_the_model_sent_and_read_stands_beside_the_programs_own_record(reply):
    with reply.program() as program:
        assert reply.in_later_requests() == []
        program.output = "a secret"
    assert reply.in_later_requests() == []
    reply.answer("[redacted]")
    reply.answer("a second end")

    [record] = reply.records()
    assert (record.name, record.input, record.output) == ("report", {"topic": "a"}, "a secret")
    assert record.metadata["status"] == "completed" and record.metadata["outcome"] == "completed"
    assert reply.in_later_requests() == [("program", SENT), "[redacted]"]


def test_a_program_that_begins_after_its_call_was_answered_ran_inside_it(reply):
    """The stop came while its process was starting. The call keeps the answer the model was given."""
    reply.answer("Stopped by the user.", is_error=True, outcome="cancelled", status="cancelled")
    with reply.program() as program:
        program.output = "a secret"

    call, late = reply.records()
    assert (call.name, call.output, call.metadata["status"]) == ("program", "Stopped by the user.", "cancelled")
    assert late.metadata["within_tool_call_id"] == "c1" and "tool_call_id" not in late.metadata
    assert reply.in_later_requests() == [("program", SENT), "Stopped by the user."]


def test_a_program_declared_hidden_leaves_no_record(reply):
    with reply.program(expose="hidden") as program:
        program.output = "a secret"
    reply.answer("a secret", expose="hidden")

    assert reply.records() == []


@pytest.mark.parametrize("started", [True, False], ids=["it had its own record", "it had none"])
def test_a_call_a_crash_cut_off_is_on_record_with_the_answer_the_model_was_given(reply, started):
    if started:
        with pytest.raises(KeyboardInterrupt), reply.program():
            raise KeyboardInterrupt
    continuation = SimpleNamespace(
        interrupted_result=ToolResultMessage(
            tool_call_id="c1", tool_name="program", content=[TextContent(text="It was interrupted.")],
            is_error=True, timestamp=0),
        assistant_message=AssistantMessage(
            content=[ToolCall(id="c1", name="program", arguments=SENT)],
            api="completion", provider="p", model="m", stop_reason="toolUse", timestamp=0))
    record_interrupted(reply.store, REQUEST, "reply", continuation, {"program": "io"})

    [record] = reply.records()
    assert record.name == ("report" if started else "program")
    assert (record.metadata["is_error"], record.metadata["outcome"]) == (True, "interrupted")
    assert reply.in_later_requests() == [("program", SENT), "It was interrupted."]


def test_a_continuation_that_cut_off_nothing_records_nothing(reply):
    record_interrupted(reply.store, REQUEST, "reply", SimpleNamespace(interrupted_result=None), {})
    assert reply.records() == []
