"""Multi-Agent Collaboration Rooms, Shared Message Board, and Work Board coordinator.

Unifies :class:`ProjectWorkBoard` (SchemaMigration v3 ``collaboration_rooms``,
``team_members``, ``team_messages``, ``work_items``) with the Unified Agent
Communication Bus (:mod:`.bus`) so any mix of native OpenProgram, dynamic MCP
harnesses (Codex, Claude Code, Gemini CLI, DeepSeek, Hermes, ACP), static MCP
harnesses (Antigravity, Cursor), and paired remote computers can collaborate in
one Room with ``@role`` / ``@all`` addressing, incremental board wakeups, and
lease-backed work handoffs.

Layering contract: lives inside ``openprogram.runtime.conversation.peer_agents``
and never imports ``openprogram.interfaces``, ``openprogram.programs``,
``openprogram.operations``, ``openprogram.extensions``, or
``openprogram.runtime.harnesses``. Live UI notifications go through
:func:`openprogram.runtime.interface_link.broadcast`.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping
import contextlib
from dataclasses import dataclass, field, replace
import logging
import os
from pathlib import Path
import re
import threading
import uuid
from typing import TYPE_CHECKING, Any

from openprogram.runtime import interface_link

from . import remote_port
from .addressing import (
    AddressRefused,
    _session_meta,
    parse_machine_target,
    parse_role_target,
    resolve_conversation,
)
from .delivery import normalize_harness_name, resolve_session_harness

if TYPE_CHECKING:
    from openprogram.state.store.project.work_board import ProjectWorkBoard, WorkItem
    from .bus import CallerContext

_log = logging.getLogger(__name__)

_ROLE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_ROOM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9._%+-])@([A-Za-z0-9][A-Za-z0-9._-]{0,63})")
_CREATED_SESSION_RE = re.compile(r"\bsession_id=([^\s\n]+)")

_READ_ONLY_ROOM_ACTIONS = frozenset({"status", "inspect", "list"})
_READ_ONLY_WORK_ACTIONS = frozenset({"list", "status"})


@dataclass
class _StateRoomIndex:
    """Fast per-``state_dir`` lookup cache invalidated by filesystem mtime or local mutations."""

    projects_mtime_ns: int = -1
    board_mtimes_ns: dict[str, int] = field(default_factory=dict)
    room_to_project: dict[str, str] = field(default_factory=dict)
    name_to_room_ids: dict[str, list[str]] = field(default_factory=dict)
    active_session_rooms: dict[str, set[str]] = field(default_factory=dict)
    loaded: bool = False


_CACHE_LOCK = threading.RLock()
_STATE_INDEXES: dict[str, _StateRoomIndex] = {}


def reset_rooms_cache() -> None:
    """Clear in-memory room lookup caches (intended for isolated unit tests)."""
    with _CACHE_LOCK:
        _STATE_INDEXES.clear()


def _current_state_dir() -> Path:
    from openprogram.state.paths import get_state_dir

    return Path(get_state_dir()).resolve()


def _stat_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return -1


def _refresh_state_index(state_dir: Path, *, force: bool = False) -> _StateRoomIndex:
    from openprogram.state.store.project.work_board import (
        existing_work_board_projects,
        work_board_file,
        work_board_for_project,
    )

    key = str(state_dir)
    projects_dir = state_dir / "projects"
    proj_mtime = _stat_mtime_ns(projects_dir)

    with _CACHE_LOCK:
        idx = _STATE_INDEXES.get(key)
        if idx is None:
            idx = _StateRoomIndex()
            _STATE_INDEXES[key] = idx

        if proj_mtime < 0:
            idx.projects_mtime_ns = -1
            idx.board_mtimes_ns.clear()
            idx.room_to_project.clear()
            idx.name_to_room_ids.clear()
            idx.active_session_rooms.clear()
            idx.loaded = True
            return idx

        project_ids = existing_work_board_projects(state_dir=state_dir)
        current_mtimes = {
            pid: _stat_mtime_ns(work_board_file(pid, state_dir=state_dir))
            for pid in project_ids
        }
        if (
            not force
            and idx.loaded
            and idx.projects_mtime_ns == proj_mtime
            and idx.board_mtimes_ns == current_mtimes
        ):
            return idx

        room_to_project: dict[str, str] = {}
        name_to_room_ids: dict[str, list[str]] = {}
        active_session_rooms: dict[str, set[str]] = {}

        for pid in project_ids:
            board = work_board_for_project(pid, state_dir=state_dir)
            records = board.list_room_records(include_closed=True)
            room_status_by_id: dict[str, str] = {}
            for rec in records:
                rid = rec["room_id"]
                room_to_project[rid] = pid
                room_status_by_id[rid] = rec["status"]
                folded = rec["name"].casefold()
                name_to_room_ids.setdefault(folded, []).append(rid)
                if rec["status"] == "active" and rec["lead_session_id"]:
                    active_session_rooms.setdefault(rec["lead_session_id"], set()).add(rid)

            for m_team_id, _m_role, m_sid in board.list_active_member_sessions():
                if room_status_by_id.get(m_team_id, "active") != "active":
                    continue
                if m_team_id not in room_to_project:
                    room_to_project[m_team_id] = pid
                member_rows = board.list_team_members(m_team_id, include_inactive=False)
                for m_row in member_rows:
                    sid_val = m_row["session_id"]
                    if not sid_val:
                        continue
                    mid_val = m_row["machine_id"]
                    if mid_val and mid_val != "local":
                        active_session_rooms.setdefault(f"{mid_val}:{sid_val}", set()).add(m_team_id)
                    else:
                        active_session_rooms.setdefault(sid_val, set()).add(m_team_id)

        idx.projects_mtime_ns = proj_mtime
        idx.board_mtimes_ns = current_mtimes
        idx.room_to_project = room_to_project
        idx.name_to_room_ids = name_to_room_ids
        idx.active_session_rooms = active_session_rooms
        idx.loaded = True
        return idx


def _normalize_role(raw: str, *, allow_all: bool = False) -> str:
    cleaned = (raw or "").strip()
    if cleaned.startswith("@"):
        cleaned = cleaned[1:].strip()
    lowered = cleaned.lower()
    if not lowered or not _ROLE_RE.fullmatch(lowered):
        raise ValueError(
            f"invalid role {raw!r} — use lowercase letters, digits, '_', '.', or '-' (1..64 chars)."
        )
    if lowered == "all" and not allow_all:
        raise ValueError("role '@all' is reserved for room-wide broadcast mentions.")
    return lowered


def _extract_mentions(text: str, *, exclude_role: str = "") -> list[str]:
    skip = (exclude_role or "").strip().casefold()
    found: list[str] = []
    for match in _MENTION_RE.finditer(text or ""):
        token = match.group(1).lower()
        if skip and token == skip:
            continue
        if token not in found:
            found.append(token)
    return found


def _resolve_effective_caller(caller: CallerContext | None) -> CallerContext:
    """Return ``caller`` if given, bind from active ContextVars if inside a turn, else local owner."""
    if caller is not None:
        return caller
    from . import bus

    cur_sid: str | None = None
    with contextlib.suppress(Exception):
        from openprogram.runtime.execution.run_control.binding import get_current_session_id

        cur_sid = get_current_session_id()
    if cur_sid:
        resolved = bus.resolve_caller()
        if (
            resolved.local
            and resolved.source == "contextvar"
            and resolved.session_id
            and not resolved.authority
        ):
            return replace(
                resolved,
                authority={
                    "speaker_kind": "runtime",
                    "speaker_id": f"bus/session/{resolved.session_id}",
                    "speaker_display": resolved.session_id,
                    "authority_tier": "owner",
                    "interaction": "non-interactive",
                },
            )
        return resolved
    return bus.CallerContext(
        session_id="",
        agent_id="main",
        harness="openprogram",
        authority={
            "speaker_kind": "owner",
            "speaker_id": "owner/local",
            "speaker_display": "Owner",
            "authority_tier": "owner",
            "interaction": "non-interactive",
        },
        local=True,
        source="direct",
    )


def _require_mutation_allowed(caller: CallerContext, op_label: str) -> None:
    if caller.authority_tier != "owner":
        raise PermissionError(f"[{op_label} error] only owner-authorized callers may modify rooms.")
    if caller.permission_mode == "plan":
        raise PermissionError(
            f"[{op_label} error] cannot modify rooms while running in 'plan' permission_mode."
        )


def _find_room_board(
    room_ref: str,
    *,
    caller: CallerContext | None = None,
    project_id: str = "",
    include_closed: bool = True,
    state_dir: Path | None = None,
) -> tuple[str, ProjectWorkBoard, dict[str, Any]]:
    """Locate ``(project_id, board, room_record)`` by id, name, or caller's active room."""
    from openprogram.state.store.project.work_board import (
        validate_project_id,
        work_board_file,
        work_board_for_project,
    )

    resolved_state = state_dir or _current_state_dir()
    idx = _refresh_state_index(resolved_state)
    ref = (room_ref or "").strip()

    if not ref and caller is not None and caller.session_id:
        candidate_rids = sorted(idx.active_session_rooms.get(caller.session_id, ()))
        if project_id:
            want_pid = validate_project_id(project_id)
            candidate_rids = [r for r in candidate_rids if idx.room_to_project.get(r) == want_pid]
        if len(candidate_rids) == 1:
            ref = candidate_rids[0]
        elif len(candidate_rids) > 1:
            raise ValueError(
                f"caller session {caller.session_id!r} belongs to multiple active rooms "
                f"({', '.join(candidate_rids)}); specify `room` explicitly."
            )

    if not ref:
        active_all = [
            rid
            for rid, pid in idx.room_to_project.items()
            if (not project_id or pid == validate_project_id(project_id))
            and (work_board_for_project(pid, state_dir=resolved_state).get_room_record(rid) or {}).get("status")
            == "active"
        ]
        if len(active_all) == 1 and (caller is None or not caller.session_id):
            ref = active_all[0]
        else:
            raise ValueError("`room` is required (pass a room_id or room name).")

    # 1) Direct room_id match in index or explicit project_id
    cand_pids: list[str] = []
    if ref in idx.room_to_project:
        cand_pids.append(idx.room_to_project[ref])
    if project_id:
        explicit_pid = validate_project_id(project_id)
        if explicit_pid not in cand_pids and work_board_file(explicit_pid, state_dir=resolved_state).is_file():
            cand_pids.append(explicit_pid)

    for pid in cand_pids:
        board = work_board_for_project(pid, state_dir=resolved_state)
        rec = board.get_room_record(ref)
        if rec is not None:
            if not include_closed and rec["status"] == "closed":
                raise ValueError(f"room {ref!r} is closed.")
            return pid, board, rec

    # 2) Case-insensitive room name match (prefer active rooms over closed rooms)
    matched_rids = list(idx.name_to_room_ids.get(ref.casefold(), ()))
    if not matched_rids:
        idx = _refresh_state_index(resolved_state, force=True)
        if ref in idx.room_to_project:
            pid = idx.room_to_project[ref]
            board = work_board_for_project(pid, state_dir=resolved_state)
            rec = board.get_room_record(ref)
            if rec is not None:
                if not include_closed and rec["status"] == "closed":
                    raise ValueError(f"room {ref!r} is closed.")
                return pid, board, rec
        matched_rids = list(idx.name_to_room_ids.get(ref.casefold(), ()))

    active_matches: list[tuple[str, ProjectWorkBoard, dict[str, Any]]] = []
    closed_matches: list[tuple[str, ProjectWorkBoard, dict[str, Any]]] = []
    for rid in matched_rids:
        pid = idx.room_to_project.get(rid)
        if not pid:
            continue
        if project_id and pid != validate_project_id(project_id):
            continue
        board = work_board_for_project(pid, state_dir=resolved_state)
        rec = board.get_room_record(rid)
        if rec is None:
            continue
        if rec["status"] == "active":
            active_matches.append((pid, board, rec))
        else:
            closed_matches.append((pid, board, rec))

    if len(active_matches) == 1:
        return active_matches[0]
    if len(active_matches) > 1:
        ids = ", ".join(r["room_id"] for _, _, r in active_matches)
        raise ValueError(f"room name {ref!r} is ambiguous across active rooms ({ids}); pass room_id.")
    if include_closed and len(closed_matches) == 1:
        return closed_matches[0]
    if not include_closed and closed_matches:
        raise ValueError(f"room {ref!r} is closed.")
    raise KeyError(f"room {ref!r} not found.")


def _room_items(board: ProjectWorkBoard, room_id: str, *, status: str | None = None) -> list[WorkItem]:
    items = board.list_items(status=status)
    return [
        it
        for it in items
        if not it.metadata.get("room_id") or str(it.metadata.get("room_id")) == room_id
    ]


def _item_to_dict(item: WorkItem) -> dict[str, Any]:
    return {
        "item_id": item.item_id,
        "title": item.title,
        "description": item.description,
        "status": item.status,
        "priority": item.priority,
        "owner_id": item.owner_id,
        "owner_role": item.owner_id or "",
        "parent_id": item.parent_id,
        "required_skills": list(item.required_skills),
        "depends_on": list(item.depends_on),
        "metadata": dict(item.metadata),
        "output": item.output,
        "lease_expires_at": item.lease_expires_at,
        "session_id": item.session_id,
        "execution_id": item.execution_id,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


def _enrich_member_dict(
    board: ProjectWorkBoard,
    room_id: str,
    member_row: dict[str, Any],
    *,
    db: Any = None,
) -> dict[str, Any]:
    sid = str(member_row.get("session_id") or "")
    mid = str(member_row.get("machine_id") or "")
    bid = str(member_row.get("branch_id") or "")
    harness_val = str(member_row.get("harness") or "")
    model_val = str(member_row.get("model") or "")
    workdir_val = str(member_row.get("workdir") or "")
    title = f"@{member_row['role']}"
    busy = False

    if sid and (not mid or mid == "local"):
        if db is None:
            with contextlib.suppress(Exception):
                from openprogram.runtime.context.session_database import default_db

                db = default_db()
        meta = _session_meta(db, sid) if db is not None else None
        if isinstance(meta, dict):
            title = str(meta.get("title") or title)
            if not bid:
                bid = str(meta.get("active_branch_id") or meta.get("head_id") or "")
            if not harness_val or not model_val:
                res_h, res_m = resolve_session_harness(meta, bid or None)
                harness_val = harness_val or res_h
                model_val = model_val or (res_m or "")
            if not workdir_val:
                workdir_val = str(meta.get("work_dir") or "")
        with contextlib.suppress(Exception):
            from openprogram.runtime.conversation.peer_agents import inbox
            from openprogram.runtime.conversation.run_control import is_turn_running

            busy = bool(is_turn_running(sid) or inbox.target_busy(sid, bid or None, ""))
    elif sid and mid:
        title = f"{mid}:{sid}"
        harness_val = harness_val or "remote"

    last_read = max(0, int(member_row.get("last_read_seq") or 0))
    unread = board.count_team_messages_after(room_id, last_read)
    return {
        "role": str(member_row["role"]),
        "member_id": str(member_row["member_id"]),
        "session_id": sid,
        "branch_id": bid,
        "machine_id": "" if mid == "local" else mid,
        "harness": harness_val or "openprogram",
        "model": model_val,
        "workdir": workdir_val,
        "last_read_seq": last_read,
        "unread_count": unread,
        "status": str(member_row.get("status") or "active"),
        "busy": busy,
        "title": title,
    }


def _format_message_row(
    row: dict[str, Any],
    role_to_session: Mapping[str, str],
) -> dict[str, Any]:
    sender_role = str(row["sender_id"])
    body = str(row["body"])
    return {
        "seq": int(row["seq"]),
        "sender_role": sender_role,
        "sender_session_id": str(role_to_session.get(sender_role, "")),
        "kind": str(row["kind"]),
        "text": body,
        "item_id": row.get("item_id"),
        "mentions": _extract_mentions(body, exclude_role=sender_role),
        "created_at": float(row["created_at"]),
    }


def _room_summary(board: ProjectWorkBoard, rec: dict[str, Any]) -> dict[str, Any]:
    rid = rec["room_id"]
    active_members = board.list_team_members(rid, include_inactive=False)
    items = _room_items(board, rid)
    open_items = sum(1 for it in items if it.status not in {"done", "cancelled"})
    return {
        "room_id": rid,
        "name": rec["name"],
        "goal": rec["goal"],
        "project_id": rec["project_id"],
        "lead_session_id": rec["lead_session_id"],
        "status": rec["status"],
        "member_count": len(active_members),
        "last_seq": board.last_team_message_seq(rid),
        "open_items": open_items,
        "created_at": rec["created_at"],
        "updated_at": rec["updated_at"],
    }


def _broadcast_room_updated(board: ProjectWorkBoard, rec: dict[str, Any], *, action: str) -> dict[str, Any]:
    summary = _room_summary(board, rec)
    with contextlib.suppress(Exception):
        interface_link.broadcast({
            "type": "room_updated",
            "data": {
                "room_id": rec["room_id"],
                "project_id": rec["project_id"],
                "action": action,
                "last_seq": summary["last_seq"],
                "room": summary,
            },
        })
    return summary


# ---------------------------------------------------------------------------
# Room Target Resolver (registered onto peer_agents.remote_port)
# ---------------------------------------------------------------------------


class _RoomResolver:
    """Resolves ``@role``, ``<room>:@<role>``, ``@all``, and ``session_in_any_room`` for ``peer_agents.bus``."""

    def session_in_any_room(self, session_id: str) -> bool:
        sid = (session_id or "").strip()
        if not sid:
            return False
        state_dir = _current_state_dir()
        if not (state_dir / "projects").is_dir():
            return False
        idx = _refresh_state_index(state_dir)
        return bool(idx.active_session_rooms.get(sid))

    def resolve_target(self, target: str, *, caller_session_id: str = "") -> Any:
        parsed = parse_role_target(target)
        if parsed is None:
            return None
        room_ref, raw_role = parsed
        role = raw_role.lower()
        state_dir = _current_state_dir()
        if not (state_dir / "projects").is_dir():
            return None

        idx = _refresh_state_index(state_dir)
        caller_sid = (caller_session_id or "").strip()

        from openprogram.state.store.project.work_board import work_board_for_project

        chosen: tuple[str, ProjectWorkBoard, dict[str, Any]] | None = None
        if room_ref:
            try:
                chosen = _find_room_board(
                    room_ref,
                    include_closed=False,
                    state_dir=state_dir,
                )
            except KeyError:
                return {"error": f"room {room_ref!r} not found."}
            except ValueError as exc:
                return {"error": str(exc)}
        else:
            cand_rids = sorted(idx.active_session_rooms.get(caller_sid, ())) if caller_sid else []
            if not cand_rids and not caller_sid:
                # Unbound/owner send without session_id: allow unambiguous active room fallback.
                for rid, pid in idx.room_to_project.items():
                    b = work_board_for_project(pid, state_dir=state_dir)
                    rec = b.get_room_record(rid)
                    if rec is not None and rec["status"] == "active":
                        cand_rids.append(rid)

            if not cand_rids:
                return None

            matching_rooms: list[tuple[str, ProjectWorkBoard, dict[str, Any]]] = []
            for rid in cand_rids:
                pid = idx.room_to_project.get(rid)
                if not pid:
                    continue
                b = work_board_for_project(pid, state_dir=state_dir)
                rec = b.get_room_record(rid)
                if rec is None or rec["status"] != "active":
                    continue
                if role == "all":
                    matching_rooms.append((pid, b, rec))
                else:
                    members = b.list_team_members(rid, include_inactive=False)
                    if any(m["role"].casefold() == role and m["session_id"] for m in members):
                        matching_rooms.append((pid, b, rec))

            if len(matching_rooms) == 1:
                chosen = matching_rooms[0]
            elif len(matching_rooms) > 1:
                rids = ", ".join(r["room_id"] for _, _, r in matching_rooms)
                return {
                    "error": (
                        f"role @{role} is ambiguous across multiple active rooms ({rids}); "
                        f"address it explicitly as <room_id>:@{role}."
                    )
                }
            else:
                return None

        _pid, board, room_rec = chosen
        rid = room_rec["room_id"]
        active_members = [
            m for m in board.list_team_members(rid, include_inactive=False) if m["session_id"]
        ]

        if role == "all":
            targets = [
                {
                    "machine_id": m["machine_id"],
                    "session_id": m["session_id"],
                    "head_id": m["branch_id"],
                }
                for m in active_members
                if not (
                    caller_sid
                    and (not m["machine_id"] or m["machine_id"] == "local")
                    and m["session_id"] == caller_sid
                )
            ]
            if not targets:
                return {"error": f"room {rid!r} has no other active member sessions for @all."}
            return targets

        for m in active_members:
            if m["role"].casefold() == role:
                return {
                    "machine_id": m["machine_id"],
                    "session_id": m["session_id"],
                    "head_id": m["branch_id"],
                }
        return None


_ROOM_RESOLVER = _RoomResolver()


def ensure_resolver_registered() -> None:
    """Idempotently register the Room ``@role`` resolver onto ``peer_agents.remote_port``.

    Preserves any non-default test mock resolver already installed on ``remote_port``.
    """
    cur = remote_port.current_room_resolver()
    if cur is None or getattr(cur, "_is_openprogram_lazy_room_resolver", False):
        remote_port.register_room_resolver(_ROOM_RESOLVER)


# ---------------------------------------------------------------------------
# Public Shared Room API (consumed by tools, gateway_mcp, REST/WS, and CLI)
# ---------------------------------------------------------------------------


def list_rooms(
    *,
    project_id: str = "",
    session_id: str = "",
    include_closed: bool = False,
) -> list[dict[str, Any]]:
    """List collaboration rooms across existing project work boards without creating new DBs."""
    from openprogram.state.store.project.work_board import (
        existing_work_board_projects,
        validate_project_id,
        work_board_file,
        work_board_for_project,
    )

    ensure_resolver_registered()
    state_dir = _current_state_dir()
    if not (state_dir / "projects").is_dir():
        return []

    if (project_id or "").strip():
        pid = validate_project_id(project_id)
        pids = [pid] if work_board_file(pid, state_dir=state_dir).is_file() else []
    else:
        pids = existing_work_board_projects(state_dir=state_dir)

    want_sid = (session_id or "").strip()
    summaries: list[dict[str, Any]] = []
    for pid in pids:
        board = work_board_for_project(pid, state_dir=state_dir)
        for rec in board.list_room_records(include_closed=include_closed):
            rid = rec["room_id"]
            if want_sid:
                members = board.list_team_members(rid, include_inactive=include_closed)
                in_members = any(
                    m["session_id"] == want_sid
                    or (m["machine_id"] and f"{m['machine_id']}:{m['session_id']}" == want_sid)
                    for m in members
                )
                if not in_members and rec["lead_session_id"] != want_sid:
                    continue
            summaries.append(_room_summary(board, rec))

    summaries.sort(key=lambda r: (float(r["updated_at"]), float(r["created_at"])), reverse=True)
    return summaries


def get_room(
    room_id: str,
    *,
    include_messages: bool = True,
    include_items: bool = True,
    message_limit: int = 50,
) -> dict[str, Any] | None:
    """Return full room state (summary + active roster + recent board messages + work items)."""
    ensure_resolver_registered()
    ref = (room_id or "").strip()
    if not ref:
        return None
    try:
        _pid, board, rec = _find_room_board(ref, include_closed=True)
    except (KeyError, ValueError):
        return None

    rid = rec["room_id"]
    db = None
    with contextlib.suppress(Exception):
        from openprogram.runtime.context.session_database import default_db

        db = default_db()

    all_members = board.list_team_members(rid, include_inactive=True)
    role_to_session = {
        m["role"]: (
            f"{m['machine_id']}:{m['session_id']}"
            if (m["machine_id"] and m["machine_id"] != "local" and m["session_id"])
            else m["session_id"]
        )
        for m in all_members
        if m["session_id"]
    }
    if rec["lead_session_id"] and "orchestrator" not in role_to_session:
        role_to_session["orchestrator"] = rec["lead_session_id"]

    active_rows = [m for m in all_members if m["status"] == "active"]
    members = [_enrich_member_dict(board, rid, m, db=db) for m in active_rows]

    messages: list[dict[str, Any]] = []
    if include_messages:
        capped = max(1, min(int(message_limit or 50), 500))
        raw_msgs = board.list_recent_team_messages(rid, limit=capped)
        messages = [_format_message_row(r, role_to_session) for r in raw_msgs]

    items_list: list[dict[str, Any]] = []
    open_items = 0
    raw_items = _room_items(board, rid)
    for it in raw_items:
        if it.status not in {"done", "cancelled"}:
            open_items += 1
        if include_items:
            items_list.append(_item_to_dict(it))

    return {
        "room_id": rid,
        "name": rec["name"],
        "goal": rec["goal"],
        "project_id": rec["project_id"],
        "lead_session_id": rec["lead_session_id"],
        "status": rec["status"],
        "member_count": len(members),
        "last_seq": board.last_team_message_seq(rid),
        "open_items": open_items,
        "created_at": rec["created_at"],
        "updated_at": rec["updated_at"],
        "members": members,
        "messages": messages,
        "items": items_list,
    }


def _resolve_session_binding(
    raw_session_ref: str,
    *,
    explicit_machine_id: str = "",
    explicit_branch_id: str = "",
    explicit_harness: str = "",
    explicit_model: str = "",
    explicit_workdir: str = "",
    caller_sid: str = "",
) -> tuple[str, str, str, str, str]:
    """Resolve ``(machine_id, session_id, branch_id, harness, model_and_workdir_tuple...)``."""
    ref = (raw_session_ref or "").strip()
    mid = (explicit_machine_id or "").strip()
    if mid == "local":
        mid = ""

    if not mid:
        parsed_remote = parse_machine_target(ref)
        if parsed_remote is not None:
            mid, ref = parsed_remote

    if mid:
        rem_sid, _, rem_head = ref.partition(":")
        rem_sid = rem_sid.strip()
        if not rem_sid:
            raise ValueError("remote session_id must be non-empty.")
        bid = (explicit_branch_id or rem_head or "").strip()
        h_norm = normalize_harness_name(explicit_harness) if explicit_harness else "remote"
        return mid, rem_sid, bid, h_norm, (explicit_model or "").strip()

    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    cand_sid, colon, cand_head = ref.partition(":")
    meta = _session_meta(db, cand_sid) if cand_sid else None
    if meta is None and not colon and ref:
        with contextlib.suppress(AddressRefused, Exception):
            resolved = resolve_conversation(caller_sid, ref)
            meta = _session_meta(db, str(resolved["id"])) or resolved
    if meta is None:
        raise KeyError(f"session {raw_session_ref!r} not found.")

    real_sid = str(meta["id"])
    bid = (explicit_branch_id or cand_head or "").strip()
    active_cfg_bid = bid or str(meta.get("active_branch_id") or "")
    sess_h, sess_m = resolve_session_harness(meta, active_cfg_bid or None)
    eff_h = normalize_harness_name(explicit_harness) if explicit_harness else sess_h
    eff_m = (explicit_model or sess_m or "").strip()
    return "", real_sid, bid, eff_h, eff_m


def _mint_room_id(preferred: str = "", *, state_dir: Path) -> str:
    idx = _refresh_state_index(state_dir)
    cand = (preferred or "").strip()
    if cand and _ROOM_ID_RE.fullmatch(cand) and cand not in idx.room_to_project:
        return cand
    while True:
        rid = f"room_{uuid.uuid4().hex[:10]}"
        if rid not in idx.room_to_project:
            return rid


def room_manage(
    *,
    caller: CallerContext | None = None,
    action: str = "",
    room: str = "",
    name: str = "",
    goal: str = "",
    project_id: str = "",
    role: str = "",
    session_id: str = "",
    branch_id: str = "",
    machine_id: str = "",
    harness: str = "",
    model: str = "",
    working_dir: str = "",
    isolation: str = "",
    brief: str = "",
    permission_mode: str = "",
    stop_session: bool = False,
    # Compatibility aliases for openprogram-sessions MCP & host_tools
    room_id: str = "",
    title: str = "",
    session: str = "",
    prompt: str = "",
    description: str = "",
) -> dict[str, Any]:
    """Create, populate, inspect, detach from, or close a Multi-Agent Collaboration Room."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.project.work_board import (
        validate_project_id,
        work_board_for_project,
    )
    from . import bus

    ensure_resolver_registered()
    eff_caller = _resolve_effective_caller(caller)
    verb = (action or "").strip().lower()
    if verb == "inspect":
        verb = "status"
    elif verb == "detach":
        verb = "remove"

    if verb not in {"create", "spawn", "attach", "remove", "close", "status", "list"}:
        raise ValueError(
            f"unknown room_manage action {action!r} — use one of "
            "'create', 'spawn', 'attach', 'remove', 'close', 'status', or 'list'."
        )

    if verb not in _READ_ONLY_ROOM_ACTIONS:
        _require_mutation_allowed(eff_caller, "room_manage")

    eff_room_ref = (room or room_id or "").strip()
    eff_sess_ref = (session_id or session or "").strip()
    eff_brief = (brief or prompt or "").strip()
    state_dir = _current_state_dir()

    if verb == "list":
        return {
            "action": "list",
            "rooms": list_rooms(
                project_id=project_id,
                session_id=eff_sess_ref,
                include_closed=False,
            ),
        }

    if verb == "status":
        _pid, _board, rec = _find_room_board(
            eff_room_ref,
            caller=eff_caller,
            project_id=project_id,
            include_closed=True,
            state_dir=state_dir,
        )
        full = get_room(rec["room_id"])
        if full is None:
            raise KeyError(f"room {eff_room_ref!r} not found.")
        return full

    if verb == "create":
        eff_name = (name or title or eff_room_ref or "").strip()
        if not eff_name:
            raise ValueError("`name` is required to create a room.")
        eff_goal = (goal or description or "").strip()
        lead_raw = eff_sess_ref or eff_caller.session_id

        db = default_db()
        lead_mid = ""
        lead_sid = ""
        lead_bid = branch_id.strip()
        lead_harness = normalize_harness_name(harness) if harness else eff_caller.harness
        lead_model = model.strip()
        lead_workdir = working_dir.strip()

        if lead_raw:
            lead_mid, lead_sid, lead_bid, lead_harness, lead_model = _resolve_session_binding(
                lead_raw,
                explicit_machine_id=machine_id,
                explicit_branch_id=branch_id,
                explicit_harness=harness,
                explicit_model=model,
                explicit_workdir=working_dir,
                caller_sid=eff_caller.session_id,
            )
            if not lead_mid and not lead_workdir:
                meta = _session_meta(db, lead_sid) or {}
                lead_workdir = str(meta.get("work_dir") or "")

        if (project_id or "").strip():
            eff_pid = validate_project_id(project_id)
        else:
            inferred_pid = ""
            if lead_sid and not lead_mid:
                meta = _session_meta(db, lead_sid) or {}
                inferred_pid = str(meta.get("project_id") or "")
            eff_pid = validate_project_id(inferred_pid or "default")

        preferred_id = room_id.strip() or (room.strip() if (name or title) else "")
        rid = _mint_room_id(preferred_id, state_dir=state_dir)
        board = work_board_for_project(eff_pid, state_dir=state_dir)
        lead_stored = f"{lead_mid}:{lead_sid}" if lead_mid else lead_sid
        rec = board.upsert_room(
            rid,
            name=eff_name,
            goal=eff_goal,
            project_id=eff_pid,
            lead_session_id=lead_stored,
            status="active",
        )

        if lead_sid:
            lead_role = _normalize_role(role or "orchestrator")
            board.upsert_team_member(
                rid,
                member_id=lead_role,
                role=lead_role,
                session_id=lead_sid,
                branch_id=lead_bid,
                machine_id=lead_mid,
                harness=lead_harness,
                model=lead_model,
                workdir=lead_workdir,
                last_read_seq=0,
                status="active",
            )

        _refresh_state_index(state_dir, force=True)
        _broadcast_room_updated(board, rec, action="create")
        created_room = get_room(rid)
        assert created_room is not None
        return created_room

    # Remaining actions operate on an existing room
    _pid, board, rec = _find_room_board(
        eff_room_ref,
        caller=eff_caller,
        project_id=project_id,
        include_closed=(verb in {"close", "remove"}),
        state_dir=state_dir,
    )
    rid = rec["room_id"]

    if verb == "spawn":
        if not (role or "").strip():
            raise ValueError("`role` is required for room_manage(action='spawn').")
        norm_role = _normalize_role(role)
        existing_member = board.get_team_member(rid, norm_role)
        if existing_member is not None and existing_member["status"] == "active" and existing_member["session_id"]:
            raise ValueError(
                f"role @{norm_role} is already active in room {rid} "
                f"(session_id={existing_member['session_id']}). Remove it first or pick another role."
            )

        db = default_db()
        base_workdir = (working_dir or "").strip()
        if not base_workdir:
            ref_sid = eff_caller.session_id or rec["lead_session_id"]
            if ref_sid and ":" not in ref_sid:
                ref_meta = _session_meta(db, ref_sid) or {}
                base_workdir = str(ref_meta.get("work_dir") or "")

        norm_iso = (isolation or "").strip().lower()
        if norm_iso not in {"", "none", "inherit", "shared", "worktree"}:
            raise ValueError(
                f"unsupported isolation {isolation!r} — use '' (shared) or 'worktree'."
            )

        wt_obj = None
        wt_payload: dict[str, Any] | None = None
        spawn_workdir = base_workdir
        if norm_iso == "worktree":
            from openprogram.state.worktree.manager import WorktreeError, get_manager

            repo_source = base_workdir or os.getcwd()
            try:
                wt_obj = get_manager().create_worktree(
                    repo_source,
                    label=f"{rid}-{norm_role}",
                    parent_session=(eff_caller.session_id or rec["lead_session_id"] or None),
                )
            except WorktreeError as exc:
                raise ValueError(f"worktree creation failed: {exc}") from exc
            spawn_workdir = wt_obj.worktree_path
            wt_payload = {
                "worktree_id": wt_obj.id,
                "worktree_path": wt_obj.worktree_path,
                "branch_name": wt_obj.branch_name,
                "source_repo": wt_obj.source_repo,
            }

        member_title = (title or name or "").strip() or f"@{norm_role} ({rec['name']})"
        spawn_out = bus.bus_spawn(
            caller=eff_caller,
            title=member_title,
            harness=harness,
            model=model,
            working_dir=spawn_workdir,
            permission_mode=permission_mode,
            prompt="",
        )
        match = _CREATED_SESSION_RE.search(spawn_out or "")
        if not match or (spawn_out or "").lstrip().startswith("[manage_session error]"):
            if wt_obj is not None:
                with contextlib.suppress(Exception):
                    from openprogram.state.worktree.manager import get_manager

                    get_manager().discard_worktree(wt_obj.id)
            raise ValueError(spawn_out or "failed to spawn member session.")

        new_sid = match.group(1)
        new_meta = _session_meta(db, new_sid) or {}
        cfg_bid = str(new_meta.get("active_branch_id") or "")
        res_h, res_m = resolve_session_harness(new_meta, cfg_bid or None)
        eff_wdir = str(new_meta.get("work_dir") or spawn_workdir or "")

        saved_member = board.upsert_team_member(
            rid,
            member_id=norm_role,
            role=norm_role,
            session_id=new_sid,
            branch_id="",
            machine_id="",
            harness=res_h,
            model=res_m or model.strip(),
            workdir=eff_wdir,
            last_read_seq=0,
            status="active",
        )
        board.touch_room(rid)
        _refresh_state_index(state_dir, force=True)

        onboarding_post: dict[str, Any] | None = None
        if eff_brief:
            mention_tag = f"@{norm_role}"
            post_body = eff_brief if mention_tag in eff_brief.lower() else f"{mention_tag} {eff_brief}"
            onboarding_post = board_post(
                caller=eff_caller,
                room=rid,
                text=post_body,
                kind="brief",
            )
        else:
            _broadcast_room_updated(board, rec, action="spawn")

        refreshed_member = board.get_team_member(rid, norm_role) or saved_member
        return {
            "action": "spawn",
            "room_id": rid,
            "member": _enrich_member_dict(board, rid, refreshed_member, db=db),
            "worktree": wt_payload,
            "onboarding": onboarding_post,
            "room": get_room(rid),
        }

    if verb == "attach":
        if not (role or "").strip():
            raise ValueError("`role` is required for room_manage(action='attach').")
        if not eff_sess_ref:
            raise ValueError("`session_id` is required for room_manage(action='attach').")
        norm_role = _normalize_role(role)
        existing_member = board.get_team_member(rid, norm_role)
        if (
            existing_member is not None
            and existing_member["status"] == "active"
            and existing_member["session_id"]
            and (
                existing_member["session_id"] != eff_sess_ref.partition(":")[0]
                or existing_member["machine_id"] != (machine_id or "").strip()
            )
        ):
            raise ValueError(
                f"role @{norm_role} is already bound to session {existing_member['session_id']!r} in room {rid}."
            )

        att_mid, att_sid, att_bid, att_harness, att_model = _resolve_session_binding(
            eff_sess_ref,
            explicit_machine_id=machine_id,
            explicit_branch_id=branch_id,
            explicit_harness=harness,
            explicit_model=model,
            explicit_workdir=working_dir,
            caller_sid=eff_caller.session_id,
        )
        db = default_db()
        att_wdir = (working_dir or "").strip()
        if not att_mid and not att_wdir:
            att_meta = _session_meta(db, att_sid) or {}
            att_wdir = str(att_meta.get("work_dir") or "")

        saved_member = board.upsert_team_member(
            rid,
            member_id=norm_role,
            role=norm_role,
            session_id=att_sid,
            branch_id=att_bid,
            machine_id=att_mid,
            harness=att_harness,
            model=att_model,
            workdir=att_wdir,
            last_read_seq=None,
            status="active",
        )
        board.touch_room(rid)
        _refresh_state_index(state_dir, force=True)

        onboarding_post = None
        if eff_brief:
            mention_tag = f"@{norm_role}"
            post_body = eff_brief if mention_tag in eff_brief.lower() else f"{mention_tag} {eff_brief}"
            onboarding_post = board_post(
                caller=eff_caller,
                room=rid,
                text=post_body,
                kind="brief",
            )
        else:
            _broadcast_room_updated(board, rec, action="attach")

        refreshed_member = board.get_team_member(rid, norm_role) or saved_member
        return {
            "action": "attach",
            "room_id": rid,
            "member": _enrich_member_dict(board, rid, refreshed_member, db=db),
            "onboarding": onboarding_post,
            "room": get_room(rid),
        }

    if verb == "remove":
        target_member: dict[str, Any] | None = None
        if (role or "").strip():
            norm_role = _normalize_role(role)
            target_member = board.get_team_member(rid, norm_role)
        elif eff_sess_ref:
            for cand in board.list_team_members(rid, include_inactive=False):
                if cand["session_id"] == eff_sess_ref or (
                    cand["machine_id"] and f"{cand['machine_id']}:{cand['session_id']}" == eff_sess_ref
                ):
                    target_member = cand
                    break
        else:
            raise ValueError("`role` or `session_id` is required for room_manage(action='remove').")

        if target_member is None or target_member["status"] != "active":
            raise KeyError(f"active member {role or eff_sess_ref!r} not found in room {rid}.")

        board.set_team_member_status(rid, target_member["member_id"], "inactive")
        board.touch_room(rid)
        _refresh_state_index(state_dir, force=True)

        stop_output = ""
        if (
            stop_session
            and target_member["session_id"]
            and not target_member["machine_id"]
            and target_member["session_id"] != eff_caller.session_id
        ):
            stop_output = bus.bus_control(
                caller=eff_caller,
                action="stop",
                target=target_member["session_id"],
                stop_only=True,
                reason=f"removed from room {rid}",
            )

        _broadcast_room_updated(board, rec, action="remove")
        return {
            "action": "remove",
            "room_id": rid,
            "role": target_member["role"],
            "session_id": target_member["session_id"],
            "stopped": bool(stop_output and not stop_output.startswith("[close_agent error]")),
            "stop_result": stop_output,
            "room": get_room(rid),
        }

    # verb == "close"
    updated_rec = board.set_room_status(rid, "closed") or {**rec, "status": "closed"}
    stopped_sessions: list[str] = []
    if stop_session:
        for m in board.list_team_members(rid, include_inactive=False):
            m_sid = m["session_id"]
            if m_sid and not m["machine_id"] and m_sid != eff_caller.session_id:
                out = bus.bus_control(
                    caller=eff_caller,
                    action="stop",
                    target=m_sid,
                    stop_only=True,
                    reason=f"room {rid} closed",
                )
                if not out.startswith("[close_agent error]"):
                    stopped_sessions.append(m_sid)

    _refresh_state_index(state_dir, force=True)
    _broadcast_room_updated(board, updated_rec, action="close")
    return {
        "action": "close",
        "room_id": rid,
        "status": "closed",
        "stopped_sessions": stopped_sessions,
        "room": get_room(rid),
    }


@contextlib.contextmanager
def _clear_ambient_chain_ancestors():
    """Clear ambient request-reply ``_chain_ancestors`` during async board broadcast wakeups."""
    token = None
    var = None
    with contextlib.suppress(Exception):
        from openprogram.runtime.jobs import chain_budgets

        var = getattr(chain_budgets, "_chain_ancestors", None)
        if var is not None:
            token = var.set(())
    try:
        yield
    finally:
        if var is not None and token is not None:
            var.reset(token)


def _format_board_wakeup(
    room_rec: dict[str, Any],
    recipient_role: str,
    unread_rows: Sequence_or_List,
) -> str:
    rid = room_rec["room_id"]
    first_seq = unread_rows[0]["seq"]
    last_seq = unread_rows[-1]["seq"]
    seq_range = f"#{first_seq}" if first_seq == last_seq else f"#{first_seq}..#{last_seq}"
    goal_part = f" | goal: {room_rec['goal']}" if room_rec.get("goal") else ""
    lines = [
        f"[Room {room_rec['name']} ({rid}){goal_part} — board mention for @{recipient_role} ({seq_range})]",
    ]
    for r in unread_rows:
        item_tag = f" [item={r['item_id']}]" if r.get("item_id") else ""
        lines.append(f"#{r['seq']} @{r['sender_id']} ({r['kind']}){item_tag}: {r['body']}")
    lines.append(
        f'Post updates back to the shared board with board_post(room="{rid}", text="@role ...") '
        f'or inspect earlier messages with board_read(room="{rid}").'
    )
    return "\n".join(lines)


Sequence_or_List = list[dict[str, Any]]


def board_post(
    *,
    caller: CallerContext | None = None,
    room: str = "",
    text: str = "",
    sender_role: str = "",
    kind: str = "note",
    item_id: str = "",
    # Compatibility aliases for openprogram-sessions MCP & host_tools
    room_id: str = "",
    message: str = "",
    channel: str = "main",
) -> dict[str, Any]:
    """Post a message to a Room's shared board, broadcast WS updates, and wake ``@mentioned`` roles."""
    from openprogram.runtime.jobs.chain_budgets import (
        claim_send,
        max_sends_per_hour,
        release_send,
    )
    from openprogram.runtime.permissions import refusal
    from . import bus

    ensure_resolver_registered()
    _ = channel  # reserved for future sub-channels; main board is canonical
    eff_caller = _resolve_effective_caller(caller)
    body = (text or message or "").strip()
    if not body:
        raise ValueError("`text` must be non-empty for board_post.")

    _pid, board, rec = _find_room_board(
        room or room_id,
        caller=eff_caller,
        include_closed=False,
    )
    rid = rec["room_id"]
    all_members = board.list_team_members(rid, include_inactive=True)
    active_members = [m for m in all_members if m["status"] == "active"]
    caller_sid = eff_caller.session_id

    matched_sender_member: dict[str, Any] | None = None
    for m in active_members:
        if caller_sid and not m["machine_id"] and m["session_id"] == caller_sid:
            matched_sender_member = m
            break

    if (sender_role or "").strip():
        eff_sender_role = _normalize_role(sender_role)
        if matched_sender_member is None:
            matched_sender_member = next(
                (m for m in active_members if m["role"].casefold() == eff_sender_role.casefold()),
                None,
            )
    elif matched_sender_member is not None:
        eff_sender_role = matched_sender_member["role"]
    elif caller_sid and caller_sid == rec["lead_session_id"]:
        eff_sender_role = "orchestrator"
    elif not caller_sid and eff_caller.authority_tier == "owner":
        eff_sender_role = "owner"
    else:
        eff_sender_role = _normalize_role(eff_caller.harness or "member")

    norm_kind = (kind or "note").strip() or "note"
    norm_item_id = (item_id or "").strip() or None
    stored = board.append_team_message(
        rid,
        sender_id=eff_sender_role,
        recipient_id=None,
        body=body,
        kind=norm_kind,
        item_id=norm_item_id,
    )
    seq = int(stored["seq"])
    board.touch_room(rid, now=stored["created_at"])

    # Keep caught-up senders caught up on their own post without skipping older unread posts.
    if matched_sender_member is not None and matched_sender_member["last_read_seq"] >= seq - 1:
        board.update_member_read_seq(rid, matched_sender_member["member_id"], seq)

    role_to_session = {
        m["role"]: (
            f"{m['machine_id']}:{m['session_id']}"
            if (m["machine_id"] and m["machine_id"] != "local" and m["session_id"])
            else m["session_id"]
        )
        for m in all_members
        if m["session_id"]
    }
    if caller_sid and eff_sender_role not in role_to_session:
        role_to_session[eff_sender_role] = caller_sid

    mentions = _extract_mentions(body, exclude_role=eff_sender_role)
    message_dict = {
        "seq": seq,
        "sender_role": eff_sender_role,
        "sender_session_id": role_to_session.get(eff_sender_role, caller_sid),
        "kind": norm_kind,
        "text": body,
        "item_id": norm_item_id,
        "mentions": mentions,
        "created_at": float(stored["created_at"]),
    }

    # Resolve active recipient members to wake (always excluding the sender).
    recipients: list[dict[str, Any]] = []
    if "all" in mentions:
        for m in active_members:
            if not m["session_id"]:
                continue
            if m["role"].casefold() == eff_sender_role.casefold():
                continue
            if caller_sid and not m["machine_id"] and m["session_id"] == caller_sid:
                continue
            recipients.append(m)
    else:
        active_by_role = {m["role"].casefold(): m for m in active_members if m["session_id"]}
        for tok in mentions:
            m = active_by_role.get(tok.casefold())
            if m is None:
                continue
            if caller_sid and not m["machine_id"] and m["session_id"] == caller_sid:
                continue
            recipients.append(m)

    # Wake each mentioned active member with compact incremental unread messages > last_read_seq.
    wakeup_caller = replace(
        eff_caller,
        session_id="",
        turn_id="",
        job_id="",
        chain_ancestors=(),
        harness=f"room-{rid}",
    )
    delivered: list[dict[str, Any]] = []
    for m in recipients:
        prev_read = max(0, int(m["last_read_seq"]))
        unread_rows = board.list_team_messages(rid, after_seq=prev_read, limit=50)
        if not unread_rows:
            unread_rows = [stored]
        wakeup_text = _format_board_wakeup(rec, m["role"], unread_rows)

        target_addr = (
            f"{m['session_id']}:{m['branch_id']}"
            if (m["branch_id"] and ":" not in m["session_id"])
            else m["session_id"]
        )
        if m["machine_id"] and m["machine_id"] != "local":
            target_addr = f"{m['machine_id']}:{target_addr}"

        if caller_sid and not claim_send(caller_sid, agent_id=eff_caller.agent_id or "main"):
            raise refusal.agent_budget(
                "board_post",
                "sends this hour",
                max_sends_per_hour(agent_id=eff_caller.agent_id or "main"),
                "wait, or finish the work here",
            )
        with _clear_ambient_chain_ancestors():
            send_out = bus.bus_send(
                message=wakeup_text,
                to=target_addr,
                caller=wakeup_caller,
                wait_for_reply=False,
                _allow_role_target=False,
            )
        failed = send_out.startswith(("[send_message error]", "[send_message refused]"))
        if failed and caller_sid:
            release_send(caller_sid)
        new_read_seq = prev_read
        if not failed:
            new_read_seq = board.update_member_read_seq(rid, m["member_id"], seq)
        delivered.append({
            "role": m["role"],
            "session_id": m["session_id"],
            "machine_id": m["machine_id"],
            "from_seq": unread_rows[0]["seq"],
            "upto_seq": seq,
            "last_read_seq": new_read_seq,
            "ok": not failed,
            "delivery": send_out,
        })

    with contextlib.suppress(Exception):
        interface_link.broadcast({
            "type": "room_message_posted",
            "data": {
                "room_id": rid,
                "project_id": rec["project_id"],
                "seq": seq,
                "mentions": mentions,
                "message": message_dict,
            },
        })
    _broadcast_room_updated(board, rec, action="message")

    return {
        "room_id": rid,
        "seq": seq,
        "mentions": mentions,
        "delivered": delivered,
        "message": message_dict,
    }


def board_read(
    *,
    caller: CallerContext | None = None,
    room: str = "",
    since: int | None = None,
    limit: int = 30,
    mentions_only: bool = False,
    # Compatibility aliases for openprogram-sessions MCP & host_tools
    room_id: str = "",
    seqs: Collection[int] | None = None,
    status: bool = False,
    channel: str = "main",
) -> dict[str, Any]:
    """Read incremental messages (or roster status) from a Room's shared message board."""
    ensure_resolver_registered()
    _ = channel
    eff_caller = _resolve_effective_caller(caller)
    _pid, board, rec = _find_room_board(
        room or room_id,
        caller=eff_caller,
        include_closed=True,
    )
    rid = rec["room_id"]
    db = None
    with contextlib.suppress(Exception):
        from openprogram.runtime.context.session_database import default_db

        db = default_db()

    all_members = board.list_team_members(rid, include_inactive=True)
    caller_sid = eff_caller.session_id
    caller_member = next(
        (
            m
            for m in all_members
            if m["status"] == "active"
            and caller_sid
            and not m["machine_id"]
            and m["session_id"] == caller_sid
        ),
        None,
    )
    last_seq = board.last_team_message_seq(rid)
    eff_since = (
        max(0, int(since))
        if since is not None
        else (int(caller_member["last_read_seq"]) if caller_member is not None else 0)
    )

    if status:
        active_rows = [m for m in all_members if m["status"] == "active"]
        return {
            "room_id": rid,
            "last_seq": last_seq,
            "since": eff_since,
            "messages": [],
            "members": [_enrich_member_dict(board, rid, m, db=db) for m in active_rows],
        }

    role_to_session = {
        m["role"]: (
            f"{m['machine_id']}:{m['session_id']}"
            if (m["machine_id"] and m["machine_id"] != "local" and m["session_id"])
            else m["session_id"]
        )
        for m in all_members
        if m["session_id"]
    }
    if rec["lead_session_id"] and "orchestrator" not in role_to_session:
        role_to_session["orchestrator"] = rec["lead_session_id"]

    capped_limit = max(1, min(int(limit or 30), 500))
    scanned_max_seq = eff_since

    if seqs is not None:
        raw_rows = board.list_team_messages_by_seqs(rid, seqs)
        formatted = [_format_message_row(r, role_to_session) for r in raw_rows]
    elif not mentions_only:
        raw_rows = board.list_team_messages(rid, after_seq=eff_since, limit=capped_limit)
        formatted = [_format_message_row(r, role_to_session) for r in raw_rows]
        if raw_rows:
            scanned_max_seq = int(raw_rows[-1]["seq"])
    else:
        scan_batch = board.list_team_messages(rid, after_seq=eff_since, limit=max(capped_limit * 5, 200))
        caller_role = caller_member["role"].casefold() if caller_member is not None else ""
        formatted = []
        for r in scan_batch:
            scanned_max_seq = int(r["seq"])
            msg_obj = _format_message_row(r, role_to_session)
            msg_mentions = {tok.casefold() for tok in msg_obj["mentions"]}
            if "all" in msg_mentions or (caller_role and caller_role in msg_mentions):
                formatted.append(msg_obj)
                if len(formatted) >= capped_limit:
                    break

    if seqs is None and caller_member is not None and scanned_max_seq > caller_member["last_read_seq"]:
        board.update_member_read_seq(rid, caller_member["member_id"], scanned_max_seq)
        all_members = board.list_team_members(rid, include_inactive=True)

    active_rows = [m for m in all_members if m["status"] == "active"]
    return {
        "room_id": rid,
        "last_seq": last_seq,
        "since": eff_since,
        "messages": formatted,
        "members": [_enrich_member_dict(board, rid, m, db=db) for m in active_rows],
    }


def work_item(
    *,
    caller: CallerContext | None = None,
    action: str = "",
    room: str = "",
    item_id: str = "",
    title: str = "",
    description: str = "",
    owner_role: str = "",
    to_role: str = "",
    depends_on: list[str] | None = None,
    result: str = "",
    error: str = "",
    skills: list[str] | None = None,
    status: str = "",
    # Compatibility aliases for openprogram-sessions MCP & host_tools
    room_id: str = "",
    assignee: str = "",
    role: str = "",
    note: str = "",
    lease_seconds: float = 300.0,
) -> dict[str, Any]:
    """Create, list, claim, heartbeat, hand off, complete, or fail structured Room work items."""
    ensure_resolver_registered()
    eff_caller = _resolve_effective_caller(caller)
    verb = (action or "").strip().lower()
    if verb == "status":
        verb = "list"

    if verb not in {"create", "list", "claim", "heartbeat", "handoff", "complete", "fail", "update"}:
        raise ValueError(
            f"unknown work_item action {action!r} — use one of "
            "'create', 'list', 'claim', 'heartbeat', 'handoff', 'complete', 'fail', or 'update'."
        )

    if verb not in _READ_ONLY_WORK_ACTIONS:
        _require_mutation_allowed(eff_caller, "work_item")

    _pid, board, rec = _find_room_board(
        room or room_id,
        caller=eff_caller,
        include_closed=(verb == "list"),
    )
    rid = rec["room_id"]
    active_members = board.list_team_members(rid, include_inactive=False)
    caller_sid = eff_caller.session_id
    caller_member = next(
        (m for m in active_members if caller_sid and not m["machine_id"] and m["session_id"] == caller_sid),
        None,
    )

    explicit_actor = (owner_role or assignee or role or "").strip()
    if explicit_actor:
        actor_role = _normalize_role(explicit_actor)
    elif caller_member is not None:
        actor_role = caller_member["role"]
    elif caller_sid and caller_sid == rec["lead_session_id"]:
        actor_role = "orchestrator"
    else:
        actor_role = "owner"

    if verb == "list":
        board.reclaim_expired_leases()
        filter_status = (status or "").strip() or None
        items = _room_items(board, rid, status=filter_status)
        counts: dict[str, int] = {}
        for it in items:
            counts[it.status] = counts.get(it.status, 0) + 1
        return {
            "action": "list",
            "room_id": rid,
            "items": [_item_to_dict(it) for it in items],
            "summary": {"total": len(items), "by_status": counts},
        }

    if verb == "create":
        created = board.create_item(
            title,
            description=description,
            required_skills=skills or (),
            depends_on=depends_on or (),
            metadata={"room_id": rid},
        )
        if explicit_actor:
            claimed = board.claim(created.item_id, actor_role, lease_seconds=lease_seconds)
            if claimed is not None:
                created = claimed
            else:
                created = board.edit_item(created.item_id, metadata={"assigned_role": actor_role})
        board.touch_room(rid)
        _broadcast_room_updated(board, rec, action="work_item:create")
        return {
            "action": "create",
            "room_id": rid,
            "item": _item_to_dict(created),
        }

    clean_iid = (item_id or "").strip()

    if verb == "claim":
        board.reclaim_expired_leases()
        if not clean_iid:
            ready = [
                it
                for it in board.list_ready_items(limit=100)
                if not it.metadata.get("room_id") or str(it.metadata.get("room_id")) == rid
            ]
            if not ready:
                raise ValueError(f"no ready work items available to claim in room {rid}.")
            clean_iid = ready[0].item_id

        existing = board.get_item(clean_iid)
        if existing is None:
            raise KeyError(f"unknown work item: {clean_iid}")
        claimed = board.claim(clean_iid, actor_role, lease_seconds=lease_seconds)
        if claimed is None:
            if existing.status != "open":
                raise ValueError(
                    f"work item {clean_iid} cannot be claimed (status={existing.status!r}, owner={existing.owner_id!r})."
                )
            raise ValueError(f"work item {clean_iid} has unsatisfied dependencies.")
        if caller_sid:
            board.set_run(
                clean_iid,
                session_id=caller_sid,
                execution_id=eff_caller.job_id or None,
            )
            claimed = board.get_item(clean_iid) or claimed
        board.touch_room(rid)
        _broadcast_room_updated(board, rec, action="work_item:claim")
        return {
            "action": "claim",
            "room_id": rid,
            "item": _item_to_dict(claimed),
        }

    if not clean_iid:
        raise ValueError(f"`item_id` is required for work_item(action={verb!r}).")
    current = board.get_item(clean_iid)
    if current is None:
        raise KeyError(f"unknown work item: {clean_iid}")

    if verb == "heartbeat":
        renewed = board.heartbeat(clean_iid, actor_role, lease_seconds=lease_seconds)
        refreshed = board.get_item(clean_iid) or current
        return {
            "action": "heartbeat",
            "room_id": rid,
            "renewed": renewed,
            "item": _item_to_dict(refreshed),
        }

    if verb == "handoff":
        raw_target = (to_role or assignee or "").strip()
        if not raw_target:
            raise ValueError("`to_role` is required for work_item(action='handoff').")
        norm_target = _normalize_role(raw_target)
        handoff_note = (result or note or description or "").strip()

        if current.status == "open":
            claimed = board.claim(clean_iid, actor_role, lease_seconds=lease_seconds)
            if claimed is None:
                raise ValueError(f"cannot hand off open work item {clean_iid} with unsatisfied dependencies.")
            current = claimed

        from_owner = (
            str(current.owner_id)
            if (current.owner_id and actor_role in {"owner", "orchestrator"})
            else actor_role
        )
        updated = board.handoff(
            clean_iid,
            from_owner,
            norm_target,
            lease_seconds=lease_seconds,
            note=handoff_note,
        )
        board.touch_room(rid)

        summary_tail = f" — {handoff_note}" if handoff_note else ""
        post_res = board_post(
            caller=eff_caller,
            room=rid,
            text=f"@{norm_target} [handoff {updated.item_id}] {updated.title}{summary_tail}",
            sender_role=from_owner,
            kind="handoff",
            item_id=updated.item_id,
        )
        return {
            "action": "handoff",
            "room_id": rid,
            "item": _item_to_dict(updated),
            "board_post": post_res,
        }

    eff_owner = (
        str(current.owner_id)
        if (current.owner_id and actor_role in {"owner", "orchestrator"})
        else actor_role
    )

    if verb == "complete":
        out_text = (result or note or "").strip()
        updated = board.transition(
            clean_iid,
            "done",
            owner_id=eff_owner,
            note=out_text or "completed",
            output=out_text if out_text else None,
        )
        board.touch_room(rid)
        _broadcast_room_updated(board, rec, action="work_item:complete")
        return {
            "action": "complete",
            "room_id": rid,
            "item": _item_to_dict(updated),
        }

    if verb == "fail":
        err_text = (error or result or note or "failed").strip()
        updated = board.transition(
            clean_iid,
            "blocked",
            owner_id=eff_owner,
            note=err_text,
            output={"error": err_text},
        )
        board.touch_room(rid)
        _broadcast_room_updated(board, rec, action="work_item:fail")
        return {
            "action": "fail",
            "room_id": rid,
            "item": _item_to_dict(updated),
        }

    # verb == "update"
    updated = current
    if (title or "").strip() or (description or "").strip() or depends_on is not None:
        updated = board.edit_item(
            clean_iid,
            title=title.strip() if (title or "").strip() else None,
            description=description if (description or "").strip() else None,
            depends_on=depends_on,
            note=(note or "updated").strip(),
        )
    if (status or "").strip():
        out_val = (result or note or "").strip() or None
        updated = board.transition(
            clean_iid,
            status.strip(),
            owner_id=eff_owner,
            note=(note or result or status).strip(),
            output=out_val,
        )
    board.touch_room(rid)
    _broadcast_room_updated(board, rec, action="work_item:update")
    return {
        "action": "update",
        "room_id": rid,
        "item": _item_to_dict(updated),
    }


ensure_resolver_registered()


__all__ = [
    "board_post",
    "board_read",
    "ensure_resolver_registered",
    "get_room",
    "list_rooms",
    "reset_rooms_cache",
    "room_manage",
    "work_item",
]
