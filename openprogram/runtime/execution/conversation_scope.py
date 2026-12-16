"""Exact execution membership derived from immutable conversation provenance."""
from __future__ import annotations

import json
import logging
import weakref
from contextlib import closing
from typing import Any

from .authorization import ExecutionAuthorizationError, authorize_session_action
from .model import ExecutionRecord

_log = logging.getLogger(__name__)


def _caller_session_hint(payload_json: str) -> Any:
    """The session id a stored Agent payload names as its Job's caller, if readable."""
    try:
        value = json.loads(payload_json)
    except (ValueError, RecursionError):
        return None
    for key in ("job_context", "caller", "session_id"):
        value = value.get(key) if isinstance(value, dict) else None
    return value


#: The hint of each execution already read. A stored payload never changes,
#: and a conversation's resources are asked for every three seconds: parsing
#: every payload of the session again each time was most of that read.
_hints: dict[str, Any] = {}
_HINTS_KEPT = 20_000


def _caller_hint_of(execution_id: str, payload_json: str) -> Any:
    try:
        return _hints[execution_id]
    except KeyError:
        pass
    if len(_hints) >= _HINTS_KEPT:
        _hints.clear()
    hint = _hints[execution_id] = _caller_session_hint(payload_json)
    return hint


#: The tables a scope is worked out from.
_SCOPE_TABLES = ("executions", "execution_inputs", "execution_agent_turn_inputs")
#: Each store's last answer per conversation, with the tables' change counts
#: it was worked out at. A window reads a conversation's resources and
#: programs again on every notice, and each read copied and sorted every row
#: of the three tables; between two changes to them the answer is the same.
#: An answer that read a session graph is not kept: a graph still grows.
_scopes: "weakref.WeakKeyDictionary[Any, dict[str, tuple[tuple[int, ...], tuple, dict]]]" = (
    weakref.WeakKeyDictionary()
)
_SCOPES_KEPT = 256


def _scope_stamp(tables: Any) -> tuple[int, ...] | None:
    changes = getattr(tables, "changes", None)
    if changes is None:
        return None
    with tables.lock:
        return tuple(changes[table] for table in _SCOPE_TABLES)


def conversation_execution_scope(store: Any, session_id: str, *, consulted: set[str] | None = None):
    """Include direct runs, exact called Jobs and descendants, never whole target sessions.

    Admission rows never change, so the answer for the executions that exist
    stays the same until one is admitted or removed, unless a session graph
    was read to place a called Job: a graph still grows. ``consulted``
    collects the sessions whose graph was read, for callers that reuse the
    answer.
    """
    tables = store.tables
    tables.ensure_session(session_id)
    # Read before the rows are: a change while the answer is worked out
    # leaves it under an older count, and the next call works it out again.
    stamp = _scope_stamp(tables)
    if stamp is not None:
        try:
            kept = _scopes[tables].get(session_id)
        except (KeyError, TypeError):
            kept = None
        if kept is not None and kept[0] == stamp:
            return kept[1], dict(kept[2])
    read: set[str] = set()
    executions, parents = _work_out_scope(store, session_id, read)
    if consulted is not None:
        consulted.update(read)
    if stamp is not None and not read:
        try:
            held = _scopes.setdefault(tables, {})
            if len(held) >= _SCOPES_KEPT and session_id not in held:
                held.clear()
            held[session_id] = (stamp, executions, dict(parents))
        except TypeError:  # a store whose tables cannot be weakly referenced
            pass
    return executions, parents


def _work_out_scope(store: Any, session_id: str, consulted: set[str]):
    from .admission_input.job_input import JobAgentInputV1
    from .store import ExecutionConflict

    with closing(store._connect()) as connection, store.tables.lock:
        executions = {row["execution_id"]: store._record(row) for row in connection.rows(
            "executions", order=("-created_at", "execution_id"),
        )}
        inputs = {row["execution_id"]: row for row in connection.rows("execution_inputs")}
        # These untrusted hints only select candidates. Full immutable input
        # integrity/schema checks happen below, for relevant sessions only.
        caller_hints = {
            row["execution_id"]: _caller_hint_of(row["execution_id"], row["payload_json"])
            for row in connection.rows("execution_agent_turn_inputs")
        }
        caller_sessions = {key: hint for key, hint in caller_hints.items() if isinstance(hint, str)}

    anchor_owners = {}
    for key, record in inputs.items():
        for anchor in (record["user_message_id"], record["assistant_message_id"]):
            if anchor:
                anchor_owners.setdefault((record["session_id"], anchor), set()).add(key)
    assistant_owners = {}
    for key, record in inputs.items():
        if record["assistant_message_id"]:
            assistant_owners.setdefault((record["session_id"], record["assistant_message_id"]), set()).add(key)
    anchor_owners.update(assistant_owners)
    graphs = {}

    def caller_owners(caller):
        """Walk only the caller's own DAG ancestry, stopping at the first turn anchor."""
        from openprogram.state.store.session.nodes import ROLE_USER, ROLE_LLM

        sid = caller["session_id"]
        found = set()
        pending = [caller["msg_id"], caller["node_id"]]
        seen = set()
        while pending:
            node_id = pending.pop()
            if node_id in seen:
                continue
            seen.add(node_id)
            owners = anchor_owners.get((sid, node_id))
            if owners:
                found.update(owners)
                continue
            if sid not in graphs:
                consulted.add(sid)
                from openprogram.runtime.context.session_database import default_db
                from openprogram.state.store import SessionNodeWriter
                from openprogram.state.store.session.session_node_writer import load_unfrozen

                try:
                    graphs[sid] = load_unfrozen(SessionNodeWriter(default_db(), sid)).nodes
                except (OSError, ValueError, KeyError):
                    graphs[sid] = {}
            node = graphs[sid].get(node_id)
            if node is None or node.role in {ROLE_USER, ROLE_LLM}:
                continue
            # A function's caller is its owning turn; predecessor is used
            # only when no explicit caller was saved. Never follow both.
            ancestor = node.caller or node.predecessor
            if ancestor:
                pending.append(ancestor)
        return found

    caller_parents = {}
    checked_callers = set()
    included = {key for key, execution in executions.items() if execution.session_id == session_id}
    while True:
        # Canonical ancestry needs neither payload parsing nor a session DAG.
        additions = {
            key for key, execution in executions.items()
            if key not in included and execution.parent_execution_id in included
        }
        relevant_sessions = {session_id} | {executions[key].session_id for key in included}
        for key, caller_session in caller_sessions.items():
            if key in checked_callers or caller_session not in relevant_sessions or key not in executions:
                continue
            if executions[key].parent_execution_id in included:
                checked_callers.add(key)
                continue
            checked_callers.add(key)
            try:
                payload = store.get_job_agent_input(key)
                if payload is None:
                    continue
                job = JobAgentInputV1.parse(payload)
                if job.turn_request["session_id"] != executions[key].session_id:
                    continue
                caller = job.job_context["caller"]
                if caller is None or caller["session_id"] != caller_session:
                    continue
            except (ExecutionConflict, ValueError, TypeError, KeyError):
                continue
            caller_parents[key] = caller_owners(caller) - {key}
            if caller_session == session_id:
                additions.add(key)
        additions.update(
            key for key, owners in caller_parents.items()
            if key not in included and len(owners) == 1 and owners & included
        )
        additions.difference_update(included)
        if not additions:
            parents = {}
            for key in included:
                parent = executions[key].parent_execution_id
                if parent in included and parent != key:
                    parents[key] = parent
                    continue
                matches = (caller_parents.get(key, set()) & included) - {key}
                parents[key] = next(iter(matches)) if len(matches) == 1 else None
            return tuple(execution for key, execution in executions.items() if key in included), parents
        included.update(additions)


def conversation_executions(store: Any, session_id: str) -> tuple[ExecutionRecord, ...]:
    return conversation_execution_scope(store, session_id)[0]


def authorize_conversation_execution(
    actor: Any, action: str, execution: ExecutionRecord, *, store: Any,
    session_id: str, bound_session: str | None = None,
):
    """Authorize through the caller conversation without changing the target identity."""
    from .projections.public import project_id_for_session

    if (bound_session is not None and bound_session != session_id) or not any(
        item.execution_id == execution.execution_id and item.session_id == execution.session_id
        for item in conversation_executions(store, session_id)
    ):
        raise ExecutionAuthorizationError("execution is not visible")
    return authorize_session_action(actor, action, {
        "project_id": project_id_for_session(session_id), "session_id": session_id,
    })


#: How far up a chain of runs is followed; a real chain is a few deep.
_CHAIN_LIMIT = 32


def sessions_above_execution(store, execution) -> list[str]:
    """The run's session and every session above it: the parent runs', and
    the caller's of a called Job (with the caller's open runs' own chain).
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
        caller = _caller_session(store, current.execution_id)
        if caller and caller not in callers_read:
            callers_read.add(caller)
            if caller not in found:
                found.append(caller)
            # The caller's run waits for the Job, so it is open; its own
            # chain leads to the conversation on screen.
            try:
                pending.extend(store.list_nonterminal(session_id=caller))
            except Exception:  # noqa: BLE001
                _log.debug("caller runs unreadable", exc_info=True)
    return found


def _caller_session(store, execution_id: str) -> str | None:
    try:
        payload = store.get_job_agent_input(execution_id)
    except Exception:  # noqa: BLE001 - not a called Job, or unreadable
        return None
    value = payload
    for key in ("job_context", "caller", "session_id"):
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, str) and value else None
