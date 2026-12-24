"""Read-only foreground controls derived from durable Agent executions."""
from __future__ import annotations

import logging

from openprogram.state.store.session.read_marks import unread_fields

from ..model import ExecutionRecord, ExecutionStatus, TERMINAL_EXECUTION_STATUSES
from ..admission_input.turn_effects import owns_conversation_effects

# A turn paused at one of these waits is still the conversation's turn: the
# user answers its question or approval and the same execution continues.
# Any other pause (an explicit Pause) hands the conversation back.
WAITING_PAUSE_REASONS = frozenset({"wait_open", "system_access_required"})

#: Sources that are chat channels.
CHANNEL_SOURCES = frozenset({"telegram", "discord", "slack", "wechat"})
# A chat app's turn is a foreground turn like a typed one. When it pauses at a
# question or approval its receiving thread ends and frees the run slot, so
# only this record keeps another turn from starting on top of it.
FOREGROUND_SOURCES = frozenset({"web", "tui", "acp", "job_followup", "merge_turn"}) | CHANNEL_SOURCES

_log = logging.getLogger(__name__)


def _job_turn_request(store, execution_id: str) -> dict | None:
    get_job_input = getattr(store, "get_job_agent_input", None)
    if not callable(get_job_input):
        return None
    job_payload = get_job_input(execution_id)
    if not isinstance(job_payload, dict):
        return None
    turn_req = job_payload.get("turn_request")
    return turn_req if isinstance(turn_req, dict) else None


def foreground_task_snapshot(store, execution: ExecutionRecord) -> dict | None:
    """Return controls for an active interactive turn, never a background Job."""
    if execution.status in TERMINAL_EXECUTION_STATUSES:
        return None
    if (execution.status is ExecutionStatus.PAUSED
            and execution.reason_code not in WAITING_PAUSE_REASONS):
        return None
    if (execution.status is ExecutionStatus.RECONCILIATION_REQUIRED
            and execution.current_attempt_id is None):
        return None
    payload = store.get_agent_turn_input(execution.execution_id)
    if payload is not None:
        request = payload.get("request", {}) if payload.get("kind") == "chat" else payload
        if request.get("source") not in FOREGROUND_SOURCES:
            return None
        if request.get("interaction") not in {None, "interactive"}:
            return None
        func_name = "agent" if payload.get("kind") == "chat" else payload.get("tool_name", "function")
    else:
        # A cross-session send_message or agent(new_session=True) runs as a
        # job_agent execution driving the target session's active main branch
        # (advance_head=True). Deferred inbox jobs stay QUEUED until the
        # session is free and must not claim foreground occupancy early.
        if execution.status is ExecutionStatus.QUEUED:
            return None
        request = _job_turn_request(store, execution.execution_id)
        if request is None or request.get("advance_head") is not True:
            return None
        func_name = "agent"
    source = store.get_execution_input(execution.execution_id)
    user_msg_id = (source.user_message_id if source is not None else None) or request.get("user_msg_id")
    if not user_msg_id:
        return None
    return {
        "session_id": execution.session_id,
        "msg_id": user_msg_id,
        "execution_id": execution.execution_id,
        "status_version": execution.status_version,
        "status": execution.status.value,
        "reason_code": execution.reason_code,
        "func_name": func_name,
        "started_at": execution.created_at,
        "branch_id": request.get("branch_id"),
        # Frozen at admission: whether the turn carries the conversation's
        # effects. Which branch it runs on is ``branch_id``; whether that
        # branch is the selected one is decided by the reader, at read time.
        "side_branch": not owns_conversation_effects(request),
    }


def on_selected_branch(task: dict, selected_branch: str | None) -> bool:
    """Whether a turn runs on the branch selected now.

    A turn keeps the branch it was admitted on, so after the person
    switches branches the selected branch's turn is the one whose
    ``branch_id`` is the new selection. With no selection to compare (a
    caller that does not know it) or a turn admitted without a branch, the
    flag frozen at admission answers.
    """
    if selected_branch and task.get("branch_id"):
        return task["branch_id"] == selected_branch
    return not task["side_branch"]


def active_foreground_task(store, session_id: str, *,
                           selected_branch: str | None = None) -> dict | None:
    """The selected branch's running turn: the newest admitted foreground
    turn on ``selected_branch``. Without it, the newest one that carries the
    conversation's effects (``owns_conversation_effects``), whatever its branch."""
    for execution in reversed(store.list_nonterminal(session_id=session_id)):
        task = foreground_task_snapshot(store, execution)
        if task is not None and on_selected_branch(task, selected_branch):
            return task
    return None


def side_branch_tasks(store, session_id: str, *,
                      selected_branch: str | None = None) -> list[dict]:
    """The running turns on branches that are not selected, one per branch."""
    tasks: dict[str, dict] = {}
    for execution in store.list_nonterminal(session_id=session_id):
        task = foreground_task_snapshot(store, execution)
        if task is not None and task.get("branch_id") and not on_selected_branch(task, selected_branch):
            tasks[task["branch_id"]] = task
    return list(tasks.values())


def open_root_turns(store, session_id: str) -> list[dict]:
    """Every unfinished top-level execution of a conversation, foreground or
    not (a paused turn, a scheduled run, a queued Job), with its branch and
    the ids a Stop names. A rewind that changes files is refused while any
    of these runs on another branch."""
    turns: list[dict] = []
    for execution in store.list_nonterminal(session_id=session_id):
        if execution.parent_execution_id:
            continue
        payload = store.get_agent_turn_input(execution.execution_id)
        if payload is not None:
            request = payload.get("request", {}) if payload.get("kind") == "chat" else payload
        else:
            request = _job_turn_request(store, execution.execution_id) or {}
        request = request if isinstance(request, dict) else {}
        source = store.get_execution_input(execution.execution_id)
        turns.append({
            "session_id": execution.session_id,
            "execution_id": execution.execution_id,
            "status_version": execution.status_version,
            "status": execution.status.value,
            "reason_code": execution.reason_code,
            "branch_id": request.get("branch_id"),
            "msg_id": (source.user_message_id if source is not None else None) or request.get("user_msg_id") or "",
            "source": request.get("source"),
        })
    return turns


def is_conversation_turn(store, execution) -> bool:
    """Whether this is a chat turn that carries the conversation's effects."""
    if execution.parent_execution_id:
        return False
    payload = store.get_agent_turn_input(execution.execution_id) or {}
    request = payload.get("request")
    return payload.get("kind") == "chat" and isinstance(request, dict) and owns_conversation_effects(request)


def later_turn_ended(store, execution) -> bool:
    """Whether another chat turn of the conversation ended after this one:
    the conversation's status is then that turn's, whenever this one is settled."""
    return any(
        other.terminal_at is not None and other.terminal_at > (execution.terminal_at or 0)
        and other.execution_id != execution.execution_id and is_conversation_turn(store, other)
        for other in store.list_for_session(execution.session_id)
    )


def another_turn_runs(store, session_id: str, *, own_msg_id: str | None = None) -> bool:
    """Whether a chat turn of the conversation other than the one whose
    user message is ``own_msg_id`` is queued or running and carries the
    conversation's effects (``owns_conversation_effects``): a turn on
    another branch, or one admitted behind the turn that is ending. A
    paused turn, a Job and a background check-in do not count. Without
    ``own_msg_id``, whether any such turn is queued or running."""
    live = {ExecutionStatus.QUEUED, ExecutionStatus.RUNNING}
    for execution in store.list_nonterminal(session_id=session_id):
        if execution.status not in live or not is_conversation_turn(store, execution):
            continue
        source = store.get_execution_input(execution.execution_id)
        if own_msg_id and source is not None and source.user_message_id == own_msg_id:
            continue
        return True
    return False


def branch_has_open_execution(store, session_id: str, branch_id: str) -> bool:
    """Whether any unfinished turn of this conversation runs on ``branch_id``,
    a scheduled run, a Job or a paused turn included."""
    for execution in store.list_nonterminal(session_id=session_id):
        payload = store.get_agent_turn_input(execution.execution_id)
        if payload is not None:
            request = payload.get("request", {}) if payload.get("kind") == "chat" else payload
        else:
            request = _job_turn_request(store, execution.execution_id) or {}
        if isinstance(request, dict) and request.get("branch_id") == branch_id:
            return True
    return False


def _last_reply_was_stopped(db, store, session_id: str) -> bool:
    """Whether the conversation's turn that ended last, of those with a reply, was stopped."""
    ended = [execution for execution in store.list_for_session(session_id) if execution.terminal_at is not None]
    for execution in sorted(ended, key=lambda execution: execution.terminal_at, reverse=True):
        source = store.get_execution_input(execution.execution_id)
        if source is None or not source.assistant_message_id or not is_conversation_turn(store, execution):
            continue
        reply = db.get_node(session_id, source.assistant_message_id)
        if reply is not None:
            return (reply.metadata or {}).get("status") == "cancelled"
    return False


def settle_session_status(db, store, session_id: str) -> bool:
    """Write how the last reply ended, ``idle`` when it was stopped and
    ``done`` otherwise, on a conversation left ``running`` once none of its
    turns that carry the conversation's effects is queued or running.

    A turn that ends while another one runs leaves the status ``running``
    (``turn_writer.mark_session_finished``). Its own execution is still
    running at that point, so two turns ending together each see the other and both leave
    ``running``; a queued turn stopped, refused or interrupted before it
    started never gets to write an ending at all. The status is settled
    after the execution itself has ended (``ExecutionEventEffects``), when
    every way a turn ends has been recorded. True when it was written.
    """
    from openprogram.runtime import interface_link

    if (db.get_session(session_id) or {}).get("status") != "running":
        return False
    if another_turn_runs(store, session_id):
        return False
    status = "idle" if _last_reply_was_stopped(db, store, session_id) else "done"
    db.update_session(session_id, status=status)
    try:
        interface_link.broadcast({"type": "session_updated", "data": {"id": session_id, "status": status}})
    except Exception:
        _log.warning("failed to broadcast settled status for %s", session_id, exc_info=True)
    return True


def mark_failed_session(db, store, session_id: str, reply_id: str, *, closed_now: bool) -> bool:
    """Mark a conversation ``failed`` and unread for a turn that ended with the
    error reply ``reply_id`` and is not there to do it
    (``turn_writer.mark_session_finished`` is a live turn's).

    ``closed_now`` says the reply became that error just now. Otherwise the
    turn may have marked the conversation itself, or been cut off before it
    could: the mark is missing when the conversation still shows ``running``
    with no turn left, or when that reply is where it stands. True when it
    was written.
    """
    from openprogram.runtime import interface_link

    session = db.get_session(session_id)
    if session is None:
        return False
    status = session.get("status")
    if not closed_now and (
            status == "failed" or another_turn_runs(store, session_id)
            or (status != "running" and session.get("head_id") != reply_id)):
        return False
    mark = unread_fields(not interface_link.session_on_screen(session_id))
    db.update_session(session_id, status="failed", **mark)
    try:
        interface_link.broadcast({"type": "session_updated",
                                  "data": {"id": session_id, "status": "failed", **mark}})
    except Exception:
        _log.warning("failed to broadcast failed status for %s", session_id, exc_info=True)
    return True
