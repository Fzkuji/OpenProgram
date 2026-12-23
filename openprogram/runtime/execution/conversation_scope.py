"""Exact execution membership derived from immutable conversation provenance."""
from __future__ import annotations

import logging
from typing import Any

from .authorization import ExecutionAuthorizationError, authorize_session_action
from .conversation_runs import conversation_runs
from .model import ExecutionRecord

_log = logging.getLogger(__name__)


def conversation_execution_scope(store: Any, session_id: str) -> tuple[tuple[ExecutionRecord, ...], dict[str, str | None]]:
    """Every execution of the conversation, newest first, and what each hangs
    under: direct runs, exact called Jobs and descendants, never whole target
    sessions. A caller that needs some of them asks ``conversation_runs``."""
    runs = conversation_runs(store, session_id)
    with runs.reading():
        executions, parents = runs.whole()
        return executions, dict(parents)


def conversation_executions(store: Any, session_id: str) -> tuple[ExecutionRecord, ...]:
    return conversation_execution_scope(store, session_id)[0]


def in_conversation(store: Any, session_id: str, execution: ExecutionRecord) -> bool:
    """Whether the execution is one of the conversation's, in the session it says it runs in."""
    runs = conversation_runs(store, session_id)
    with runs.reading():
        return execution.execution_id in runs and runs.record(execution.execution_id).session_id == execution.session_id


def authorize_conversation_execution(
    actor: Any, action: str, execution: ExecutionRecord, *, store: Any,
    session_id: str, bound_session: str | None = None,
):
    """Authorize through the caller conversation without changing the target identity."""
    from .projections.public import project_id_for_session

    if (bound_session is not None and bound_session != session_id) or not in_conversation(store, session_id, execution):
        raise ExecutionAuthorizationError("execution is not visible")
    return authorize_session_action(actor, action, {
        "project_id": project_id_for_session(session_id), "session_id": session_id,
    })


#: How far up a chain of runs is followed; a real chain is a few deep.
_CHAIN_LIMIT = 32


def sessions_above_execution(store, execution) -> list[str]:
    """The run's session and every session above it: the parent runs', and
    the caller's of a called Job (with the chain of the run that called it,
    and of the caller's open runs).
    """
    found: list[str] = []
    seen: set[str] = set()
    pending = [execution]
    callers_read: set[str] = set()
    while pending and len(seen) < _CHAIN_LIMIT:
        current = pending.pop()
        if current is None or current.execution_id in seen:
            continue
        seen.add(current.execution_id)
        if current.session_id and current.session_id not in found:
            found.append(current.session_id)
        if current.parent_execution_id:
            try:
                pending.append(store.get_execution(current.parent_execution_id))
            except Exception:  # noqa: BLE001 - the run's own session is still told
                _log.debug("parent run unreadable", exc_info=True)
        caller, called_by = _caller(store, current.execution_id)
        if called_by and called_by not in seen:
            # It may have ended: a Job in the background goes on without it.
            try:
                pending.append(store.get_execution(called_by))
            except Exception:  # noqa: BLE001
                _log.debug("calling run unreadable", exc_info=True)
        if caller and caller not in callers_read:
            callers_read.add(caller)
            if caller not in found:
                found.append(caller)
            # A caller that waits for the Job has an open run, whose own
            # chain leads to the conversation on screen.
            try:
                pending.extend(store.list_nonterminal(session_id=caller))
            except Exception:  # noqa: BLE001
                _log.debug("caller runs unreadable", exc_info=True)
    return found


def _caller(store, execution_id: str) -> tuple[str | None, str | None]:
    """The session and the run a Job names as its caller."""
    try:
        value = store.get_job_agent_input(execution_id)
    except Exception:  # noqa: BLE001 - not a called Job, or unreadable
        return None, None
    for key in ("job_context", "caller"):
        value = value.get(key) if isinstance(value, dict) else None
    caller = value if isinstance(value, dict) else {}
    session_id, run = caller.get("session_id"), caller.get("execution_id")
    return (session_id if isinstance(session_id, str) and session_id else None,
            run if isinstance(run, str) and run else None)
