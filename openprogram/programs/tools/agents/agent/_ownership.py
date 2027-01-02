"""Which executions and conversations the current agent may manage."""
from __future__ import annotations

import logging
from typing import Optional

_log = logging.getLogger(__name__)


def _caller_is_owner_orchestrator(sid: str) -> bool:
    """True when ``sid`` runs as an owner-tier orchestrator Agent
    (e.g. ``session-manager``, ``planner``, ``chief-of-staff``, ``butler``)."""
    try:
        from openprogram.runtime.jobs.chain_budgets import ORCHESTRATOR_AGENTS
        from openprogram.state.authority import normalize_authority
    except Exception:
        return False

    # Reject paired/non-owner speakers immediately if turn context or message
    # authority says non-owner.
    active_agent: str | None = None
    try:
        from openprogram.runtime.agent.turns.request import get_turn_request
        req = get_turn_request()
        if req is not None:
            auth = normalize_authority(req)
            if auth and auth.get("authority_tier") != "owner":
                return False
            active_agent = getattr(req, "agent_id", None)
    except Exception:
        _log.debug("failed checking turn request authority for %s", sid, exc_info=True)

    try:
        from openprogram.state.store import _current_turn_id
        turn_id = _current_turn_id.get()
        if turn_id:
            from openprogram.runtime.permissions.authority import authority_from_message
            auth = authority_from_message(sid, str(turn_id))
            if auth and auth.get("authority_tier") != "owner":
                return False
    except Exception:
        _log.debug("failed checking message authority for %s", sid, exc_info=True)

    try:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store.session.branch_config import (
            BranchConfigConflict,
            config_for_branch,
        )
        db = default_db()
        getter = getattr(db, "get_session_meta", None)
        meta = (getter(sid) if callable(getter) else db.get_session(sid)) or {}
        if not active_agent:
            try:
                cfg = config_for_branch(meta, meta.get("active_branch_id"))
                active_agent = cfg.get("agent_id") or meta.get("agent_id")
            except (BranchConfigConflict, Exception):
                active_agent = meta.get("agent_id")
    except Exception:
        _log.debug("failed resolving active_agent for %s", sid, exc_info=True)

    return bool(active_agent and str(active_agent) in ORCHESTRATOR_AGENTS)


def _session_in_ancestors(sid: str, ancestors) -> bool:
    for entry in ancestors or ():
        text = str(entry or "")
        if text == sid or text.partition(":")[0] == sid:
            return True
    return False


def _starter_of(session_id: str) -> str | None:
    """The conversation that started ``session_id``, or None when a person did.

    It is recorded when the conversation is created. One from before that was
    recorded is known by its first Job: a new agent, without earlier context,
    that answers to another conversation. A fork into an existing conversation
    and a message sent to it start neither."""
    try:
        from openprogram.runtime.context.session_database import default_db
        getter = getattr(default_db(), "get_session_meta", None)
        meta = (getter(session_id) if callable(getter) else None) or {}
        if meta.get("spawned_from_session"):
            return str(meta["spawned_from_session"])
    except Exception:
        _log.debug("failed reading spawned_from_session for %s", session_id, exc_info=True)
    try:
        from openprogram.runtime.jobs.store import stored_jobs
        for job in reversed(stored_jobs(session_id).jobs):
            if (job.creates_agent and job.context_mode == "clean" and job.parent_session_id == session_id
                    and job.caller_session_id and job.caller_session_id != session_id):
                return str(job.caller_session_id)
    except Exception:
        _log.debug("failed scanning stored_jobs for %s", session_id, exc_info=True)
    return None


def _session_started_by(caller_sid: str, target_sid: str | None) -> bool:
    """Whether ``target_sid`` is ``caller_sid``, or was started by it or by a
    conversation it started."""
    node = target_sid
    seen: set[str] = set()
    while caller_sid and node and node not in seen and len(seen) < 64:
        if node == caller_sid:
            return True
        seen.add(node)
        node = _starter_of(node)
    return False


def check_session_ownership(session_id: str, tool: str) -> Optional[str]:
    """Return an error when the current agent may not stop or archive the
    conversation ``session_id``: it did not start it and is no orchestrator."""
    try:
        from openprogram.runtime.execution.run_control.binding import (
            _current_session_id,
        )
        sid = _current_session_id.get(None)
    except Exception:
        sid = None
    if not sid or _session_started_by(sid, session_id) or _caller_is_owner_orchestrator(sid):
        return None
    return (
        f"[{tool} error] {session_id} was not started by this conversation. {tool} reaches what this "
        "conversation started; an orchestrator Agent such as Session Manager reaches any. Otherwise "
        "ask the user to do it in the App."
    )


def _lookup_parent_job(runner, pid: str, candidate_sessions: tuple[str | None, ...]):
    parent = runner.get_job(pid)
    if parent is not None:
        return parent
    try:
        from openprogram.runtime.jobs.store import load_job
        for csid in candidate_sessions:
            if csid:
                loaded = load_job(csid, pid)
                if loaded is not None:
                    return loaded
    except Exception:
        _log.debug("failed loading parent job %s", pid, exc_info=True)
    return None


def check_job_ownership(job_id: str, tool: str) -> Optional[str]:
    """Return an error when the current agent may not manage ``job_id``."""
    try:
        from openprogram.runtime.execution.run_control.binding import (
            _current_session_id,
        )
        sid = _current_session_id.get(None)
    except Exception:
        sid = None
    if not sid:
        return None
    from openprogram.runtime.jobs import get_runner
    runner = get_runner()
    job = runner.get_job(job_id)
    if job is None:
        return None
    if _caller_is_owner_orchestrator(sid):
        return None
    try:
        from openprogram.runtime.jobs.runner import _current_job_id
        cur_tid = _current_job_id.get()
    except Exception:
        cur_tid = None
    node = job
    seen: set[str] = set()
    for _ in range(64):
        if sid in (node.parent_session_id, node.caller_session_id):
            return None
        if _session_in_ancestors(sid, getattr(node, "chain_ancestors", None)):
            return None
        if _session_started_by(sid, node.parent_session_id) or _session_started_by(sid, node.caller_session_id):
            return None
        pid = node.parent_job_id
        if not pid or pid in seen:
            break
        if pid == cur_tid:
            return None
        seen.add(pid)
        parent = _lookup_parent_job(
            runner,
            pid,
            (node.caller_session_id, node.parent_session_id, sid),
        )
        if parent is None:
            break
        node = parent
    return f"[{tool} error] job {job_id} was not dispatched by this session"


__all__ = ["check_job_ownership", "check_session_ownership"]
