"""Ownership checks for background execution resource tools."""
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


def _spawned_by_session(caller_sid: str, target_sid: str | None) -> bool:
    if not caller_sid or not target_sid:
        return False
    if caller_sid == target_sid:
        return True
    try:
        from openprogram.runtime.context.session_database import default_db
        db = default_db()
        getter = getattr(db, "get_session_meta", None)
        meta = (getter(target_sid) if callable(getter) else None) or {}
        if meta.get("spawned_from_session") == caller_sid:
            return True
    except Exception:
        _log.debug("failed reading spawned_from_session for %s", target_sid, exc_info=True)
    try:
        from openprogram.runtime.jobs.store import stored_jobs
        for j in stored_jobs(caller_sid).jobs:
            if j.creates_agent and j.parent_session_id == target_sid:
                return True
    except Exception:
        _log.debug("failed scanning stored_jobs for %s", caller_sid, exc_info=True)
    return False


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
        if _spawned_by_session(sid, node.parent_session_id) or _spawned_by_session(sid, node.caller_session_id):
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


__all__ = ["check_job_ownership"]
