"""Server session persistence."""
from __future__ import annotations

import logging
import queue
from contextlib import contextmanager
from typing import Any

from openprogram.host._platform import changes
from openprogram.state.store.session.change_notices import LINE_MOVED_TOPIC

from .. import server as state

_log = logging.getLogger(__name__)


def reply_row_id(task: dict) -> str | None:
    """The reply row a running task writes: the server mints it from the turn's message id.

    ``None`` for an operation that writes no reply (/compact, a rewind)."""
    from .run_slots import is_reply
    if not is_reply(task):
        return None
    msg_id = task.get("msg_id")
    return task.get("reply_id") or (f"{msg_id}_reply" if msg_id else None)


def _set_active_head(
    session_id: str,
    head_id: state.Optional[str],
    *,
    expected_head_id: object = state._HEAD_UNSET,
    meta_update: state.Optional[dict] = None,
    branch_id: state.Optional[str] = None,
) -> bool:
    """Switch the conversation's active branch leaf.

    Used by ``switch_branch`` and by the deletion of the selected branch.
    Moves the stored head and puts the settings of the branch selected now
    on the open conversation; a switch of branches closes its runtime.
    """
    try:
        from openprogram.runtime.context.session_database import default_db
        db = default_db()
        from openprogram.state.store.session.rewind_view import checkout_meta
        from openprogram.runtime.conversation.rewinds.rewind_marks import forget_read_baselines
        from openprogram.state.store.session.branch_config import snapshot
        source_session = db.get_session(session_id) or {}
        source = source_session.get("head_id")
        update = checkout_meta(db, session_id, head_id, branch_id)
        if expected_head_id is state._HEAD_UNSET:
            expected_head_id = source
        # The CAS compares against the fields as stored, so the expectation
        # is read in that form too: ``get_session`` reports a missing
        # ``agent_id`` as ``""``, which never equals the stored absence.
        disk_meta = db.read_disk_meta(session_id) or {}
        if not db.compare_and_set_head(
            session_id, expected_head_id, head_id,
            expected_meta={"active_branch_id": disk_meta.get("active_branch_id"), **snapshot(disk_meta)},
            meta_update={**update, **(meta_update or {})},
        ):
            return False
        if update:
            forget_read_baselines(session_id)
    except Exception as e:
        state._log(f"_set_active_head: SessionDB write failed for {session_id}: {e}")
        return False
    from openprogram.state.store.session.branch_config import BRANCH_CONFIG_FIELDS
    old_runtime = None
    with state._sessions_lock:
        # Another checkout or setting write may have committed since our CAS.
        # Read after acquiring the mirror lock so an older operation cannot
        # replace a newer operation's displayed selection or configuration.
        selected = db.get_session(session_id) or {}
        conv = state._sessions.get(session_id)
        if conv is not None:
            if update:
                old_runtime = conv.pop("runtime", None)
                # The last turn's model and window were the branch's that
                # was left; this one's context is counted against its own.
                conv.pop("_turn_model_ref", None)
                conv.pop("_turn_context_window", None)
            for key in BRANCH_CONFIG_FIELDS:
                conv[key] = selected.get(key)
            conv["provider_name"] = selected.get("provider_override")
            conv["active_branch_id"] = selected.get("active_branch_id")
    if old_runtime is not None and hasattr(old_runtime, "close"):
        try:
            old_runtime.close()
        except Exception:
            state._log("_set_active_head: previous runtime could not be closed")
    # The store said so at its write, before the settings above were the branch's.
    changes.signal(LINE_MOVED_TOPIC, session_id)
    return True


def append_user_message(conv: dict, msg: dict) -> None:
    """Store the user message that starts a turn and move the head to it.

    The conversation's row is created with its first message. A message that
    names no predecessor continues the head; an explicit ``None`` forks at the
    root. A failed write is raised: the caller refuses the turn instead of
    running one whose message is gone on reload.
    """
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store import SessionNodeWriter
    from openprogram.state.store.session.nodes import Call, ROLE_USER

    db, session_id = default_db(), conv["id"]
    session = db.get_session(session_id)
    if "predecessor" not in msg:
        msg["predecessor"] = (session or {}).get("head_id") or "ROOT"
    if session is None:
        fields = {name: msg[name] for name in ("source", "peer_display") if msg.get(name)}
        fields.update({name: conv[name] for name in (
            "tools_override", "thinking_effort", "permission_mode", "sandbox_enabled",
        ) if conv.get(name) is not None})
        db.create_session(session_id, msg.get("agent_id") or state._default_agent_id(), **fields)
    try:
        if not db.message_exists(session_id, "ROOT"):
            # The root marker is no branch's message: a conversation whose
            # earlier messages were written without it keeps its branch where
            # it is, and this message continues it.
            SessionNodeWriter(db, session_id, advance_head=False).append(Call(
                id="ROOT", role=ROLE_USER, output="", metadata={"display": "root"},
            ))
        SessionNodeWriter(db, session_id).append(Call(
            id=msg["id"], role=ROLE_USER, output=msg.get("content") or "",
            caller="ROOT", predecessor=msg["predecessor"] or "ROOT",
            metadata={key: value for key, value in msg.items() if value is not None
                      and key not in {"id", "role", "content", "timestamp", "predecessor"}},
        ))
    except Exception:
        db.append_message(session_id, msg)
    db.set_head(session_id, msg["id"])


def _emit_running_task_event(
    session_id: str,
    *,
    cleared_execution_id: str | None = None,
    cleared_msg_id: str | None = None,
) -> None:
    """Broadcast the current running-task state for ``session_id``.

    Emits a ``running_task`` envelope if a task is active, or a
    ``running_task_clear`` envelope otherwise. A clear names the
    finished turn so a newer one (or a just-sent placeholder)
    is not idled by a late frame. When the branch was already given to
    another owner, the frame is still that clear: the end of one turn
    never announces the next owner, whose own admission does.
    """
    try:
        from .session_lifecycle import _task_on, operation_identity

        run_seq = state._next_run_seq()
        task = _task_on(session_id)
        if cleared_msg_id and task and task.get("op_id") and task.get("msg_id") != cleared_msg_id:
            task = None
        if task:
            identity = operation_identity(task)
            payload = {
                "type": "running_task",
                "data": {
                    "session_id": session_id,
                    "msg_id": task.get("msg_id"),
                    "reply_id": reply_row_id(task),
                    "func_name": task.get("func_name"),
                    "started_at": task.get("started_at"),
                    "display_params": task.get("display_params", ""),
                    "execution_id": task.get("execution_id"),
                    "status_version": identity.get("status_version", task.get("status_version")),
                    "op_kind": identity["op_kind"],
                    **({"op_id": identity["op_id"]} if identity.get("op_id") else {}),
                    "run_seq": run_seq,
                    **({"branch_id": task["branch_id"]} if task.get("branch_id") else {}),
                },
            }
            # A turn paused at a question or approval stays the running
            # turn; its state tells the client to show it as waiting.
            if task.get("status"):
                payload["data"]["status"] = task.get("status")
                payload["data"]["reason_code"] = task.get("reason_code")
        else:
            data = {"session_id": session_id, "run_seq": run_seq}
            if cleared_execution_id:
                data["execution_id"] = cleared_execution_id
            if cleared_msg_id:
                data["msg_id"] = cleared_msg_id
            payload = {
                "type": "running_task_clear",
                "data": data,
            }
        state._broadcast(state.json.dumps(payload, default=str))
    except Exception:
        # Broadcast is best-effort; never let it kill the turn.
        _log.warning(
            "running-task state not broadcast for session %s", session_id, exc_info=True)


def branch_wait_state(task: dict) -> str | None:
    """``approval`` when the branch's turn waits for a permission or system
    access answer, ``input`` when it waits for an answer to a question,
    else ``None`` (it is running)."""
    reason = task.get("reason_code")
    if reason == "system_access_required":
        return "approval"
    if reason != "wait_open":
        return None
    kind = None
    execution_id = task.get("execution_id")
    if execution_id:
        try:
            from openprogram.runtime.execution import default_store
            from openprogram.runtime.execution.waits import DurableWaitStore
            waits = DurableWaitStore(default_store()).list_open(execution_id=execution_id)
            kind = waits[0].kind if waits else None
        except Exception:  # noqa: BLE001 - shown as waiting for an approval
            kind = None
    # ask / form / ask_many / secure_input wait for words from the person; approval,
    # confirm and system_access wait for a yes or no.
    return "input" if kind in {"ask", "form", "ask_many", "secure_input"} else "approval"


def _branch_name(session_id: str, branch_id: str) -> str | None:
    try:
        from .session_lifecycle import _branch_names
        names, _selected = _branch_names(session_id)
        return names.get(branch_id)
    except Exception:  # noqa: BLE001 - the badge falls back to a generic name
        return None


def _emit_branch_running_task_event(
    session_id: str,
    branch_id: str,
    *,
    cleared_execution_id: str | None = None,
    cleared_msg_id: str | None = None,
) -> None:
    """Broadcast the run state of one branch that is not selected.

    ``branch_running_task`` while the branch has a turn, else
    ``branch_running_task_clear`` naming the turn that ended. Clients that
    know only ``running_task`` ignore both, so their per-conversation state
    keeps describing the selected branch.
    """
    try:
        run_seq = state._next_run_seq()
        from .session_lifecycle import _selected_branch, _task_on, operation_identity

        task = _task_on(session_id, branch_id) if branch_id != _selected_branch(session_id) else None
        if task is not None:
            identity = operation_identity(task)
            data = {
                "session_id": session_id,
                "branch_id": branch_id,
                "msg_id": task.get("msg_id"),
                "reply_id": reply_row_id(task),
                "func_name": task.get("func_name"),
                "started_at": task.get("started_at"),
                "execution_id": task.get("execution_id"),
                "status_version": identity.get("status_version", task.get("status_version")),
                "op_kind": identity["op_kind"],
                **({"op_id": identity["op_id"]} if identity.get("op_id") else {}),
                "run_seq": run_seq,
            }
            if task.get("status"):
                data["status"] = task.get("status")
                data["reason_code"] = task.get("reason_code")
            # What a pane showing another branch draws for this one: its
            # name, and whether it waits on the person.
            data["wait_state"] = branch_wait_state(task)
            name = _branch_name(session_id, branch_id)
            if name:
                data["branch_name"] = name
            payload = {"type": "branch_running_task", "data": data}
        else:
            data = {"session_id": session_id, "branch_id": branch_id, "run_seq": run_seq}
            if cleared_execution_id:
                data["execution_id"] = cleared_execution_id
            if cleared_msg_id:
                data["msg_id"] = cleared_msg_id
            payload = {"type": "branch_running_task_clear", "data": data}
        state._broadcast(state.json.dumps(payload, default=str))
    except Exception:
        _log.warning("branch run state not broadcast for session %s", session_id, exc_info=True)


@contextmanager
def _web_follow_up(session_id: str, msg_id: str, func_name: str, tree_cb=None):
    """Set up follow-up question support for a web UI command execution.

    Registers a global ask_user handler that sends follow-up questions to
    the browser via WebSocket and blocks until the user answers.

    Args:
        session_id:   Conversation ID (for routing the answer back).
        msg_id:    Message ID (for associating with the right chat message).
        func_name: Function name (for display in the frontend).
        tree_cb:   Optional tree event callback to trigger on follow-up.
    """
    fq = queue.Queue()
    ended = state.threading.Event()
    with state._follow_up_lock:
        state._follow_up_queues[session_id] = fq

    def _handler(question: str) -> state.Optional[str]:
        if ended.is_set():
            return None
        state._broadcast_chat_response(session_id, msg_id, {
            "type": "follow_up_question",
            "question": question,
            "function": func_name,
        })
        if tree_cb is not None:
            tree_cb("follow_up", {})
        from .run_slots import _cluster_slot_sync_enabled, poll_cluster_follow_up

        answer: Any = None
        if _cluster_slot_sync_enabled():
            follow_up_started_at = state.time.time()
            deadline = state.time.monotonic() + 300.0
            while state.time.monotonic() < deadline and not ended.is_set():
                try:
                    answer = fq.get(timeout=0.5)
                    break
                except queue.Empty:
                    remote_ans = poll_cluster_follow_up(session_id, min_ts=follow_up_started_at)
                    if remote_ans is not None:
                        if remote_ans.get("_disconnected"):
                            answer = state._FOLLOW_UP_DISCONNECTED
                        elif "answer" in remote_ans:
                            answer = remote_ans["answer"]
                        else:
                            answer = remote_ans
                        break
            else:
                return None
        else:
            try:
                answer = fq.get(timeout=300)
            except queue.Empty:
                return None
        if answer is state._FOLLOW_UP_DISCONNECTED:
            ended.set()
            return None
        if isinstance(answer, dict) and answer.get("_cancelled"):
            ended.set()
            return None
        return answer

    state.set_ask_user(_handler)
    try:
        yield
    finally:
        state.set_ask_user(None)
        with state._follow_up_lock:
            state._follow_up_queues.pop(session_id, None)


def _saved_context_stats(stats):
    """The context stats a reopened conversation starts from: the measurement.

    ``_context_rev`` is this process's count of graph changes and says nothing to the next one.
    """
    if not isinstance(stats, dict):
        return stats
    return {key: value for key, value in stats.items() if key != "_context_rev"}


def _save_session(session_id: str):
    """Persist what an open conversation holds: its settings, runtime and usage.

    Its messages and its head are written by the store alone. A
    conversation with no stored row is skipped, so a chat nobody typed in
    leaves no row in the list.
    """
    if not session_id:
        return
    with state._sessions_lock:
        conv = state._sessions.get(session_id)
        if conv is None:
            return
        from openprogram.runtime.context.session_database import default_db
        row = default_db().get_session(session_id)
        if row is None:
            return
        runtime = conv.get("runtime")
        agent_id = row.get("agent_id") or state._default_agent_id()
        meta = {
            "id": session_id,
            "agent_id": agent_id,
            "provider_name": conv.get("provider_name"),
            "provider_override": conv.get("provider_override"),
            "model_override": conv.get("model_override"),
            "session_id": getattr(runtime, "_session_id", None),
            "model": getattr(runtime, "model", None),
            "context_tree": None,
            "_chat_usage": conv.get("_chat_usage"),
            "_last_context_stats": _saved_context_stats(conv.get("_last_context_stats")),
            "_last_exec_session": conv.get("_last_exec_session"),
            "_last_exec_cumulative_usage": conv.get("_last_exec_cumulative_usage"),
            "tools_override": conv.get("tools_override"),
            "thinking_effort": conv.get("thinking_effort"),
            "permission_mode": conv.get("permission_mode"),
        }
    try:
        state._persist.save_meta(agent_id, session_id, meta)
    except Exception as e:
        state._log(f"[save_conversation] {session_id} error: {e}")


def _default_agent_id() -> str:
    """Which agent does a new conversation land in when the client
    didn't specify one? Falls back to the registry default."""
    try:
        from openprogram.runtime.agent_registry import manager as _A
        spec = _A.get_default()
        if spec is not None:
            return spec.id
    except Exception:
        # Registry unreadable: fall back to the built-in default agent.
        _log.debug("default agent lookup failed", exc_info=True)
    return "main"
