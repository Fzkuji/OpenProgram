"""close_agent — stop an agent you started and retire it.

One verb for what ``archive_agent`` and a cancel did separately (Codex
``close_agent``, Claude Code ``TaskStop``): a running agent is stopped,
and its branch is archived, so it leaves list_agents and takes no more
messages. Its history stays readable with read_conversation.

``target`` is the ``execution_id`` the agent tool or send_message gave
back, or an address list_agents shows. Stopping is limited to work this
conversation started (the ownership check ``job_output`` used); archiving
an address works as ``archive_agent`` did.

Design: docs/reference/design/runtime/collaboration/agent-collaboration.html.
"""
from __future__ import annotations

import logging

from openprogram.programs._host.runtime import function

_log = logging.getLogger(__name__)

_DESCRIPTION = (
    "Stop an agent or session and optionally retire it. `target` is an "
    "execution_id, a branch address/name (`SID:HEAD` or «name»), or another "
    "session's id or title (see list_agents). Stops running work cleanly and, "
    "by default (`stop_only=false`), archives the branch or session so it leaves "
    "list_agents while keeping history readable via read_conversation. Pass "
    "`stop_only=true` to cancel a running turn without archiving, so you can "
    "redirect it next with send_message."
)


def _cancel_session_work(session_id: str) -> int:
    """Cancel any running executions in ``session_id``; returns cancelled count."""
    from openprogram.runtime.execution.run_control.cancellation import (
        cancel_session_executions,
    )
    results = cancel_session_executions(session_id) or []
    return len(results)


def _broadcast_session_update(session_id: str, row: dict | None = None) -> None:
    try:
        from openprogram.runtime import interface_link
        interface_link.broadcast({
            "type": "session_updated",
            "data": row or {"id": session_id, "archived": True},
        })
    except Exception:  # noqa: BLE001 - UI refresh only
        _log.debug("session_updated broadcast failed for %s", session_id, exc_info=True)


def _resolve_whole_session(ident: str, cur: str) -> dict | None:
    """Return the session row if ``ident`` names a whole session rather than a branch."""
    if ":" in ident:
        return None
    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    direct = db.get_session(ident)
    if direct is not None:
        return direct
    from openprogram.runtime.conversation.peer_agents.addressing import (
        AddressRefused,
        resolve_conversation,
        resolve_existing_target,
    )
    status, _ = resolve_existing_target(ident, cur or "", allow_archived=True)
    if status == "ok":
        return None
    try:
        return resolve_conversation(cur or "", ident)
    except (AddressRefused, Exception):  # noqa: BLE001
        return None


def _close_whole_session(session_row: dict, *, cur: str, stop_only: bool) -> str:
    target_sid = str(session_row.get("id") or "")
    title = str(session_row.get("title") or "").strip() or target_sid
    if cur and target_sid == cur:
        return (
            "[close_agent refused] cannot close your own session — pass a child "
            "branch address or execution_id instead."
        )
    try:
        stopped_count = _cancel_session_work(target_sid)
    except Exception as exc:  # noqa: BLE001
        return f"[close_agent error] {type(exc).__name__}: {exc}"
    if stop_only:
        state = (
            f"stopped {stopped_count} running execution(s) (session kept open)"
            if stopped_count else "was already idle (session kept open)"
        )
        return f"[close_agent] {title} ({target_sid}): {state}."

    try:
        from openprogram.runtime.conversation.peer_agents import inbox
        inbox.clear(target_sid)
    except Exception:
        _log.debug("inbox clear skipped for closed session %s", target_sid, exc_info=True)

    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    if session_row.get("archived"):
        done = (
            f"stopped {stopped_count} running execution(s) and already archived"
            if stopped_count else "already archived"
        )
    else:
        db.set_archived(target_sid, True)
        _broadcast_session_update(target_sid, db.get_session(target_sid))
        done = (
            f"stopped {stopped_count} execution(s) and archived session"
            if stopped_count else "archived session"
        )
    return (
        f"[close_agent] {title} ({target_sid}): {done}. Its history stays "
        f'readable with read_conversation("{target_sid}").'
    )


def _close_agent_impl(target: str, reason: str = "", stop_only: bool = False) -> str:
    from openprogram.programs._authoring.helpers import current_session_id
    from openprogram.programs.tools.agents.send_message.archive_agent.archive_agent import (
        _archive_agent_impl,
    )
    ident = (target or "").strip()
    if not ident:
        return ("[close_agent error] `target` is required — an execution_id or an "
                "address from list_agents.")
    cur = current_session_id() or ""
    from openprogram.runtime.jobs import get_runner
    from openprogram.runtime.jobs.types import is_terminal
    runner = get_runner()
    job = runner.get_job(ident) if ":" not in ident else None
    if job is None:
        whole_session = _resolve_whole_session(ident, cur)
        if whole_session is not None:
            return _close_whole_session(whole_session, cur=cur, stop_only=bool(stop_only))
        from openprogram.runtime.conversation.peer_agents.addressing import (
            resolve_existing_target,
        )
        status, payload = resolve_existing_target(ident, cur, allow_archived=True)
        if status != "ok":
            return f"[close_agent error] {payload}"
        target_sid, tip = payload  # type: ignore[misc]
        if stop_only:
            if cur and target_sid == cur:
                return (
                    "[close_agent refused] stop_only on your own session requires "
                    "an execution_id."
                )
            try:
                stopped_count = _cancel_session_work(target_sid)
            except Exception as exc:  # noqa: BLE001
                return f"[close_agent error] {type(exc).__name__}: {exc}"
            state = (
                f"stopped {stopped_count} running execution(s) (kept active)"
                if stopped_count else "was already idle (kept active)"
            )
            return f"[close_agent] {target_sid}:{tip}: {state}."
        stopped = ""
        if cur and target_sid != cur:
            from openprogram.runtime.context.session_database import default_db
            sess = default_db().get_session(target_sid) or {}
            if not sess.get("head_id") or sess.get("head_id") == tip:
                try:
                    if _cancel_session_work(target_sid):
                        stopped = "stopped and "
                except Exception:
                    _log.debug("cross-session cancel before archive failed for %s", target_sid, exc_info=True)
        out = _archive_agent_impl(ident, reason)
        if stopped and out.startswith("[archive_agent] archived "):
            out = out.replace("[archive_agent] archived ", "[close_agent] stopped and archived ", 1)
        return out.replace("[archive_agent", "[close_agent", 1)

    from openprogram.programs.tools.agents.agent._ownership import check_job_ownership
    denied = check_job_ownership(job.id, "close_agent")
    if denied:
        return denied
    stopped = ""
    if not is_terminal(job.status):
        try:
            # cancel.parent: the caller closed it, so no "stopped by the
            # user" notice comes back to the caller about its own act.
            runner._cancel_cascade(  # noqa: SLF001 — the runner's own cascade
                job.id, reason=(reason or "closed by the agent that started it"),
                root_reason_code="cancel.parent",
            )
            stopped = "stopped"
        except Exception as exc:  # noqa: BLE001
            return f"[close_agent error] {type(exc).__name__}: {exc}"
        job = runner.get_job(job.id) or job
    if stop_only:
        try:
            from openprogram.runtime.jobs import notices
            notices.consume(job)
        except Exception:
            _log.debug("notice of stopped job %s not dropped", job.id, exc_info=True)
        state = stopped or "already finished"
        return (f"[close_agent] {job.label or job.id}: {state} (kept open). Its history stays "
                f"readable with read_conversation(\"{job.id}\").")
    archived = ""
    # A job stopped mid-turn has no head_id yet (it is filled when the turn
    # lands), but its branch already ends at the reply admission named for
    # it: archive that tip, or the stopped agent stays in list_agents.
    from openprogram.runtime.jobs.runner.shared import _turn_head_id
    tip = job.head_id or _turn_head_id(getattr(runner, "_execution_store", None), job.id, None)
    if tip:
        out = _archive_agent_impl(f"{job.parent_session_id}:{tip}", reason)
        if not out.startswith("[archive_agent error]"):
            archived = "archived"
    try:
        from openprogram.runtime.jobs import notices
        notices.consume(job)
    except Exception:
        _log.debug("notice of closed job %s not dropped", job.id, exc_info=True)
    done = " and ".join(part for part in (stopped, archived) if part) or "already finished"
    return (f"[close_agent] {job.label or job.id}: {done}. Its history stays readable "
            f"with read_conversation(\"{job.id}\").")


@function(name="close_agent", description=_DESCRIPTION, toolset=["core"])
def close_agent(target: str, reason: str = "", stop_only: bool = False) -> str:
    """Stop and optionally retire an agent or managed session.

    Args:
        target: The execution_id from agent/send_message, a branch address
            or name from list_agents, or another session's id or title.
        reason: Optional note kept with the archived agent.
        stop_only: True cancels any active turn without archiving, leaving the
            session/agent open for follow-up send_message calls.
    """
    return _close_agent_impl(target=target, reason=reason, stop_only=stop_only)
