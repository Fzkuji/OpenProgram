"""Search within the shown conversation and across past sessions."""
from __future__ import annotations

import json

from .load import _session_io


async def handle_search_session(ws, cmd: dict) -> None:
    """Find text in the conversation this connection is showing.

    Each match's ``id`` is a row of the branch, which a page read accepts as
    ``history_around``.
    """
    from openprogram.interfaces.server.transcript import reader
    from openprogram.interfaces.server.transcript.turn_index import get_view
    from openprogram.interfaces.server.ws_errors import OperationError
    from openprogram.runtime.context.session_database import default_db
    session_id = cmd.get("session_id")
    query = cmd.get("query")
    if not isinstance(query, str) or len(query) > _SEARCH_QUERY_MAX:
        raise OperationError("invalid_request", scope="session")
    db = default_db()
    if not await _session_io(db.get_session, session_id):
        raise OperationError("invalid_request", scope="session")
    view = await _session_io(get_view, db, session_id)
    matches = await _session_io(reader.search, db, view, query.strip())
    await ws.send_text(json.dumps({"type": "session_search_results", "data": {
        "id": session_id, "query": query, "matches": matches, "total": sum(m["count"] for m in matches),
        "request_id": cmd.get("request_id"), "action": "search_session",
    }}, ensure_ascii=False, default=str))


_SEARCH_QUERY_MAX = 500


def superseded(ws, cmd: dict) -> bool:
    """Whether a newer query of the same field arrived (``websocket_dispatch._note_search``)."""
    latest = getattr(ws, "_latest_searches", None)
    scope = cmd.get("search_scope")
    return bool(latest) and isinstance(scope, str) and latest.get(scope, cmd) is not cmd


def _extract_snippet(content: str, query: str, max_len: int = 140) -> str:
    """Return a whitespace-collapsed snippet centered around the match."""
    collapsed = " ".join((content or "").split())
    if not collapsed:
        return ""
    if len(collapsed) <= max_len:
        return collapsed
    low = collapsed.lower()
    idx = low.find((query or "").strip().lower())
    if idx < 0:
        for tok in (query or "").strip().split():
            pos = low.find(tok.lower())
            if pos >= 0:
                idx = pos
                break
    if idx < 0:
        return collapsed[: max_len - 1] + "…"
    half = max_len // 3
    start = max(0, idx - half)
    end = start + max_len
    if end > len(collapsed):
        end = len(collapsed)
        start = max(0, end - max_len)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(collapsed) else ""
    return f"{prefix}{collapsed[start:end]}{suffix}"


async def handle_search_messages(ws, cmd: dict):
    """FTS5-backed search across past sessions (titles and/or message text)."""
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.context.session_database import default_db
    from .link_ref import parse_session_reference, resolve_external_source_session_ids
    from .listing import _project_member_ids, _project_names

    query = (cmd.get("query") or "").strip()
    agent_id_filter = cmd.get("agent_id") or None
    project_id_filter = (cmd.get("project_id") or "").strip() or None
    include_archived = cmd.get("include_archived")
    include_archived = True if include_archived is None else bool(include_archived)
    include_titles = bool(cmd.get("include_titles"))
    group_by_session = bool(cmd.get("group_by_session"))
    raw_limit = cmd.get("limit")
    limit = max(1, min(int(raw_limit), 200)) if isinstance(raw_limit, (int, float)) and not isinstance(raw_limit, bool) else 50
    raw_offset = cmd.get("offset")
    offset = max(0, int(raw_offset)) if isinstance(raw_offset, (int, float)) and not isinstance(raw_offset, bool) else 0
    request_id = cmd.get("request_id")

    stopped = False

    def replaced() -> bool:
        """Asked while the search runs; it stops once this is true."""
        nonlocal stopped
        stopped = stopped or superseded(ws, cmd)
        return stopped

    if not query or replaced():
        await ws.send_text(json.dumps({
            "type": "search_results",
            "data": {
                "query": query,
                "results": [],
                "total": 0,
                "has_more": False,
                "next_offset": None,
                "action": "search_messages",
                # Not "nothing found": a newer query of the same field replaced it.
                **({"superseded": True} if query else {}),
                **({"request_id": request_id} if request_id is not None else {}),
            },
        }, default=str))
        return

    db = default_db()
    project_name = _project_names()
    allowed_ids = _project_member_ids(project_id_filter) if project_id_filter else None

    def _run_search() -> tuple[list[dict], bool, int]:
        # Filtering and grouping happen in the search: done here, on the newest
        # hits only, one long agent run would hide every other session.
        scope = {"agent_id": agent_id_filter, "session_ids": allowed_ids, "include_archived": include_archived}
        hits, index_pending = [], 0
        try:
            hits = (db.search_sessions(query, cancelled=replaced, **scope) if group_by_session
                    else db.search_messages(query, cancelled=replaced, limit=offset + limit + 1, **scope))
            index_pending = db.unindexed_count(**scope)
        except Exception as e:
            _s._log(f"[search] failed: {e}")

        meta_cache: dict[str, dict] = {}

        def _sess_meta(sid: str) -> dict:
            if sid not in meta_cache:
                meta_cache[sid] = db.listed_session(sid) or db.get_session(sid) or {}
            return meta_cache[sid]

        results: list[dict] = []
        ref = parse_session_reference(query)
        if ref is not None:
            direct_ids: list[str] = [ref.session_id]
            if ref.explicit_link or len(ref.session_id) >= 6:
                for ext_sid in resolve_external_source_session_ids(ref.session_id):
                    if ext_sid not in direct_ids:
                        direct_ids.append(ext_sid)
            for cand_id in direct_ids:
                if allowed_ids is not None and cand_id not in allowed_ids:
                    continue
                sess = _sess_meta(cand_id)
                if not sess:
                    continue
                if agent_id_filter is not None and sess.get("agent_id") != agent_id_filter:
                    continue
                archived = bool(sess.get("archived"))
                if not include_archived and archived:
                    continue
                title = (sess.get("title") or "").strip()
                raw_preview = (sess.get("preview") or "").strip()
                ts = sess.get("updated_at") or sess.get("created_at") or 0
                results.append({
                    "session_id": cand_id,
                    "session_title": title or raw_preview or cand_id,
                    "session_source": sess.get("source") or "",
                    "message_id": ref.message_id if cand_id == ref.session_id else None,
                    "role": None,
                    "preview": raw_preview[:120] + ("…" if len(raw_preview) > 120 else ""),
                    "content": "",
                    "timestamp": ts,
                    "updated_at": ts,
                    "archived": archived,
                    "project": project_name(sess.get("project_id")),
                    "channel": sess.get("channel") or None,
                    "harness": sess.get("harness") or None,
                    "match_kind": "link",
                })

        for h in hits:
            sid = h.get("session_id") or ""
            if not sid:
                continue
            sess = _sess_meta(sid)
            results.append({
                "session_id": sid,
                "session_title": h.get("session_title") or sess.get("title") or sid,
                "session_source": h.get("session_source") or sess.get("source") or "",
                "message_id": h.get("id"),
                "role": h.get("role"),
                "preview": "",
                "content": h.get("content") or "",
                "timestamp": h.get("timestamp"),
                "updated_at": sess.get("updated_at") or sess.get("created_at") or h.get("timestamp") or 0,
                "archived": bool(sess.get("archived")),
                "project": project_name(sess.get("project_id")),
                "channel": sess.get("channel") or None,
                "harness": sess.get("harness") or None,
                "match_kind": "message",
            })

        if include_titles:
            from openprogram.interfaces.server.remote_machines.links import remote_session_rows
            from openprogram.interfaces.server.remote_machines.mesh_bridge import mesh_remote_session_rows

            q_low = query.lower()
            local_rows = db.list_sessions(limit=10_000, agent_id=agent_id_filter, include_archived=include_archived)
            local_ids = {str(r.get("id") or "") for r in local_rows if r.get("id")}
            legacy_rows = remote_session_rows(local_ids)
            local_ids.update(str(r.get("id") or "") for r in legacy_rows if r.get("id"))
            for row in [*local_rows, *legacy_rows, *mesh_remote_session_rows(local_ids)]:
                sid = row.get("id") or ""
                if not sid:
                    continue
                if allowed_ids is not None and sid not in allowed_ids:
                    continue
                if agent_id_filter is not None and row.get("agent_id") != agent_id_filter:
                    continue
                archived = bool(row.get("archived"))
                if not include_archived and archived:
                    continue
                title = (row.get("title") or "").strip()
                raw_preview = (row.get("preview") or "").strip()
                proj = row.get("project") or project_name(row.get("project_id"))
                channel = row.get("channel") or ""
                hay = f"{title} {raw_preview} {proj} {channel} {sid}".lower()
                ref_match = ref is not None and sid.lower() == ref.session_id.lower()
                if q_low not in hay and not ref_match:
                    continue
                ts = row.get("updated_at") or row.get("created_at") or 0
                entry: dict = {
                    "session_id": sid,
                    "session_title": title or raw_preview or sid,
                    "session_source": row.get("source") or "",
                    "message_id": ref.message_id if ref_match and ref is not None else None,
                    "role": None,
                    "preview": _extract_snippet(raw_preview, query, max_len=120) if raw_preview else "",
                    "content": "",
                    "timestamp": ts,
                    "updated_at": ts,
                    "archived": archived,
                    "project": proj,
                    "channel": row.get("channel") or None,
                    "harness": row.get("harness") or None,
                    "match_kind": "link" if ref_match else "title",
                }
                if row.get("machine_id"):
                    entry["machine_id"] = row["machine_id"]
                results.append(entry)

        if group_by_session:
            priority = {"link": 3, "message": 2, "title": 1}
            by_session: dict[str, dict] = {}
            for item in results:
                sid = item["session_id"]
                prev = by_session.get(sid)
                if prev is None:
                    by_session[sid] = item
                elif priority.get(item.get("match_kind") or "", 0) > priority.get(prev.get("match_kind") or "", 0):
                    by_session[sid] = item
            ordered = list(by_session.values())
            ordered.sort(
                key=lambda r: (
                    1 if r.get("match_kind") == "link" else 0,
                    float(r.get("updated_at") or r.get("timestamp") or 0),
                ),
                reverse=True,
            )
        else:
            ordered = results

        page = ordered[offset : offset + limit]
        for item in page:
            if item["match_kind"] == "message":
                # Clients draw the snippet; the message itself can be a megabyte.
                item["preview"] = _extract_snippet(item["content"], query)
                item["content"] = ""
        has_more = len(ordered) > offset + limit
        return page, has_more, index_pending

    results, has_more, index_pending = await _session_io(_run_search)
    await ws.send_text(json.dumps({
        "type": "search_results",
        "data": {
            "query": query,
            "results": results,
            "total": len(results),
            "has_more": has_more,
            "next_offset": (offset + len(results)) if has_more else None,
            "action": "search_messages",
            # Conversations whose messages the index does not have yet.
            **({"index_pending": index_pending} if index_pending else {}),
            # Stopped before its end: what it found is not the answer.
            **({"superseded": True} if stopped else {}),
            **({"request_id": request_id} if request_id is not None else {}),
        },
    }, ensure_ascii=False, default=str))
