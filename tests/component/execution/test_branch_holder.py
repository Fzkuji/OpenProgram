"""One rule says who has a branch, and everyone who asks gets its answer.

Each case is a turn as the store keeps it: its kind, its status and what
paused it. Every caller that asks about a branch is asked about it.
"""
from __future__ import annotations

import time
import uuid
from types import SimpleNamespace

import pytest

from openprogram.runtime.execution import AttemptStore, ExecutionStore, RuntimeControlService, branch_holder
from openprogram.runtime.execution.driver import DriverRegistry
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.runtime.permissions.authority import local_owner_authority


@pytest.fixture
def chat(tmp_path, monkeypatch):
    """A conversation with two branches: ``r2`` is selected, ``r1`` is not."""
    from openprogram.interfaces.server import server  # noqa: F401 - loads session_lifecycle
    from openprogram.interfaces.server.server_runtime.session_lifecycle import ServerRunSlot
    from openprogram.runtime import execution
    from openprogram.runtime.context import session_database
    from openprogram.runtime.conversation.run_control import run_slot
    from openprogram.state import store as state_store
    from openprogram.state.store import SessionNodeWriter
    from openprogram.state.store.session import session_store
    from openprogram.state.store.session.nodes import ROLE_LLM, ROLE_USER, Call

    store = ExecutionStore(tmp_path / "execution.sqlite3")
    control = RuntimeControlService(store, AttemptStore(store), DriverRegistry())
    sessions = session_store.SessionStore(tmp_path / "sessions")
    for module in (session_store, state_store):
        monkeypatch.setattr(module, "default_store", lambda: sessions)
    monkeypatch.setattr(session_database, "default_db", lambda: sessions)
    monkeypatch.setattr(execution, "default_store", lambda: store)
    monkeypatch.setattr(execution, "default_control_service", lambda: control)
    monkeypatch.setattr(run_slot, "_port", ServerRunSlot())
    sid = "s-" + uuid.uuid4().hex[:8]
    sessions.create_session(sid, "main", title="x")
    for node, role, under in (("u1", ROLE_USER, "ROOT"), ("r1", ROLE_LLM, "u1"),
                              ("u2", ROLE_USER, "ROOT"), ("r2", ROLE_LLM, "u2")):
        SessionNodeWriter(sessions, sid, advance_head=True).append(
            Call(id=node, created_at=time.time(), role=role, output=node, predecessor=under, metadata={}))
    selected = sessions.get_session(sid)["active_branch_id"]
    other = sessions.branch_holding(sid, "r1")
    assert other and other != selected
    return SimpleNamespace(store=store, control=control, sessions=sessions, sid=sid, selected=selected, other=other)


def _admit(chat, **request):
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter

    turn = TurnRequest(**{"session_id": chat.sid, "user_text": "x", "agent_id": "main", "source": "web",
                          "user_msg_id": uuid.uuid4().hex[:10], **request})
    admission = CanonicalAgentAdapter(store=chat.store).admit(
        turn, trusted_actor=local_owner_authority(), user_message_id=turn.user_msg_id, config_snapshot_ref="t")
    return chat.store.get_execution(admission.execution_id)


def _admit_job(chat, *, released: bool, **job):
    from openprogram.runtime.jobs.runner.admission import AdmissionOperations
    from openprogram.runtime.jobs.types import Job

    job = Job(**{"id": "j_" + uuid.uuid4().hex[:8], "parent_session_id": chat.sid, "prompt": "x", "agent_id": "main",
                 "caller_msg_id": "a", **job})
    input_ref, input_hash, payload = AdmissionOperations._canonical_input(job, run_id=None)
    revision = chat.store.create_revision(manifest={"kind": "job"})
    execution = chat.store.admit_execution(
        execution_id=job.id, session_id=chat.sid, revision_id=revision.revision_id, input_ref=input_ref, input_hash=input_hash,
        entrypoint="job", trusted_actor=local_owner_authority(), config_snapshot_ref="job",
        user_message_id=f"{job.id}_user", assistant_message_id=f"{job.id}_user_reply",
        job_agent_payload=payload, track_process_owner=True)
    with chat.store._transaction() as tables:
        tables.insert("job_admissions", {
            "admission_id": "adm_" + job.id, "job_id": job.id, "session_id": chat.sid, "state": "queued",
            "dispatch_ready": int(released), "creates_agent": 0, "request_fingerprint": job.id,
            "budget_scope_id": job.id, "admitted_seq": 1, "created_at": 1.0})
    return execution


def _run(chat, execution):
    leased, reserved = chat.control.attempts.lease(
        execution.execution_id, expected_version=execution.status_version, owner_id="o")
    return chat.control.attempts.activate(
        leased.attempt_id, generation=leased.generation, expected_execution_version=reserved.status_version)[1]


def _pause(chat, execution, reason):
    execution = _run(chat, execution)
    with chat.store._transaction() as tables:
        for target, clear in ((ExecutionStatus.PAUSING, False), (ExecutionStatus.PAUSED, True)):
            execution = chat.store._transition_execution(
                tables, execution.execution_id, expected_version=execution.status_version, target=target,
                reason_code=reason, clear_owner=clear)
    return execution


def _answers(chat, branch_id) -> dict[str, bool]:
    """What each caller says of the branch."""
    from openprogram.interfaces.server.server_runtime import session_lifecycle
    from openprogram.interfaces.server.websocket_actions.session import run_state
    from openprogram.interfaces.server import server
    from openprogram.programs.tools.knowledge.research import control as research
    from openprogram.programs.tools.planning.goal.execution import goal_control_state
    from openprogram.runtime.conversation.peer_agents import inbox
    from openprogram.runtime.jobs import notices
    from openprogram.runtime.jobs.types import Job

    selected = branch_id == chat.selected
    tip = "r2" if selected else "r1"

    def begins_nothing() -> bool:
        try:
            research.check_free(chat.sid, branch_id)
        except research.ResearchError:
            return True
        return False

    shown = run_state.run_state_data(server, chat.sid)
    return {
        "a typed message": (session_lifecycle._is_selected_run_active(chat.sid) if selected
                            else session_lifecycle._branch_run_active(chat.sid, branch_id)),
        "the run state": shown["run_active"] if selected else branch_id in {
            branch["branch_id"] for branch in shown["running_branches"]},
        "the running conversations": chat.sid in run_state.running_session_ids(server),
        "exit notices, limits, pull requests": branch_holder.taken(chat.store, chat.sid, branch_id),
        "a sub-agent's result": notices._busy(chat.sid, [Job(
            id="done", parent_session_id=chat.sid, prompt="", agent_id="main", caller_msg_id=tip)]),
        "a message from another conversation": inbox.target_busy(chat.sid, tip, "elsewhere"),
        "a research": begins_nothing(),
        "a Goal's controls": goal_control_state(
            {"status": "paused_recoverable", "branch_id": branch_id}, chat.sid)["reasons"]["resume"] == "active_owner",
    }


def _all_say(chat, branch_id, has: bool) -> None:
    answers = _answers(chat, branch_id)
    assert set(answers.values()) == {has}, answers


@pytest.mark.parametrize("source", ["web", "tui", "acp", "telegram", "job_followup", "merge_turn", "process_exit",
                                    "pull_request_checks", "api", "mcp", "a2a", "cli", "a kind made tomorrow"])
def test_a_turn_that_waits_for_an_answer_keeps_its_branch_whoever_started_it(chat, source):
    _pause(chat, _admit(chat, source=source), "wait_open")
    _all_say(chat, chat.selected, True)
    assert branch_holder.holder(chat.store, chat.sid, chat.other) is None


def test_what_a_turn_has_of_its_branch_follows_its_state(chat):
    execution = _admit(chat)
    assert branch_holder.holder(chat.store, chat.sid).state == "queued"
    _all_say(chat, chat.selected, True)
    execution = _run(chat, execution)
    assert branch_holder.holder(chat.store, chat.sid).state == "running"
    _all_say(chat, chat.selected, True)
    with chat.store._transaction() as tables:
        tables.update("executions", {"owner_lease_json": '{"process_owner": {"instance": "gone"}}'},
                      execution_id=execution.execution_id)
    _all_say(chat, chat.selected, False)


def test_a_turn_the_person_paused_holds_back_nothing(chat):
    _pause(chat, _admit(chat), "pause.user")
    _all_say(chat, chat.selected, False)


@pytest.mark.parametrize("request_fields", [
    {"background": True, "advance_head": False},
    {"source": "agent_spawn", "advance_head": False, "branch_from": "u2"},
])
def test_a_turn_beside_the_conversation_has_no_branch(chat, request_fields):
    _run(chat, _admit(chat, **request_fields))
    _all_say(chat, chat.selected, False)


@pytest.mark.parametrize("request_fields", [
    {"side_branch": True},
    {"scheduled_task": {"id": "t", "title": "News"}, "background": True, "source": "scheduler"},
])
def test_a_turn_on_another_branch_has_that_one(chat, request_fields):
    _run(chat, _admit(chat, branch_id=chat.other, advance_head=False, **request_fields))
    _all_say(chat, chat.other, True)
    assert branch_holder.holder(chat.store, chat.sid) is None


def test_a_message_from_another_conversation_has_the_branch_it_is_sent_to(chat):
    delivered = {"parent_msg_id": "r1", "message_origin": "agent_delivery", "advance_head": False}
    _admit_job(chat, released=False, caller_session_id="elsewhere", **delivered)
    _all_say(chat, chat.other, False)
    helper = _admit_job(chat, released=True, **delivered)
    _run(chat, helper)
    _all_say(chat, chat.other, False)
    message = _admit_job(chat, released=True, caller_session_id="elsewhere", **delivered)
    assert branch_holder.holder(chat.store, chat.sid, chat.other).state == "queued"
    _all_say(chat, chat.other, True)
    _run(chat, message)
    _all_say(chat, chat.other, True)
    assert branch_holder.holder(chat.store, chat.sid) is None


def test_a_function_run_has_the_branch_that_holds_its_call(chat):
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter

    admission = CanonicalAgentAdapter(store=chat.store).admit_payload(
        session_id=chat.sid, trusted_actor=local_owner_authority(), user_message_id="fn", assistant_message_id="r1",
        config_snapshot_ref="t", payload={"version": 1, "kind": "forced_tool", "tool_name": "summary", "tool_input": {},
                                          "agent_id": "main", "source": "fn-form"})
    _pause(chat, chat.store.get_execution(admission.execution_id), "wait_open")
    _all_say(chat, chat.other, True)
    assert branch_holder.holder(chat.store, chat.sid) is None


def test_a_continuation_waits_while_a_turn_without_a_slot_runs(chat):
    """A sub-agent's result turn takes no run slot; a Goal's next turn still does not start beside it."""
    from openprogram.runtime.conversation.run_control import run_slot

    running = _run(chat, _admit(chat, source="job_followup"))
    queued = _admit(chat)

    def start(polls: int) -> bool:
        left = iter([True] * polls)
        return run_slot.hold_admitted(
            chat.sid, "next", execution_id=queued.execution_id, status_version=1, branch_id=None,
            runner=SimpleNamespace(), still_wanted=lambda: next(left, False), poll_s=0)

    assert start(2) is False
    chat.control.finish_attempt(
        attempt_id=running.current_attempt_id, generation=running.owner_lease["generation"],
        expected_execution_version=running.status_version, target=ExecutionStatus.COMPLETED, outcome="completed")
    try:
        assert start(1) is True
    finally:
        run_slot.finish(chat.sid, "next", execution_id=queued.execution_id)
