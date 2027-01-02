"""close_agent — stop an agent you started and retire it.

One verb for what ``archive_agent`` and a cancel did separately (Codex
``close_agent``, Claude Code ``TaskStop``): a running agent is stopped,
and its branch is archived, so it leaves list_agents and takes no more
messages. Its history stays readable with read_conversation.

``target`` is the ``execution_id`` the agent tool or send_message gave
back, or an address list_agents shows. An agent closes the work, branches
and conversations its own conversation started, directly or through one it
started (``agent/_ownership.py``); an orchestrator Agent closes any.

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
    "redirect it next with send_message. Reaches what this conversation started; "
    "an orchestrator Agent reaches any."
)


def _session_meta(db, session_id: str | None) -> dict | None:
    if not session_id:
        return None
    getter = getattr(db, "get_session_meta", None)
    if callable(getter):
        meta = getter(session_id)
        if meta is not None:
            return meta
    lister = getattr(db, "listed_session", None)
    if callable(lister):
        listed = lister(session_id)
        if listed is not None:
            return listed
    return db.get_session(session_id)


def _cancel_session_work(session_id: str) -> int:
    """Cancel any running executions in ``session_id``; returns cancelled count."""
    from openprogram.runtime.execution.run_control.cancellation import (
        cancel_session_executions,
    )
    results = cancel_session_executions(session_id) or []
    return len(results)


def _cancel_branch_jobs(
    session_id: str,
    tip: str,
    *,
    reason: str = "",
) -> tuple[int, str | None]:
    """Cancel ONLY non-terminal jobs (and queued inbox entries) targeting ``session_id:tip``.

    Returns ``(stopped_count, denied_error_or_None)``. Never touches foreground
    work or jobs running on other branches of ``session_id``.
    """
    from openprogram.programs.tools.agents.agent._ownership import check_job_ownership
    from openprogram.runtime.conversation.peer_agents import inbox
    from openprogram.runtime.conversation.peer_agents.addressing import (
        _normalize_existing_target,
    )
    from openprogram.runtime.jobs import get_runner, notices
    from openprogram.runtime.jobs.store import list_jobs
    from openprogram.runtime.jobs.types import branch_nodes, is_terminal

    runner = get_runner()
    matched_jobs = []
    for j in list_jobs(session_id) or []:
        if is_terminal(j.status):
            continue
        nodes = branch_nodes(j)
        on_tip = tip in nodes
        if not on_tip:
            for cand in (j.target_branch_head_id, j.parent_msg_id, j.head_id):
                if cand:
                    st, norm = _normalize_existing_target(session_id, cand)
                    if st == "ok" and norm == tip:
                        on_tip = True
                        break
        if on_tip:
            matched_jobs.append(j)

    for j in matched_jobs:
        denied = check_job_ownership(j.id, "close_agent")
        if denied:
            return 0, denied

    stopped_count = 0
    for j in matched_jobs:
        runner._cancel_cascade(  # noqa: SLF001
            j.id,
            reason=(reason or "stopped by close_agent"),
            root_reason_code="cancel.parent",
        )
        try:
            inbox.discard_job(session_id, j.id)
        except Exception:
            _log.debug("inbox discard skipped for stopped branch job %s", j.id, exc_info=True)
        try:
            notices.consume(runner.get_job(j.id) or j)
        except Exception:
            _log.debug("notice consume skipped for stopped branch job %s", j.id, exc_info=True)
        stopped_count += 1
    return stopped_count, None


def _started_branch(session_id: str, tip: str) -> bool:
    """Whether ``session_id:tip`` is the branch of an agent the caller started there."""
    from openprogram.programs.tools.agents.agent._ownership import check_job_ownership
    from openprogram.runtime.conversation.peer_agents.addressing import (
        _normalize_existing_target,
    )
    from openprogram.runtime.jobs.store import stored_jobs
    from openprogram.runtime.jobs.types import own_message_ids

    for job in stored_jobs(session_id).jobs:
        if not job.creates_agent or job.parent_session_id != session_id:
            continue
        # Not the node it was forked from: that one is of the branch it left.
        nodes = [node for node in (job.head_id, *own_message_ids(job.id)) if node]
        if tip not in nodes and not any(
            _normalize_existing_target(session_id, node) == ("ok", tip) for node in nodes
        ):
            continue
        if check_job_ownership(job.id, "close_agent") is None:
            return True
    return False


def _caller_active_branch_heads(db, cur: str) -> set[str]:
    """Node IDs representing the caller's own currently active branch."""
    if not cur:
        return set()
    heads: set[str] = set()
    try:
        from openprogram.runtime.jobs.runner import _current_job_id
        cur_job_id = _current_job_id.get()
    except Exception:
        cur_job_id = None
    try:
        from openprogram.state.store import _current_turn_id
        cur_turn = _current_turn_id.get()
    except Exception:
        cur_turn = None
    if cur_turn:
        heads.add(str(cur_turn))
        try:
            from openprogram.runtime.conversation.peer_agents.addressing import (
                _normalize_existing_target,
            )
            st, norm = _normalize_existing_target(cur, str(cur_turn))
            if st == "ok" and isinstance(norm, str):
                heads.add(norm)
        except Exception:
            _log.debug("failed normalizing active turn %s for %s", cur_turn, cur, exc_info=True)
    if cur_job_id is None:
        meta = _session_meta(db, cur) or {}
        if meta.get("head_id"):
            heads.add(str(meta["head_id"]))
    else:
        try:
            from openprogram.runtime.jobs import get_runner
            from openprogram.runtime.jobs.types import branch_nodes
            cur_job = get_runner().get_job(cur_job_id)
            if cur_job is not None:
                heads.update(branch_nodes(cur_job))
        except Exception:
            _log.debug("failed loading active job nodes for %s", cur_job_id, exc_info=True)
    return heads


def _resolve_whole_session(ident: str, cur: str) -> dict | None:
    """Return the session row if ``ident`` names a whole session rather than a branch."""
    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    if ":" in ident:
        prefix, _, rest = ident.partition(":")
        # Only treat `:` as `SID:HEAD` when the prefix is an actual existing session;
        # otherwise `ident` may be a session title containing `:`.
        if prefix.strip() and rest.strip() and _session_meta(db, prefix.strip()) is not None:
            return None
    direct = _session_meta(db, ident)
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
        # Also allow matching an already-archived non-trial session by exact title
        # so close_agent reports idempotent "already archived" cleanly.
        try:
            rows = db.list_sessions(limit=500, include_archived=True) or []
            matches = [
                r for r in rows
                if not r.get("agent_trial")
                and str(r.get("title") or "").strip().casefold() == ident.casefold()
            ]
            if len(matches) == 1:
                return _session_meta(db, str(matches[0]["id"])) or matches[0]
        except Exception:
            _log.debug("archived title fallback failed for %r", ident, exc_info=True)
        return None


def _close_whole_session(session_row: dict, *, cur: str, stop_only: bool) -> str:
    target_sid = str(session_row.get("id") or "")
    title = str(session_row.get("title") or "").strip() or target_sid
    if cur and target_sid == cur:
        return (
            "[close_agent error] cannot close your own session — pass a child "
            "branch address or execution_id instead."
        )
    from openprogram.programs.tools.agents.agent._ownership import check_session_ownership
    denied = check_session_ownership(target_sid, "close_agent")
    if denied:
        return denied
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

    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    if session_row.get("archived"):
        done = (
            f"stopped {stopped_count} running execution(s) and already archived"
            if stopped_count else "already archived"
        )
    else:
        db.set_archived(target_sid, True)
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
    from openprogram.programs.tools.agents.agent._ownership import (
        check_job_ownership,
        check_session_ownership,
    )
    from openprogram.runtime.context.session_database import default_db
    ident = (target or "").strip()
    if not ident:
        return ("[close_agent error] `target` is required — an execution_id or an "
                "address from list_agents.")
    cur = current_session_id() or ""
    db = default_db()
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
        if cur and target_sid == cur and tip in _caller_active_branch_heads(db, cur):
            return (
                "[close_agent error] cannot close or archive your own active "
                "branch — pass a child branch address, execution_id, or another "
                "session instead."
            )
        sess = _session_meta(db, target_sid) or {}
        denied = check_session_ownership(target_sid, "close_agent")
        if denied and not _started_branch(target_sid, str(tip)):
            return denied
        # Only the whole conversation's work is stopped with its selected branch,
        # and only by a caller that may close the conversation.
        branch_only = bool(denied or target_sid == cur or (sess.get("head_id") and tip != sess.get("head_id")))
        if stop_only:
            try:
                if branch_only:
                    stopped_count, denied = _cancel_branch_jobs(target_sid, str(tip), reason=reason)
                    if denied:
                        return denied
                else:
                    stopped_count = _cancel_session_work(target_sid)
            except Exception as exc:  # noqa: BLE001
                return f"[close_agent error] {type(exc).__name__}: {exc}"
            state = (
                f"stopped {stopped_count} running execution(s) (kept active)"
                if stopped_count else "was already idle (kept active)"
            )
            return f"[close_agent] {target_sid}:{tip}: {state}."
        stopped = ""
        try:
            if branch_only:
                branch_stopped, denied = _cancel_branch_jobs(target_sid, str(tip), reason=reason)
                if denied:
                    return denied
                if branch_stopped:
                    stopped = "stopped and "
            elif _cancel_session_work(target_sid):
                stopped = "stopped and "
        except Exception:
            _log.debug("cancel before archive failed for %s:%s", target_sid, tip, exc_info=True)
        out = _archive_agent_impl(f"{target_sid}:{tip}", reason)
        if stopped and out.startswith("[archive_agent] archived "):
            out = out.replace("[archive_agent] archived ", "[close_agent] stopped and archived ", 1)
        return out.replace("[archive_agent", "[close_agent", 1)

    denied = check_job_ownership(job.id, "close_agent")
    if denied:
        return denied
    from openprogram.runtime.jobs.runner.shared import _turn_head_id
    job_tip = job.head_id or _turn_head_id(getattr(runner, "_execution_store", None), job.id, None)
    if cur and job.parent_session_id == cur and job_tip and job_tip in _caller_active_branch_heads(db, cur):
        return (
            "[close_agent error] cannot close or archive your own active "
            "branch — pass a child branch address or another session instead."
        )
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
    tip = job.head_id or job_tip
    # A message sent to another conversation ran on a branch that is not the sender's to retire.
    if tip and (job.creates_agent or check_session_ownership(job.parent_session_id, "close_agent") is None):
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
