"""work_board_manage & team_coordinate — persistent DAG work board and agent team coordination."""
from __future__ import annotations

from dataclasses import asdict
import json
from typing import Any

from openprogram.programs._host.runtime import ToolReturn, function
from openprogram.runtime.conversation.peer_agents.team_coordinator import (
    TeamMember,
    team_coordinator_for_project,
)
from openprogram.state.store.project.work_board import work_board_for_project

_BOARD_ACTIONS = (
    "create",
    "list",
    "list_ready",
    "claim",
    "heartbeat",
    "transition",
    "handoff",
    "reclaim_expired",
    "summary",
)
_TEAM_ACTIONS = (
    "register_member",
    "assign_next",
    "handoff",
    "post_message",
    "read_messages",
    "status",
)


def _ok_json(payload: Any) -> ToolReturn:
    return ToolReturn(
        text=json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        is_error=False,
        json_data=payload if isinstance(payload, dict) else {"result": payload},
    )


def _err(msg: str) -> ToolReturn:
    return ToolReturn(text=f"[work_board error] {msg}", is_error=True)


def _work_board_impl(
    action: str,
    project_id: str = "default",
    item_id: str = "",
    title: str = "",
    description: str = "",
    owner_id: str = "",
    status: str = "",
    required_skills: list[str] | None = None,
    depends_on: list[str] | None = None,
    priority: int = 0,
    note: str = "",
    to_owner_id: str = "",
    lease_seconds: float = 300.0,
) -> ToolReturn:
    act = (action or "").strip().lower()
    if act not in _BOARD_ACTIONS:
        return _err(f"action must be one of {', '.join(_BOARD_ACTIONS)}")
    try:
        board = work_board_for_project(project_id)
        if act == "create":
            if not title.strip():
                return _err("create requires title")
            dep_ids = tuple(str(dep_id).strip() for dep_id in (depends_on or ()) if str(dep_id).strip())
            item = board.create_item(
                title.strip(),
                description=description,
                priority=int(priority),
                required_skills=tuple(required_skills or ()),
                depends_on=dep_ids,
            )
            return _ok_json(asdict(item))
        if act == "list":
            items = board.list_items(status=status.strip() or None)
            return _ok_json({"items": [asdict(i) for i in items]})
        if act == "list_ready":
            items = board.list_ready_items(skills=required_skills)
            return _ok_json({"items": [asdict(i) for i in items]})
        if act == "summary":
            return _ok_json(asdict(board.summary()))
        if act == "reclaim_expired":
            return _ok_json({"reclaimed": board.reclaim_expired_leases()})

        if not item_id.strip():
            return _err(f"{act} requires item_id")
        if act == "claim":
            if not owner_id.strip():
                return _err("claim requires owner_id")
            claimed = board.claim(item_id.strip(), owner_id.strip(), lease_seconds=lease_seconds)
            if claimed is None:
                return _err(f"work item {item_id!r} cannot be claimed (not ready or already claimed)")
            return _ok_json(asdict(claimed))
        if act == "heartbeat":
            if not owner_id.strip():
                return _err("heartbeat requires owner_id")
            ok = board.heartbeat(item_id.strip(), owner_id.strip(), lease_seconds=lease_seconds)
            return _ok_json({"ok": ok, "item_id": item_id.strip()})
        if act == "transition":
            if not status.strip():
                return _err("transition requires status")
            updated = board.transition(
                item_id.strip(),
                status.strip(),
                owner_id=owner_id.strip() or None,
                note=note,
                lease_seconds=lease_seconds,
            )
            return _ok_json(asdict(updated))
        if act == "handoff":
            if not owner_id.strip() or not to_owner_id.strip():
                return _err("handoff requires owner_id (sender) and to_owner_id")
            handed = board.handoff(
                item_id.strip(),
                owner_id.strip(),
                to_owner_id.strip(),
                lease_seconds=lease_seconds,
                note=note,
            )
            return _ok_json(asdict(handed))
    except (KeyError, ValueError, RuntimeError) as exc:
        return _err(str(exc))
    return _err("unhandled action")


def _team_coordinate_impl(
    action: str,
    project_id: str = "default",
    member_id: str = "",
    role: str = "",
    skills: list[str] | None = None,
    from_member_id: str = "",
    to_member_id: str = "",
    item_id: str = "",
    body: str = "",
    recipient_id: str = "",
    note: str = "",
    after_seq: int = 0,
    max_concurrent: int = 1,
    lease_seconds: float = 300.0,
) -> ToolReturn:
    act = (action or "").strip().lower()
    if act not in _TEAM_ACTIONS:
        return _err(f"action must be one of {', '.join(_TEAM_ACTIONS)}")
    try:
        coord = team_coordinator_for_project(project_id)
        if act == "status":
            return _ok_json(coord.team_status())
        if act == "register_member":
            if not member_id.strip():
                return _err("register_member requires member_id")
            coord.register_member(
                TeamMember(
                    member_id=member_id.strip(),
                    role=role.strip() or "agent",
                    skills=tuple(skills or ()),
                    max_concurrent=max(1, int(max_concurrent)),
                )
            )
            return _ok_json(coord.team_status())
        if act == "assign_next":
            if not member_id.strip():
                return _err("assign_next requires member_id")
            assigned = coord.assign_next_ready(member_id.strip(), lease_seconds=lease_seconds)
            return _ok_json({"assigned": asdict(assigned) if assigned is not None else None})
        if act == "handoff":
            if not (item_id.strip() and from_member_id.strip() and to_member_id.strip()):
                return _err("handoff requires item_id, from_member_id, and to_member_id")
            handed = coord.handoff(
                item_id.strip(),
                from_member_id.strip(),
                to_member_id.strip(),
                note=note,
                lease_seconds=lease_seconds,
            )
            return _ok_json(asdict(handed))
        if act == "post_message":
            if not member_id.strip() or not body:
                return _err("post_message requires member_id and body")
            msg = coord.post_message(
                member_id.strip(),
                body,
                recipient_id=recipient_id.strip() or None,
            )
            return _ok_json(asdict(msg))
        if act == "read_messages":
            msgs = coord.read_messages(
                recipient_id=recipient_id.strip() or None,
                after_seq=max(0, int(after_seq)),
            )
            return _ok_json({"messages": [asdict(m) for m in msgs]})
    except (KeyError, ValueError, RuntimeError) as exc:
        return _err(str(exc))
    return _err("unhandled action")


@function(
    name="work_board_manage",
    description=(
        "Manage the persistent project work-board DAG and leases across sessions/agents "
        "(create, list, list_ready, claim, heartbeat, transition, handoff, reclaim_expired, summary)."
    ),
    toolset=["core"],
)
def work_board_manage(
    action: str,
    project_id: str = "default",
    item_id: str = "",
    title: str = "",
    description: str = "",
    owner_id: str = "",
    status: str = "",
    required_skills: list[str] | None = None,
    depends_on: list[str] | None = None,
    priority: int = 0,
    note: str = "",
    to_owner_id: str = "",
    lease_seconds: float = 300.0,
) -> ToolReturn:
    """Inspect or mutate persistent project work-board items."""
    return _work_board_impl(
        action,
        project_id=project_id,
        item_id=item_id,
        title=title,
        description=description,
        owner_id=owner_id,
        status=status,
        required_skills=required_skills,
        depends_on=depends_on,
        priority=priority,
        note=note,
        to_owner_id=to_owner_id,
        lease_seconds=lease_seconds,
    )


@function(
    name="team_coordinate",
    description=(
        "Coordinate multi-agent teams backed by the persistent project work board "
        "(register_member, assign_next, handoff, post_message, read_messages, status)."
    ),
    toolset=["core"],
)
def team_coordinate(
    action: str,
    project_id: str = "default",
    member_id: str = "",
    role: str = "",
    skills: list[str] | None = None,
    from_member_id: str = "",
    to_member_id: str = "",
    item_id: str = "",
    body: str = "",
    recipient_id: str = "",
    note: str = "",
    after_seq: int = 0,
    max_concurrent: int = 1,
    lease_seconds: float = 300.0,
) -> ToolReturn:
    """Coordinate team members, assignments, handoffs, and mailboxes."""
    return _team_coordinate_impl(
        action,
        project_id=project_id,
        member_id=member_id,
        role=role,
        skills=skills,
        from_member_id=from_member_id,
        to_member_id=to_member_id,
        item_id=item_id,
        body=body,
        recipient_id=recipient_id,
        note=note,
        after_seq=after_seq,
        max_concurrent=max_concurrent,
        lease_seconds=lease_seconds,
    )


__all__ = [
    "_team_coordinate_impl",
    "_work_board_impl",
    "team_coordinate",
    "work_board_manage",
]
