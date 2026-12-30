"""Read-only foreground controls derived from durable Agent executions."""
from __future__ import annotations

import logging

from openprogram.state.store.session.read_marks import unread_fields

from ..admission_input.turn_effects import owns_conversation_effects
from ..branch_holder import Holder, place_of, stored_request
from ..model import ExecutionRecord, ExecutionStatus

#: Sources that are chat channels.
CHANNEL_SOURCES = frozenset({"telegram", "discord", "slack", "wechat", "feishu", "dingtalk"})

_log = logging.getLogger(__name__)


def foreground_task(store, place: Holder) -> dict:
    """What clients are told of who has a branch: the ids of the turn or the
    operation, its state and what a Stop names."""
    execution, claim = place.execution, place.claim
    operation = {} if claim is None else {
        "op_id": claim.op_id, "op_kind": claim.kind, "op_version": claim.version,
        **({"worker_id": claim.worker_id} if claim.worker_id else {}),
    }
    if execution is None:
        # Work that has no turn yet or no more, as only its claim knows it.
        ended = store.get_execution(claim.execution_id) if claim.execution_id else None
        return {
            "session_id": claim.session_id, "msg_id": claim.owner, "execution_id": claim.execution_id,
            "status_version": ended.status_version if ended is not None else None,
            "func_name": claim.label, "started_at": claim.started_at, "branch_id": place.branch_id or None,
            **operation,
        }
    request = stored_request(store, execution.execution_id)
    source = store.get_execution_input(execution.execution_id)
    return {
        "session_id": execution.session_id,
        "msg_id": (source.user_message_id if source is not None else None) or request.get("user_msg_id") or "",
        "execution_id": execution.execution_id,
        "status_version": execution.status_version,
        "status": execution.status.value,
        "reason_code": execution.reason_code,
        "func_name": request.get("tool_name", "agent"),
        "started_at": execution.created_at,
        "branch_id": place.branch_id or None,
        # Frozen at admission: whether the turn carries the conversation's
        # effects. A client that does not know the selected branch reads it.
        "side_branch": not owns_conversation_effects(request),
        **operation,
    }


def foreground_task_snapshot(store, execution: ExecutionRecord) -> dict | None:
    """:func:`foreground_task` of an execution that has its branch, else ``None``."""
    place = place_of(store, execution)
    return foreground_task(store, place) if place is not None else None


def open_root_turns(store, session_id: str) -> list[dict]:
    """Every unfinished top-level execution of a conversation, foreground or
    not (a paused turn, a scheduled run, a queued Job), with its branch and
    the ids a Stop names. A rewind that changes files is refused while any
    of these runs on another branch."""
    turns: list[dict] = []
    for execution in store.list_nonterminal(session_id=session_id):
        if execution.parent_execution_id:
            continue
        request = stored_request(store, execution.execution_id)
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
    if (db.get_session(session_id) or {}).get("status") != "running":
        return False
    if another_turn_runs(store, session_id):
        return False
    db.update_session(session_id, status="idle" if _last_reply_was_stopped(db, store, session_id) else "done")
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
    db.update_session(session_id, status="failed", **unread_fields(not interface_link.session_on_screen(session_id)))
    return True
