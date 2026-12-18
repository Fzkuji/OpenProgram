"""The sidebar session list: build, broadcast and reply."""
from __future__ import annotations

import json
from typing import Callable, Iterable


def _project_names() -> Callable[[str], str]:
    """``session id -> project name``, the home folder's for a session in no
    project, so grouping by project never leaves an "Ungrouped" bucket. One
    look-up per session, whatever the number of sessions."""
    try:
        from openprogram.state.store.project import project_store as _ps
        default_name = _ps.get_default_project().name or "Home"
        return lambda session_id: _ps.project_name_for_session(session_id) or default_name
    except Exception:
        return lambda _session_id: ""


def _project_member_ids(project_id: str, all_rows: list[dict] | None = None) -> set[str] | None:
    """Return all session IDs belonging to ``project_id`` (with default fallback), or None if unknown."""
    try:
        from openprogram.interfaces.server.remote_machines.links import remote_projects, split_project_key
        from openprogram.state.store.project import project_store as _ps

        remote_split = split_project_key(project_id)
        if remote_split is not None:
            from openprogram.interfaces.server.remote_machines.mesh_bridge import mesh_remote_projects

            for rp in [*remote_projects(set()), *mesh_remote_projects(set())]:
                if rp.get("id") == project_id:
                    return set(rp.get("session_ids") or [])
            return set()

        projects = _ps.list_projects()
        target = next((p for p in projects if p.id == project_id), None)
        if target is None:
            return None
        owned = set(target.session_ids or [])
        if target.is_default:
            claimed = {sid for p in projects if not p.is_default for sid in (p.session_ids or [])}
            source_rows = all_rows if all_rows is not None else _all_db_rows()
            return {r["id"] for r in source_rows if r.get("id") and (r["id"] in owned or r["id"] not in claimed)}
        return owned
    except Exception:
        return None


def _all_db_rows() -> list[dict]:
    from openprogram.runtime.context.session_database import default_db
    return default_db().list_sessions(limit=10_000, include_archived=True)


def _format_session_row(
    row: dict,
    project_name: Callable[[str], str],
    app_activity_fn,
) -> dict | None:
    sid = row.get("id", "")
    if not sid:
        return None
    title = (row.get("title") or "").strip()
    preview = (row.get("preview") or "").strip()
    if title in ("", "New conversation", "Untitled") and preview:
        title = preview
    if not title and not preview:
        return None
    # The registry keeps ``origin``; a conversation read from its own meta has ``imported_from``.
    imported = row.get("imported_from")
    origin = row["origin"] if "origin" in row else (
        (imported.get("agent") or None) if isinstance(imported, dict) else None)
    return {
        "id": sid,
        "title": title or sid,
        "created_at": row.get("created_at") or 0,
        "updated_at": row.get("updated_at") or row.get("created_at") or 0,
        "agent_id": row.get("agent_id"),
        "source": row.get("source"),
        # The agent a conversation was brought in from (``codex``), also when it was
        # imported by hand and its ``source`` says only ``import``.
        "origin": origin,
        "peer_display": row.get("peer_display"),
        "channel": row.get("channel"),
        "harness": row.get("harness") or None,
        "model": row.get("model_override") if row.get("harness") else None,
        "account_id": row.get("account_id"),
        "peer": row.get("peer_id"),
        "preview": preview or None,
        "pinned": bool(row.get("pinned")),
        "archived": bool(row.get("archived")),
        "group": row.get("group") or "",
        "status": row.get("status") or "",
        "unread": bool(row.get("unread")),
        "sort_at": row.get("sort_at") or 0,
        "sort_since": row.get("sort_since") or 0,
        "project": project_name(sid),
        # Being answered in its own app now (the Claude app, Codex): what it is doing.
        "app_activity": app_activity_fn(sid),
    }


def _running_session_ids() -> set[str]:
    try:
        from openprogram.interfaces.server import server as _s
        with _s._running_tasks_lock:
            return set(_s._running_tasks.keys())
    except Exception:
        return set()


def _is_priority_row(row: dict, running_ids: set[str]) -> bool:
    return bool(
        row.get("pinned")
        or row.get("unread")
        or row.get("status") == "needs_input"
        or row.get("app_activity")
        or row.get("id") in running_ids
    )


def build_session_row(session_id: str) -> dict | None:
    """One conversation's row of the sidebar list, as the list itself has it.
    Costs the same however many conversations there are. One this process's
    registry does not have yet (another process made it) is read from its
    own files."""
    if not session_id:
        return None
    from openprogram.runtime.context.session_database import default_db
    from openprogram.interfaces.server.server_runtime.app_activity import current as app_activity

    database = default_db()
    row = database.listed_session(session_id) or database.get_session(session_id)
    return _format_session_row(row, _project_names(), app_activity) if row else None


def broadcast_session_upsert(session_id: str) -> None:
    """Broadcast a single up-to-date session summary row (create or activity bump)."""
    row = build_session_row(session_id)
    if row is None:
        return
    from openprogram.interfaces.server import server as _s
    _s._broadcast(json.dumps({"type": "session_updated", "data": row}, default=str))


#: More conversations than this changed at once go to the clients as one list.
_ROWS_AT_ONCE = 20


def broadcast_sessions_changed(session_ids: Iterable[str]) -> None:
    """Tell every client how each of these conversations now stands in the list: a frame
    each, or the whole list once when they are many."""
    changed = {session_id for session_id in session_ids if session_id}
    if len(changed) > _ROWS_AT_ONCE:
        broadcast_sessions_list()
        return
    for session_id in changed:
        broadcast_session_upsert(session_id)


def build_sessions_page(
    *,
    local_only: bool = False,
    include_archived: bool = True,
    limit: int | None = None,
    before_ts: float | None = None,
    exclude_ids: list[str] | set[str] | None = None,
    project_id: str | None = None,
) -> dict:
    """Build a full or Telegram-style cursor-paged session list payload.

    Returns ``rows``, ``has_more``, ``next_cursor``, ``archived_count``,
    and ``total_active``.
    """
    from openprogram.interfaces.server.server_runtime.app_activity import current as app_activity

    project_name = _project_names()
    rows = _all_db_rows()
    conv_list: list[dict] = []
    for row in rows:
        formatted = _format_session_row(row, project_name, app_activity)
        if formatted is not None:
            conv_list.append(formatted)
    if not local_only:
        from openprogram.interfaces.server.remote_machines.links import remote_session_rows
        from openprogram.interfaces.server.remote_machines.mesh_bridge import mesh_remote_session_rows

        seen_ids = {row["id"] for row in conv_list}
        legacy_rows = remote_session_rows(seen_ids)
        seen_ids.update(str(r["id"]) for r in legacy_rows if r.get("id"))
        conv_list += [*legacy_rows, *mesh_remote_session_rows(seen_ids)]
    conv_list.sort(key=lambda c: c.get("updated_at") or 0, reverse=True)

    archived_count = sum(1 for c in conv_list if c.get("archived"))
    total_active = len(conv_list) - archived_count

    pool = conv_list if include_archived else [c for c in conv_list if not c.get("archived")]
    if project_id:
        members = _project_member_ids(project_id, all_rows=rows)
        if members is not None:
            pool = [c for c in pool if c["id"] in members]

    if limit is None:
        return {
            "rows": pool,
            "has_more": False,
            "next_cursor": None,
            "archived_count": archived_count,
            "total_active": total_active,
        }

    clamped_limit = max(1, min(int(limit), 10_000))
    excluded = set(exclude_ids or ())

    if before_ts is None:
        running_ids = _running_session_ids()
        priority = [c for c in pool if _is_priority_row(c, running_ids)]
        priority_ids = {c["id"] for c in priority}
        non_priority = [c for c in pool if c["id"] not in priority_ids]
        take_regular = max(0, clamped_limit - len(priority))
        taken_regular = non_priority[:take_regular]
        taken_ids = priority_ids | {c["id"] for c in taken_regular}
        page = [c for c in pool if c["id"] in taken_ids]
        has_more = len(non_priority) > len(taken_regular)
        if not has_more:
            next_cursor = None
        elif taken_regular:
            next_cursor = taken_regular[-1].get("updated_at") or 0
        else:
            # All slots were filled by priority rows; start next page at newest regular row.
            next_cursor = (non_priority[0].get("updated_at") or 0) + 0.001
        return {
            "rows": page,
            "has_more": has_more,
            "next_cursor": next_cursor,
            "archived_count": archived_count,
            "total_active": total_active,
        }

    older = [
        c for c in pool
        if (c.get("updated_at") or 0) <= before_ts and c["id"] not in excluded
    ]
    page = older[:clamped_limit]
    has_more = len(older) > clamped_limit
    next_cursor = (page[-1].get("updated_at") or 0) if (has_more and page) else None
    return {
        "rows": page,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "archived_count": archived_count,
        "total_active": total_active,
    }


def build_sessions_list(*, local_only: bool = False) -> list[dict]:
    """Build the full sidebar session list payload from the registry.

    Shared by ``handle_list_sessions`` (per-client reply) and callers that
    still require a full snapshot. Each connected remote OpenProgram machine's
    conversations follow, marked with its ``machine_id``
    (``remote_machines.links``), unless ``local_only``: what another
    computer asks for, so two paired computers never list each other's
    lists back.
    """
    return build_sessions_page(local_only=local_only, include_archived=True)["rows"]


def broadcast_sessions_list() -> None:
    """Broadcast the prioritized page-1 session list to every connected client."""
    from openprogram.interfaces.server import server as _s
    page = build_sessions_page(include_archived=False, limit=150)
    _s._broadcast(json.dumps({
        "type": "sessions_list",
        "data": page["rows"],
        "has_more": page["has_more"],
        "next_cursor": page["next_cursor"],
        "archived_count": page["archived_count"],
        "total_active": page["total_active"],
        "include_archived": False,
        "broadcast": True,
    }, default=str))


async def handle_list_sessions(ws, cmd: dict):
    """List sessions from registry (pure memory, no disk I/O)."""
    local_only = cmd.get("local_only") is True
    include_archived = cmd.get("include_archived")
    if include_archived is None:
        include_archived = True
    else:
        include_archived = bool(include_archived)
    raw_limit = cmd.get("limit")
    limit = int(raw_limit) if isinstance(raw_limit, (int, float)) and not isinstance(raw_limit, bool) else None
    raw_before = cmd.get("before_ts")
    before_ts = float(raw_before) if isinstance(raw_before, (int, float)) and not isinstance(raw_before, bool) else None
    exclude_ids = cmd.get("exclude_ids") if isinstance(cmd.get("exclude_ids"), list) else None
    project_id = (cmd.get("project_id") or "").strip() or None

    page = build_sessions_page(
        local_only=local_only,
        include_archived=include_archived,
        limit=limit,
        before_ts=before_ts,
        exclude_ids=[str(x) for x in exclude_ids] if exclude_ids else None,
        project_id=project_id,
    )
    payload: dict = {
        "type": "sessions_list",
        "data": page["rows"],
        "append": bool(before_ts is not None or project_id is not None),
        "has_more": page["has_more"],
        "next_cursor": page["next_cursor"],
        "archived_count": page["archived_count"],
        "total_active": page["total_active"],
        "include_archived": include_archived,
        "local_only": local_only,
        "project_id": project_id,
    }
    if cmd.get("request_id") is not None:
        payload["request_id"] = cmd.get("request_id")
    await ws.send_text(json.dumps(payload, default=str))
