"""Batch session lifecycle actions and safe auto-archive helpers."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Callable, Iterable, Sequence

from openprogram.state.store.session.conversation_work import run_for_conversation

from .lifecycle import _close_browser_tabs, _remove_conversation_instances

_log = logging.getLogger(__name__)

_DAY_SECONDS = 86400.0
_BATCH_FLAG_KEYS = ("pinned", "archived", "unread", "group")


def _running_session_ids() -> set[str]:
    from openprogram.interfaces.server import server as _s

    with _s._running_tasks_lock:
        return {sid for sid in _s._running_tasks if sid}


def _projects_changed(project_id: str | None = None) -> None:
    try:
        from openprogram.interfaces.server.websocket_actions.project import _projects_changed as emit

        emit(project_id)
    except Exception:
        _log.debug("projects_changed broadcast failed", exc_info=True)


def has_active_always_on_goal(session_id: str) -> bool:
    """Return True if the session has an enabled always-on agent with active Goal work."""
    try:
        from openprogram.runtime.conversation.always_on.runtime import (
            _standing_work,
            agent_for_session,
        )

        spec = agent_for_session(session_id)
        if spec is None or not bool((spec.always_on or {}).get("enabled")):
            return False
        work = _standing_work()
        return work is not None and work.summary(session_id) is not None
    except Exception:
        _log.debug("always-on goal check failed for %s", session_id, exc_info=True)
        return False


def _current_app_activity(session_id: str) -> Any:
    try:
        from openprogram.interfaces.server.server_runtime.app_activity import current as app_activity
        return app_activity(session_id)
    except Exception:
        return None


def _row_activity_ts(row: dict[str, Any]) -> float:
    return max(float(row.get("updated_at") or 0.0), float(row.get("created_at") or 0.0))


def _is_protected_row(
    row: dict[str, Any],
    *,
    running_ids: Iterable[str] = (),
    current_session_id: str | None = None,
    goal_checker: Callable[[str], bool] | None = None,
    app_activity_checker: Callable[[str], Any] | None = None,
) -> bool:
    sid = row.get("id")
    if not sid or sid == current_session_id:
        return True
    if (
        row.get("pinned")
        or row.get("unread")
        or row.get("needs_input")
        or row.get("status") == "needs_input"
        or row.get("app_activity")
    ):
        return True
    if sid in running_ids:
        return True
    if (app_activity_checker or _current_app_activity)(sid):
        return True
    checker = goal_checker or has_active_always_on_goal
    return bool(checker(sid))


def is_stale_archive_eligible(
    row: dict[str, Any],
    *,
    cutoff_ts: float,
    running_ids: Iterable[str] = (),
    current_session_id: str | None = None,
    goal_checker: Callable[[str], bool] | None = None,
    app_activity_checker: Callable[[str], Any] | None = None,
) -> bool:
    """Return True if an unarchived session row is old enough and safe to archive."""
    if not row.get("id") or row.get("archived"):
        return False
    ts = _row_activity_ts(row)
    if ts <= 0.0 or ts >= cutoff_ts:
        return False
    return not _is_protected_row(
        row,
        running_ids=running_ids,
        current_session_id=current_session_id,
        goal_checker=goal_checker,
        app_activity_checker=app_activity_checker,
    )


def _dedupe_ids(session_ids: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in session_ids:
        if not isinstance(raw, str):
            continue
        sid = raw.strip()
        if sid and sid not in seen:
            seen.add(sid)
            ordered.append(sid)
    return ordered


def select_stale_candidates(
    rows: Sequence[dict[str, Any]],
    *,
    cutoff_ts: float,
    running_ids: set[str] | frozenset[str],
    current_session_id: str | None = None,
    goal_checker: Callable[[str], bool] | None = None,
    app_activity_checker: Callable[[str], Any] | None = None,
) -> tuple[list[str], int]:
    """Partition old unarchived rows into ``(eligible_ids, protected_count)``."""
    eligible: list[str] = []
    protected = 0
    for row in rows:
        if not row.get("id") or row.get("archived"):
            continue
        ts = _row_activity_ts(row)
        if ts <= 0.0 or ts >= cutoff_ts:
            continue
        if _is_protected_row(
            row,
            running_ids=running_ids,
            current_session_id=current_session_id,
            goal_checker=goal_checker,
            app_activity_checker=app_activity_checker,
        ):
            protected += 1
        else:
            eligible.append(row["id"])
    return eligible, protected


async def batch_update_sessions(
    session_ids: Sequence[str],
    *,
    fields: dict[str, Any],
    sync_external: bool = True,
    project_id: str | None = None,
    emit_projects_changed: bool = True,
    raise_on_error: bool = False,
    completed_ids: list[str] | None = None,
) -> list[str]:
    """Update flags on multiple sessions and broadcast one coalesced batch frame."""
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.context.session_database import default_db

    ordered = _dedupe_ids(session_ids)
    clean_fields = {k: fields[k] for k in _BATCH_FLAG_KEYS if k in fields}
    if not ordered or not clean_fields:
        return []

    db = default_db()
    updated_ids: list[str] = completed_ids if completed_ids is not None else []
    archive_transitions: list[tuple[str, bool]] = []
    has_archived = "archived" in clean_fields
    target_archived = bool(clean_fields.get("archived"))

    try:
        for sid in ordered:
            def _write(target_id: str = sid) -> tuple[bool, bool] | None:
                row = db.get_session(target_id)
                if not row:
                    return None
                was = bool(row.get("archived"))
                db.update_session(target_id, **clean_fields)
                return True, was

            try:
                res = await run_for_conversation(sid, _write)
            except Exception as exc:
                _s._log(f"[batch_update_sessions] {sid}: {exc}")
                if raise_on_error:
                    raise
                continue
            if res is None:
                continue
            _, was_archived = res
            updated_ids.append(sid)
            with _s._sessions_lock:
                if sid in _s._sessions:
                    _s._sessions[sid].update(clean_fields)
            if has_archived and target_archived:
                _close_browser_tabs(sid)
            if has_archived and target_archived != was_archived:
                archive_transitions.append((sid, target_archived))
    finally:
        if archive_transitions:
            from openprogram.runtime.conversation.always_on.runtime import archive_changed
            from openprogram.runtime.harnesses.archive_sync import schedule_sync

            for sid, flag in archive_transitions:
                await run_for_conversation(sid, archive_changed, sid, flag)
                if sync_external:
                    await run_for_conversation(sid, schedule_sync, sid, flag)

        if updated_ids:
            items = [{"id": sid, **clean_fields} for sid in updated_ids]
            _s._broadcast(json.dumps(
                {
                    "type": "sessions_batch_updated",
                    "data": {
                        "ids": updated_ids,
                        "patch": clean_fields,
                        "items": items,
                    },
                },
                default=str,
            ))
            if has_archived and emit_projects_changed:
                _projects_changed(project_id)
    return updated_ids


async def archive_sessions_batch(
    session_ids: Sequence[str],
    *,
    archived: bool = True,
    sync_external: bool = True,
    project_id: str | None = None,
    emit_projects_changed: bool = True,
    raise_on_error: bool = False,
    completed_ids: list[str] | None = None,
) -> list[str]:
    """Archive or unarchive multiple sessions with a single coalesced WS broadcast."""
    return await batch_update_sessions(
        session_ids,
        fields={"archived": bool(archived)},
        sync_external=sync_external,
        project_id=project_id,
        emit_projects_changed=emit_projects_changed,
        raise_on_error=raise_on_error,
        completed_ids=completed_ids,
    )


async def delete_sessions_batch(
    session_ids: Sequence[str],
    *,
    project_id: str | None = None,
) -> list[str]:
    """Stop active work, delete multiple sessions from disk, and broadcast one batch frame."""
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.context.session_database import default_db

    ordered = _dedupe_ids(session_ids)
    if not ordered:
        return []

    db = default_db()
    deleted_ids: list[str] = []

    for sid in ordered:
        with _s._deleting_sessions(sid):
            await run_for_conversation(
                sid,
                _s._stop_session_work,
                sid,
                reason="the target session was deleted",
            )
            with _s._sessions_lock:
                conv = _s._sessions.pop(sid, None)
            if conv:
                if conv.get("runtime") and hasattr(conv["runtime"], "close"):
                    try:
                        conv["runtime"].close()
                    except Exception:
                        _log.debug("closing runtime of session %s failed", sid, exc_info=True)
                _s._cleanup_session_resources(sid, conv)
            _s._follow_up_queues.pop(sid, None)
            with _s._running_tasks_lock:
                _s._running_tasks.pop(sid, None)
            try:
                await run_for_conversation(sid, db.delete_session, sid)
            except Exception as exc:
                _s._log(f"[batch_delete_sessions] {sid}: {exc}")
                continue
        _close_browser_tabs(sid)
        deleted_ids.append(sid)

    if deleted_ids:
        _remove_conversation_instances(*deleted_ids)
        _s._broadcast(json.dumps({
            "type": "sessions_batch_deleted",
            "data": {"session_ids": deleted_ids},
        }))
        _projects_changed(project_id)
    return deleted_ids


def _project_scope_ids(project_id: str) -> set[str]:
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.project import project_store as projects

    project = projects.get_project(project_id)
    if not project:
        raise ValueError("unknown project")
    scoped = {sid for sid in (project.session_ids or []) if sid}
    if project.is_default:
        claimed = {sid for p in projects.list_projects() for sid in (p.session_ids or [])}
        for row in default_db().list_sessions(limit=100_000, include_archived=True):
            sid = row.get("id")
            if sid and sid not in claimed:
                scoped.add(sid)
    return scoped


async def handle_archive_stale_sessions(ws, cmd: dict) -> None:
    """Preview or archive unarchived sessions inactive for older_than_days."""
    from openprogram.runtime.context.session_database import default_db

    project_id = cmd.get("project_id") or None
    dry_run = bool(cmd.get("dry_run"))
    current_session_id = cmd.get("current_session_id") or None
    try:
        older_than_days = int(cmd.get("older_than_days") or 30)
    except (TypeError, ValueError):
        older_than_days = 30
    older_than_days = max(1, older_than_days)

    cutoff_ts = time.time() - older_than_days * _DAY_SECONDS
    db = default_db()

    def _gather() -> tuple[list[str], int]:
        rows = db.list_sessions(limit=100_000, include_archived=False)
        if project_id:
            scoped = _project_scope_ids(project_id)
            rows = [r for r in rows if r.get("id") in scoped]
        return select_stale_candidates(
            rows,
            cutoff_ts=cutoff_ts,
            running_ids=_running_session_ids(),
            current_session_id=current_session_id,
        )

    result: dict[str, Any] = {
        "ok": False,
        "action": "archive_stale_sessions",
        "request_id": cmd.get("request_id"),
        "dry_run": dry_run,
        "older_than_days": older_than_days,
        "project_id": project_id,
        "count": 0,
        "protected_count": 0,
        "session_ids": [],
    }
    try:
        eligible_ids, protected_count = await asyncio.to_thread(_gather)
        result["protected_count"] = protected_count
        if dry_run:
            result["count"] = len(eligible_ids)
            result["session_ids"] = eligible_ids
        else:
            archived_ids = await archive_sessions_batch(
                eligible_ids,
                archived=True,
                sync_external=True,
                project_id=project_id,
            )
            result["count"] = len(archived_ids)
            result["session_ids"] = archived_ids
        result["ok"] = True
    except Exception as exc:
        result["error"] = str(exc)

    await ws.send_text(json.dumps({"type": "archive_stale_sessions_result", "data": result}))


async def _partition_and_forward_remote(ws, cmd: dict, session_ids: Sequence[str]) -> tuple[list[str], list[str]]:
    """Split ``session_ids`` into local vs remote owners and forward remote slices."""
    from openprogram.interfaces.server.remote_machines import forward as remote_forward, links

    local_ids: list[str] = []
    by_machine: dict[str, list[str]] = {}
    for sid in _dedupe_ids(session_ids):
        owner = links.owner_of(sid)
        if owner is None:
            local_ids.append(sid)
        else:
            by_machine.setdefault(owner, []).append(sid)

    forwarded_ids: list[str] = []
    for machine_id, remote_ids in by_machine.items():
        fwd_cmd = {**cmd, "session_ids": remote_ids}
        fwd_cmd.pop("request_id", None)
        try:
            if await remote_forward.forward(ws, fwd_cmd):
                forwarded_ids.extend(remote_ids)
        except Exception as exc:
            _log.debug("remote batch forward to %s failed: %s", machine_id, exc)
    return local_ids, forwarded_ids


async def handle_batch_update_sessions(ws, cmd: dict) -> None:
    """Apply flag updates (archived, pinned, unread, group) across multiple sessions."""
    raw_ids = cmd.get("session_ids")
    session_ids = raw_ids if isinstance(raw_ids, list) else []
    fields = {k: cmd[k] for k in _BATCH_FLAG_KEYS if k in cmd}
    result: dict[str, Any] = {
        "ok": False,
        "action": "batch_update_sessions",
        "request_id": cmd.get("request_id"),
        "session_ids": [],
        "fields": fields,
    }
    try:
        local_ids, forwarded_ids = await _partition_and_forward_remote(ws, cmd, session_ids)
        updated_ids = await batch_update_sessions(local_ids, fields=fields, sync_external=True) if local_ids else []
        result["session_ids"] = [*updated_ids, *forwarded_ids]
        result["ok"] = True
    except Exception as exc:
        result["error"] = str(exc)
    await ws.send_text(json.dumps({"type": "batch_update_sessions_result", "data": result}, default=str))


async def handle_batch_delete_sessions(ws, cmd: dict) -> None:
    """Delete multiple sessions cleanly in one coalesced batch operation."""
    raw_ids = cmd.get("session_ids")
    session_ids = raw_ids if isinstance(raw_ids, list) else []
    result: dict[str, Any] = {
        "ok": False,
        "action": "batch_delete_sessions",
        "request_id": cmd.get("request_id"),
        "session_ids": [],
    }
    try:
        local_ids, forwarded_ids = await _partition_and_forward_remote(ws, cmd, session_ids)
        deleted_ids = await delete_sessions_batch(local_ids) if local_ids else []
        result["session_ids"] = [*deleted_ids, *forwarded_ids]
        result["ok"] = True
    except Exception as exc:
        result["error"] = str(exc)
    await ws.send_text(json.dumps({"type": "batch_delete_sessions_result", "data": result}))


async def run_auto_archive_once() -> list[str]:
    """Run one background auto-archive pass according to user config."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.user import config as user_config

    cfg = user_config.read_config()
    sessions_cfg = cfg.get("sessions") if isinstance(cfg, dict) else {}
    if not isinstance(sessions_cfg, dict):
        return []
    try:
        days = int(sessions_cfg.get("auto_archive_after_days") or 0)
    except (TypeError, ValueError):
        days = 0
    if days <= 0:
        return []
    sync_external = bool(sessions_cfg.get("auto_archive_sync_external", False))
    cutoff_ts = time.time() - days * _DAY_SECONDS
    db = default_db()

    def _pick() -> list[str]:
        rows = db.list_sessions(limit=100_000, include_archived=False)
        eligible, _ = select_stale_candidates(
            rows,
            cutoff_ts=cutoff_ts,
            running_ids=_running_session_ids(),
        )
        return eligible

    eligible_ids = await asyncio.to_thread(_pick)
    if not eligible_ids:
        return []
    return await archive_sessions_batch(
        eligible_ids,
        archived=True,
        sync_external=sync_external,
    )


async def run_auto_archive_loop(
    stop_event: asyncio.Event,
    *,
    initial_delay_s: float = 60.0,
    interval_s: float = 3600.0,
) -> None:
    """Periodically auto-archive stale sessions until ``stop_event`` is set."""
    delay = initial_delay_s
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
            break
        except asyncio.TimeoutError:
            pass
        delay = interval_s
        try:
            await run_auto_archive_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.debug("background auto-archive pass failed", exc_info=True)


def auto_unarchive_session(session_id: str) -> bool:
    """Restore an archived session when new activity arrives on any surface."""
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    row = db.get_session(session_id)
    if not row or not row.get("archived"):
        return False
    db.update_session(session_id, archived=False)
    with _s._sessions_lock:
        if session_id in _s._sessions:
            _s._sessions[session_id]["archived"] = False
    from openprogram.runtime.conversation.always_on.runtime import archive_changed
    from openprogram.runtime.harnesses.archive_sync import schedule_sync

    archive_changed(session_id, False)
    schedule_sync(session_id, False)
    _projects_changed()
    return True
