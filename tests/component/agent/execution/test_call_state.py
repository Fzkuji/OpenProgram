"""The state of a call is read in one place from what its node, its receipt and its reply say."""
import json
from types import SimpleNamespace

import pytest

from openprogram.runtime.context import session_database
from openprogram.runtime.conversation.turn_runtime.side_question import conversation_text
from openprogram.runtime.execution.event_effects import EndingProjection
from openprogram.runtime.execution.turn_record import TurnRecord, load_turn
from openprogram.runtime.permissions import refusal
from openprogram.runtime.permissions.approvals import live
from openprogram.state.messages.call_state import WORDS, state_of_call
from openprogram.state.store import SessionNodeWriter
from openprogram.state.store.session._message_adapter import _msg_to_node
from openprogram.state.store.session.nodes import ROLE_CODE, Call
from openprogram.state.store.session.reading.parts import call_states_of, calls_of
from tests.support.turn_records import SESSION, TURN, conversation

REPLY = TURN["assistant_message_id"]


@pytest.mark.parametrize(("facts", "state"), [
    (("pending",), {"state": "queued"}),
    (("suspended",), {"state": "waiting"}),
    (("suspended", None, False, None, "system_access"), {"state": "waiting", "reason": "access"}),
    (("suspended", None, False, None, "ask_many"), {"state": "waiting", "reason": "answer"}),
    (("done", "success"), {"state": "done"}),
    (("done", "completed", True), {"state": "failed"}),
    (("done", "a word nobody knows"), {"state": "done"}),
    (("stopped", "cancelled", True), {"state": "stopped"}),
    (("interrupted",), {"state": "unknown"}),
    (("stopped", "not_started", True), {"state": "not_run"}),
    (("done", "not_started", True, refusal.details(refusal.stale("APPROVAL_DENIED", "it moved"))), {"state": "not_run"}),
    (("done", "not_started", True, refusal.details(refusal.plan("bash", {}))), {"state": "not_run", "reason": "blocked"}),
    (("done", "not_started", True, refusal.details(refusal.escalation_declined("bash", {}, "stay inside"))),
     {"state": "not_run", "reason": "declined", "note": "stay inside"}),
])
def test_the_state_of_what_is_recorded(facts, state):
    assert state_of_call(*facts) == state
    assert all(state["state"] in words for words in WORDS.values())


def _turn(*calls):
    sessions = conversation()
    record = TurnRecord(SESSION, "e1", sessions=sessions)
    record.record_snapshot({"contract": 1})
    record.record_decision({
        "role": "assistant", "api": "f", "provider": "f", "model": "f", "timestamp": 1, "stop_reason": "toolUse",
        "content": [{"type": "text", "text": "working"}] + [
            {"type": "toolCall", "id": call, "name": "bash", "arguments": {}} for call in calls],
    }, action_id="p1", turn=TURN)
    return sessions, record


def _states(sessions):
    """By call; the node of the reply and its row say the same."""
    node = sessions.get_node(SESSION, REPLY)
    row = next(row for row in sessions.get_messages(SESSION) if row["id"] == REPLY)
    states = call_states_of(node)
    assert states == call_states_of(row) and states[0] is None      # the text
    assert [call.status for call in calls_of(row)] == [call.status for call in calls_of(node)] == [
        state["state"] for state in states[1:]]
    assert "call_states" not in _msg_to_node(row).metadata
    return {call.id: state for call, state in zip(calls_of(node), states[1:])}


def test_a_call_waits_is_queued_and_runs_as_its_node_says():
    sessions, record = _turn("asks", "behind")
    place = record.place()
    record.record_tool_suspended("asks", "approval")
    assert record.place() == place
    assert _states(sessions) == {"asks": {"state": "waiting", "reason": "approval"}, "behind": {"state": "queued"}}
    assert conversation_text(sessions.get_branch(SESSION)).endswith("bash {} -> waiting\n[tool call] bash {} -> queued")

    sessions.update_node(SESSION, REPLY, metadata={"status": "interrupted"})
    assert _states(sessions) == {"asks": {"state": "not_run"}, "behind": {"state": "not_run"}}
    # The same reply goes on: what is started again runs, and is not known to have ended when it is cut off.
    sessions.update_node(SESSION, REPLY, metadata={"status": "running"})
    record.record_tool_started("asks", "bash", {})
    assert _states(sessions)["asks"] == {"state": "running"}
    sessions.update_node(SESSION, REPLY, metadata={"status": "interrupted"})
    assert _states(sessions)["asks"] == {"state": "unknown"}


def test_the_calls_of_a_wait_that_expired_did_not_run():
    sessions, record = _turn("asks", "behind")
    record.record_tool_suspended("asks", "approval")
    effects = EndingProjection.__new__(EndingProjection)
    effects._turn = lambda _execution, _reply: load_turn(SESSION, record.place(), sessions=sessions)
    blocks = effects._checkpoint_blocks(SimpleNamespace(reason_code="wait_timeout"), REPLY)
    sessions.update_node(SESSION, REPLY, metadata={"status": "error", "extra": json.dumps({"blocks": blocks})})
    assert _states(sessions) == {"asks": {"state": "not_run"}, "behind": {"state": "not_run"}}


def test_a_program_that_was_approved_and_is_paused_waits_for_no_approval():
    sessions, record = _turn("asks")
    record.record_tool_suspended("asks", "approval")
    record.record_tool_started("asks", "bash", {})
    SessionNodeWriter(sessions, SESSION).append(Call(
        id="own", role=ROLE_CODE, name="bash", input={}, caller=REPLY, metadata={"tool_call_id": "asks", "status": "running"}))
    sessions.update_node(SESSION, "own", metadata={"status": "paused"})
    assert _states(sessions) == {"asks": {"state": "waiting"}}


def test_a_call_whose_reply_ended_while_an_outside_agent_asked_stays_over(monkeypatch):
    sessions, _record = _turn("asks")
    monkeypatch.setattr(session_database, "default_db", lambda: sessions)
    with live._call_waits(SimpleNamespace(session_id=SESSION), (REPLY, "asks"), "approval"):
        assert _states(sessions) == {"asks": {"state": "waiting", "reason": "approval"}}
        sessions.update_node(SESSION, REPLY, metadata={"status": "interrupted"})
    assert _states(sessions) == {"asks": {"state": "not_run"}}
