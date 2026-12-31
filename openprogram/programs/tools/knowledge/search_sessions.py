"""Native session history lookup tools — ``search_sessions`` and ``list_sessions``.

Complements curated long-term Memory (``memory_search`` / ``memory_get``) with
lossless full-text lookup across the local conversation archive (``search.sqlite``),
covering OpenProgram's native chats and imported external harness sessions
(Codex, Claude Code, Antigravity, Cursor, Gemini CLI, DeepSeek Harness, Hermes).
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from openprogram.programs._authoring.helpers import current_session_id
from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles

_SEARCH_DESC = (
    "Full-text search across past local and imported conversations "
    "(human/assistant speech by default). Follow up with "
    "`read_conversation(session_id=..., around_message_id=... | find=...)`."
)

_LIST_DESC = (
    "List recent local and imported conversations by project or agent/harness. "
    "Read one with `read_conversation(session_id=...)`."
)

_SNIPPET_BEFORE = 140
_SNIPPET_AFTER = 240
_MAX_TITLE_CHARS = 120
_DEFAULT_PROJECT_ALIASES = frozenset({"default", "personal", "home"})


def _flat(text: str) -> str:
    return " ".join((text or "").split())


def _cut(text: str, limit: int) -> str:
    flat = _flat(text)
    return flat if len(flat) <= limit else flat[: max(1, limit - 1)].rstrip() + "…"


def _stamp(value: Any) -> str:
    try:
        ts = float(value)
        if ts <= 0:
            return ""
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _session_agent(row: dict[str, Any]) -> str:
    """Normalized agent/harness label for a session row."""
    harness = row.get("harness")
    if harness:
        return str(harness).strip().lower().replace("_", "-")
    provider = str(row.get("provider_override") or "").strip().lower()
    if provider.endswith("-harness"):
        return provider.removesuffix("-harness").replace("_", "-")
    imported = row.get("imported_from")
    if isinstance(imported, dict) and imported.get("agent"):
        return str(imported["agent"]).strip().lower().replace("_", "-")
    return "openprogram"


def _normalize_agent_filter(agent: str) -> str:
    raw = (agent or "").strip().lower().replace("_", "-")
    aliases = {
        "native": "openprogram",
        "claude": "claude-code",
        "agy": "antigravity",
        "gemini": "gemini-cli",
        "deepseek": "deepseek-harness",
    }
    return aliases.get(raw, raw)


def _caller_restricted_session() -> str | None:
    """If the active turn has non-owner (or unverified) authority, return the
    only session ID it may search (its own, or ``""`` to fail closed to 0
    matches). Returns ``None`` only for verified owner turns or standalone
    local calls with no active turn request or turn ID."""
    from openprogram.runtime.agent.turns.request import get_turn_request
    from openprogram.runtime.execution.run_control import get_current_session_id
    from openprogram.runtime.permissions.authority import (
        authority_from_message,
        turn_origin,
    )
    from openprogram.state.authority import normalize_authority
    from openprogram.state.store import _current_turn_id

    sid = get_current_session_id() or current_session_id() or ""
    req = get_turn_request()
    if req is not None:
        if getattr(req, "authority_tier", None) != "owner":
            return str(getattr(req, "session_id", None) or sid or "")
        return None

    turn_id = _current_turn_id.get() or ""
    if not turn_id:
        return None
    if not sid:
        return ""
    try:
        origin_id, _ = turn_origin(sid, turn_id)
        authority = normalize_authority(authority_from_message(sid, origin_id))
    except Exception:  # noqa: BLE001 - fail closed when active turn authority cannot be verified
        return sid
    if authority.get("authority_tier") != "owner":
        return sid
    return None


def _load_projects() -> list[Any]:
    try:
        from openprogram.state.store.project.project_store import list_projects

        return list(list_projects() or [])
    except Exception:  # noqa: BLE001
        return []


def _project_maps() -> tuple[dict[str, str], dict[str, Any]]:
    """Return ``(id -> display_name, id -> Project)``."""
    names: dict[str, str] = {}
    by_id: dict[str, Any] = {}
    for proj in _load_projects():
        pid = str(getattr(proj, "id", "") or "")
        if not pid:
            continue
        by_id[pid] = proj
        names[pid] = str(getattr(proj, "name", "") or pid)
    return names, by_id


def _session_belongs_to_project(row: dict[str, Any], target_id: str, proj: Any | None) -> bool:
    row_pid = str(row.get("project_id") or "").strip()
    if target_id == "default":
        return not row_pid or row_pid == "default"
    if row_pid == target_id:
        return True
    if row_pid:
        return False
    # Fallback when older sessions lack an explicit project_id: match work_dir under project roots.
    if proj is None:
        return False
    work_dir = str(row.get("work_dir") or "").strip()
    if not work_dir:
        return False
    try:
        wd = Path(work_dir).expanduser().resolve()
    except (OSError, ValueError):
        return False
    candidates = [getattr(proj, "path", None), *(getattr(proj, "source_folders", None) or ())]
    for root in candidates:
        if not root:
            continue
        try:
            top = Path(root).expanduser().resolve()
        except (OSError, ValueError):
            continue
        if wd == top or top in wd.parents:
            return True
    return False


def _resolve_project_filter(
    store: Any, project: str,
) -> tuple[set[str] | None, str | None, str | None]:
    """Resolve ``project`` (id, name, or 'default'/'personal') to allowed session IDs.

    Returns ``(session_ids_or_None, resolved_project_id, error_or_None)``.
    """
    raw = (project or "").strip()
    if not raw:
        return None, None, None
    low = raw.casefold()
    projects = _load_projects()
    target_id: str | None = None
    target_proj: Any | None = None
    if low in _DEFAULT_PROJECT_ALIASES:
        target_id = "default"
        target_proj = next((p for p in projects if getattr(p, "is_default", False) or getattr(p, "id", "") == "default"), None)
    else:
        exact_id = [p for p in projects if str(getattr(p, "id", "")).casefold() == low]
        exact_name = [p for p in projects if str(getattr(p, "name", "")).casefold() == low]
        matches = exact_id or exact_name
        if not matches:
            # Also match folder basename as a convenience.
            matches = [
                p for p in projects
                if getattr(p, "path", "") and Path(str(p.path)).name.casefold() == low
            ]
        if len(matches) == 1:
            target_proj = matches[0]
            target_id = str(target_proj.id)
        elif len(matches) > 1:
            ids = ", ".join(sorted(str(p.id) for p in matches[:8]))
            return None, None, f"Multiple projects match {raw!r} ({ids}); pass a project id."
        else:
            # Allow raw project_id match even if project was unregistered.
            target_id = raw

    rows = store.list_sessions(limit=100_000, include_archived=True) or []
    allowed = {
        str(r["id"])
        for r in rows
        if r.get("id")
        and not r.get("agent_trial")
        and not r.get("private")
        and _session_belongs_to_project(r, target_id, target_proj)
    }
    return allowed, target_id, None


def _snippet(text: str, query: str, match: Any = None) -> str:
    flat = _flat(text)
    if not flat:
        return ""
    if isinstance(match, (list, tuple)) and len(match) == 2:
        try:
            start, end = int(match[0]), int(match[1])
            if 0 <= start < end <= len(text):
                raw_hit = text[start:end]
                at = flat.casefold().find(_flat(raw_hit).casefold())
                if at >= 0:
                    hi_end = at + len(_flat(raw_hit))
                    before = ("…" if at > _SNIPPET_BEFORE else "") + flat[max(0, at - _SNIPPET_BEFORE):at]
                    after = flat[hi_end:hi_end + _SNIPPET_AFTER] + ("…" if hi_end + _SNIPPET_AFTER < len(flat) else "")
                    return f"{before}[{flat[at:hi_end]}]{after}"
        except (TypeError, ValueError):
            pass
    at = flat.casefold().find(query.casefold())
    if at < 0:
        return _cut(flat, _SNIPPET_BEFORE + _SNIPPET_AFTER)
    hi_end = at + len(query)
    before = ("…" if at > _SNIPPET_BEFORE else "") + flat[max(0, at - _SNIPPET_BEFORE):at]
    after = flat[hi_end:hi_end + _SNIPPET_AFTER] + ("…" if hi_end + _SNIPPET_AFTER < len(flat) else "")
    return f"{before}[{flat[at:hi_end]}]{after}"


def _matches_agent(row: dict[str, Any], want_agent: str) -> bool:
    if not want_agent:
        return True
    if _session_agent(row) == want_agent:
        return True
    aid = str(row.get("agent_id") or "").strip().lower().replace("_", "-")
    return bool(aid and aid == want_agent)


def _search_sessions_impl(
    query: str,
    project: str = "",
    agent: str = "",
    limit: int = 10,
    include_tools: bool = False,
    *,
    store: Any = None,
) -> str:
    clean_query = " ".join((query or "").split())
    if not clean_query:
        return "[search_sessions error] query is required."

    cap = max(1, min(int(limit or 10), 50))
    if store is None:
        from openprogram.runtime.context.session_database import default_db

        store = default_db()

    restricted_sid = _caller_restricted_session()
    project_ids, _resolved_pid, proj_err = _resolve_project_filter(store, project)
    if proj_err:
        return f"[search_sessions error] {proj_err}"

    if restricted_sid is not None:
        if not restricted_sid:
            return f"No sessions matched {clean_query!r}."
        if project_ids is not None and restricted_sid not in project_ids:
            return f"No sessions matched {clean_query!r}."
        session_ids: set[str] | None = {restricted_sid}
    else:
        session_ids = project_ids

    if session_ids is not None and not session_ids:
        return f"No sessions matched {clean_query!r} in project {project!r}."

    want_agent = _normalize_agent_filter(agent)

    # Prefer search_sessions (one best hit per conversation, preferring `said`
    # over tool output); when include_tools is False and a conversation's best
    # hit was tool-only, it is filtered out.
    try:
        raw_hits = store.search_sessions(
            clean_query,
            session_ids=session_ids,
            include_archived=True,
        ) or []
    except Exception as exc:  # noqa: BLE001
        return f"[search_sessions error] {type(exc).__name__}: {exc}"

    project_names, _ = _project_maps()
    results: list[tuple[dict[str, Any], dict[str, Any]]] = []
    more = False
    for hit in raw_hits:
        role = str(hit.get("role") or "")
        if not include_tools and role == "tool":
            continue
        sid = str(hit.get("session_id") or "")
        if not sid:
            continue
        row = store.get_session(sid) or {"id": sid}
        if row.get("agent_trial") or row.get("private"):
            continue
        if not _matches_agent(row, want_agent):
            continue
        if len(results) == cap:
            more = True
            break
        results.append((row, hit))

    pending = 0
    try:
        pending = int(store.unindexed_count(session_ids=session_ids) or 0)
    except Exception:  # noqa: BLE001
        pending = 0
    unindexed_note = (
        f"\n({pending} session(s) are still being indexed and were not searched yet.)"
        if pending > 0
        else ""
    )

    if not results:
        scope_parts = []
        if project.strip():
            scope_parts.append(f"project={project.strip()!r}")
        if want_agent:
            scope_parts.append(f"agent={want_agent!r}")
        scope_note = f" ({', '.join(scope_parts)})" if scope_parts else ""
        tool_hint = "" if include_tools else " Try include_tools=true to also search tool outputs."
        return f"No sessions matched {clean_query!r}{scope_note}.{tool_hint}{unindexed_note}"

    header = (
        f"1 session matched {clean_query!r}:"
        if len(results) == 1
        else f"{len(results)} sessions matched {clean_query!r} (newest first):"
    )
    lines = [header]
    for idx, (row, hit) in enumerate(results, 1):
        sid = str(row.get("id") or hit.get("session_id") or "")
        title = _cut(str(row.get("title") or hit.get("session_title") or "(untitled)"), _MAX_TITLE_CHARS)
        ag = _session_agent(row)
        pid = str(row.get("project_id") or "").strip()
        proj_label = project_names.get(pid, pid) if pid and pid != "default" else "personal"
        when = _stamp(hit.get("timestamp") or row.get("updated_at"))
        mid = str(hit.get("id") or "")
        meta = " · ".join(
            part for part in (
                f"agent={ag}",
                f"project={proj_label}",
                when,
                f"msg={mid}" if mid else "",
            )
            if part
        )
        snippet = _snippet(str(hit.get("content") or ""), clean_query, hit.get("match"))
        role = str(hit.get("role") or "message")
        lines.append("")
        lines.append(f"{idx}. {sid} · {title}")
        lines.append(f"   {meta}")
        if snippet:
            lines.append(f"   {role}: {snippet}")

    if more:
        lines.append("\nMore sessions matched; increase `limit` or narrow `query`/`project`/`agent`.")
    lines.append(
        "\nRead context with `read_conversation(session_id=\"<id>\", around_message_id=\"<msg>\")` "
        "or `read_conversation(session_id=\"<id>\", find=\"<phrase>\")`."
    )
    return "\n".join(lines) + unindexed_note


def _list_sessions_impl(
    project: str = "",
    agent: str = "",
    limit: int = 20,
    include_archived: bool = False,
    *,
    store: Any = None,
) -> str:
    cap = max(1, min(int(limit or 20), 100))
    if store is None:
        from openprogram.runtime.context.session_database import default_db

        store = default_db()

    restricted_sid = _caller_restricted_session()
    if restricted_sid == "":
        return "No matching sessions found."
    project_ids, _resolved_pid, proj_err = _resolve_project_filter(store, project)
    if proj_err:
        return f"[list_sessions error] {proj_err}"

    want_agent = _normalize_agent_filter(agent)
    project_names, _ = _project_maps()

    try:
        rows = store.list_sessions(limit=max(cap * 5, 200), include_archived=bool(include_archived)) or []
    except Exception as exc:  # noqa: BLE001
        return f"[list_sessions error] {type(exc).__name__}: {exc}"

    matched: list[dict[str, Any]] = []
    for row in rows:
        sid = str(row.get("id") or "")
        if not sid or row.get("agent_trial") or row.get("private"):
            continue
        if restricted_sid is not None and sid != restricted_sid:
            continue
        if project_ids is not None and sid not in project_ids:
            continue
        if not _matches_agent(row, want_agent):
            continue
        matched.append(row)
        if len(matched) >= cap:
            break

    if not matched:
        return "No matching sessions found."

    lines = [f"{len(matched)} recent session(s) (newest first):"]
    for idx, row in enumerate(matched, 1):
        sid = str(row.get("id") or "")
        title = _cut(str(row.get("title") or "(untitled)"), _MAX_TITLE_CHARS)
        ag = _session_agent(row)
        pid = str(row.get("project_id") or "").strip()
        proj_label = project_names.get(pid, pid) if pid and pid != "default" else "personal"
        when = _stamp(row.get("updated_at") or row.get("created_at"))
        archived_tag = " [archived]" if row.get("archived") else ""
        meta = " · ".join(p for p in (f"agent={ag}", f"project={proj_label}", when) if p)
        lines.append(f"{idx}. {sid}{archived_tag} · {title}  ({meta})")
    lines.append("\nRead a session with `read_conversation(session_id=\"<id>\")`.")
    return "\n".join(lines)


@function(
    name="search_sessions",
    description=_SEARCH_DESC,
    toolset=["core"],
    path_params={},
    max_result_weight=6_000,
)
def search_sessions(
    query: str,
    project: str = "",
    agent: str = "",
    limit: int = 10,
    include_tools: bool = False,
) -> str:
    """Full-text search across local conversation history.

    Args:
        query: Words or phrase to search.
        project: Project id/name ('default'/'personal' for home).
        agent: Harness/agent filter (openprogram, codex, claude-code, antigravity).
        limit: Max sessions (1-50, default 10).
        include_tools: Search tool inputs/results too (default false).
    """
    return _search_sessions_impl(
        query=query,
        project=project,
        agent=agent,
        limit=limit,
        include_tools=include_tools,
    )


@function(
    name="list_sessions",
    description=_LIST_DESC,
    toolset=["core"],
    path_params={},
    max_result_weight=4_000,
)
def list_sessions(
    project: str = "",
    agent: str = "",
    limit: int = 20,
    include_archived: bool = False,
) -> str:
    """Browse recent sessions by project or agent/harness.

    Args:
        project: Project id/name ('default'/'personal' for home).
        agent: Harness/agent filter (openprogram, codex, claude-code, antigravity).
        limit: Max sessions (1-100, default 20).
        include_archived: Include archived sessions (default false).
    """
    return _list_sessions_impl(
        project=project,
        agent=agent,
        limit=limit,
        include_archived=include_archived,
    )


_SESSION_READ_PROFILE = tool_profiles.ToolProfile(
    capability=lambda _args: "fs.read",
    reads_only=lambda _args: True,
    runs_beside_others=lambda _args: True,
)
tool_profiles.register("search_sessions", _SESSION_READ_PROFILE)
tool_profiles.register("list_sessions", _SESSION_READ_PROFILE)

__all__ = ["list_sessions", "search_sessions"]
