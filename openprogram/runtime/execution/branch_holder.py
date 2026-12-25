"""Who has a branch of a conversation.

A turn holds the branch it writes on, and nobody else starts there until it
gives the branch up. Both facts are read from what is stored: the request a
turn was admitted with names its branch (:func:`branch_of`), and its row says
whether it runs or waits (:func:`holds`). Every question about a branch's
turn is answered by :func:`holder`, for every kind of turn: a new kind needs
no entry in a list. No attempt is created for a turn while another one is
:func:`in_the_way` of it.

A turn paused by the person, or cut off with no process left, holds nothing:
the conversation goes on without it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .model import ExecutionRecord, ExecutionStatus

#: Pauses that keep the branch: the person answers the question or approval
#: and the same execution goes on.
WAITING_PAUSE_REASONS = frozenset({"wait_open", "system_access_required"})

#: What a turn does on its branch. ``queued``: it is next in line, so nobody
#: else is given the branch, but it keeps no other turn from ending there.
QUEUED, RUNNING, WAITING = "queued", "running", "waiting"


@dataclass(frozen=True)
class Holder:
    """A turn and the branch it has."""

    execution: ExecutionRecord
    branch_id: str
    state: str


def stored_request(store: Any, execution_id: str) -> dict:
    """What an execution was admitted with: a chat turn's or a Job's request, a
    function run's whole input; ``{}`` for any other."""
    payload = store.get_agent_turn_input(execution_id)
    if payload is None:
        return (store.get_job_agent_input(execution_id) or {}).get("turn_request") or {}
    return payload.get("request") or {} if payload["kind"] == "chat" else payload


def _selected(session_id: str) -> str:
    """The selected branch; ``""`` for a conversation with no branch recorded yet."""
    from openprogram.runtime.context.session_database import default_db
    return (default_db().get_session(session_id) or {}).get("active_branch_id") or ""


def _writes_on_branch(request: dict, session_id: str) -> bool:
    if request.get("scheduled_task"):
        return True  # on the task's own branch
    if request.get("background"):
        return False
    if request.get("advance_head", True) or request.get("side_branch"):
        return True
    # A message from an agent of another conversation extends the branch it is
    # sent to, selected or not. A helper of this one writes on a branch of its
    # own, which has no record: its ``branch_id`` is its caller's.
    return (request.get("message_origin") == "agent_delivery"
            and request.get("spawned_from_session") != session_id)


def _branch_of_call(store: Any, execution: ExecutionRecord) -> str | None:
    """A function run stores no branch: it is on the one that holds its call."""
    from openprogram.runtime.context.session_database import default_db
    source = store.get_execution_input(execution.execution_id)
    call_id = source.assistant_message_id if source is not None else None
    return default_db().branch_holding(execution.session_id, call_id) if call_id else None


def branch_of(store: Any, execution: ExecutionRecord) -> str | None:
    """The branch a turn writes on; ``None`` when it runs beside the conversation
    (a check-in, a helper, a step of another run, an App call, a workflow)."""
    session_id = execution.session_id
    request = stored_request(store, execution.execution_id)
    if not request or (execution.parent_execution_id and store.get_job_agent_input(execution.execution_id) is None):
        return None
    if request.get("kind") == "forced_tool":
        named = _branch_of_call(store, execution)
    elif _writes_on_branch(request, session_id):
        named = request.get("branch_id")
    else:
        return None
    selected = _selected(session_id)
    return (named or selected) if selected else selected


def _process_may_be_alive(execution: ExecutionRecord) -> bool:
    from .process_owner import process_owner_may_be_alive
    lease = execution.owner_lease
    return "process_owner" not in lease or process_owner_may_be_alive(lease)


def holds(execution: ExecutionRecord) -> bool:
    """Whether a turn runs, or waits for an answer it goes on with. Every pause
    and every ending clears the attempt in the same commit."""
    if execution.current_attempt_id is None:
        return execution.status is ExecutionStatus.PAUSED and execution.reason_code in WAITING_PAUSE_REASONS
    return _process_may_be_alive(execution)


def _in_line(store: Any, execution: ExecutionRecord) -> bool:
    """Whether a turn is about to start: a chat turn whose process is there, or
    a Job handed to the dispatcher. One still in an inbox has no place yet."""
    if execution.status is not ExecutionStatus.QUEUED or execution.current_attempt_id is not None:
        return False
    if store.get_job_agent_input(execution.execution_id) is not None:
        return store.job_released(execution.execution_id)
    return _process_may_be_alive(execution)


def place_of(store: Any, execution: ExecutionRecord) -> Holder | None:
    """What a turn has of its branch now: it holds it, is next in line, or nothing."""
    if holds(execution):
        state = RUNNING if execution.current_attempt_id is not None else WAITING
    elif _in_line(store, execution):
        state = QUEUED
    else:
        return None
    branch_id = branch_of(store, execution)
    return None if branch_id is None else Holder(execution, branch_id, state)


def holders(store: Any, session_id: str | None = None) -> list[Holder]:
    """Every turn that has a branch, those that hold it before those in line."""
    if session_id is not None:
        store.tables.ensure_session(session_id)  # with what other processes began
    places = (place_of(store, execution) for execution in store.list_nonterminal(session_id=session_id))
    return sorted((place for place in places if place is not None), key=lambda place: place.state == QUEUED)


def holder(store: Any, session_id: str, branch_id: str | None = None) -> Holder | None:
    """Who has ``branch_id`` (``None``: the branch selected now), or nobody."""
    selected = _selected(session_id)
    wanted = (branch_id or selected) if selected else selected
    return next((place for place in holders(store, session_id) if place.branch_id == wanted), None)


def in_the_way(store: Any, execution: ExecutionRecord) -> ExecutionRecord | None:
    """The turn that keeps ``execution`` from starting now: another one holds
    the branch it writes on.

    Nothing is in the way of a turn that has its branch already (an answered
    question goes on), nor of one started inside the turn that has it (a
    /merge starts a turn of its own and waits for it).
    """
    from .run_control import get_current_execution_id

    if holds(execution):
        return None
    store.tables.ensure_session(execution.session_id)
    own = {execution.execution_id, get_current_execution_id()}
    others = [other for other in store.list_nonterminal(session_id=execution.session_id)
              if other.execution_id not in own and holds(other)]
    branch_id = branch_of(store, execution) if others else None
    if branch_id is None:
        return None
    return next((other for other in others if branch_of(store, other) == branch_id), None)


def taken(store: Any, session_id: str, branch_id: str | None = None) -> bool:
    """Whether a turn that nobody typed has to wait for the branch: it is held
    or has a next turn, or a restart has still to decide whether a turn of the
    conversation goes on, which a new turn would supersede."""
    from .recovery.restart import conversation_settling
    return holder(store, session_id, branch_id) is not None or conversation_settling(store, session_id)


__all__ = [
    "Holder", "QUEUED", "RUNNING", "WAITING", "WAITING_PAUSE_REASONS", "branch_of", "holder", "holders",
    "holds", "in_the_way", "place_of", "stored_request", "taken",
]
