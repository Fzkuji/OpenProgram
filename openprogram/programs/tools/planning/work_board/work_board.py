"""work_board_manage & team_coordinate — the project's board of tasks and agent team coordination.

``work_board_manage`` has two groups of actions on the same tasks. The board's
own (``board``, ``add``, ``start``, ``take`` …; ``tasks`` and ``runs``) are for
agents of this project's conversations: a started task runs as a sub-agent and
its result waits to be accepted. The lease actions (``claim``, ``heartbeat``,
``transition`` …) are for workers that keep their own loop and hold a task
under a lease.
"""
from __future__ import annotations

from dataclasses import asdict
import json
from typing import Any

from openprogram.programs._host.runtime import ToolReturn, function
from openprogram.runtime.permissions import tool_profiles
from openprogram.runtime.conversation.peer_agents.team_coordinator import (
    TeamMember,
    team_coordinator_for_project,
)
from openprogram.state.store.project.work_board import work_board_for_project

_TASK_ACTIONS = (
    "board",
    "add",
    "edit",
    "move",
    "split",
    "start",
    "take",
    "report",
    "accept",
    "send_back",
    "remove",
    "restore",
)
_BOARD_ACTIONS = (
    *_TASK_ACTIONS,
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


def _board_text(view: dict[str, Any]) -> str:
    """The board as an agent reads it: a line per task, with its result while it waits."""
    limits = view["limits"]
    budget = f" of ${limits['budget_usd']:.2f}" if limits["budget_usd"] else ""
    lines = [f"Board of project {view['project']['name']}: {view['running']} of {limits['max_parallel']} tasks running, "
             f"${view['spent_usd']:.2f}{budget} spent. "
             + ("The coordinator accepts finished tasks." if limits["agent_accepts"] else "The person accepts finished tasks.")]
    for row in view["items"]:
        if row["state"] == "removed":
            continue
        line = f"- {row['id']} [{row['state']}] {row['title']}"
        if row["agent"]:
            line += f" (agent: {row['agent']})"
        if row["parent_id"]:
            line += f" (part of {row['parent_id']})"
        if row["waiting_for"]:
            line += f" (waits for {', '.join(row['waiting_for'])})"
        lines.append(line)
        if row["problem_text"]:
            lines.append(f"    problem: {row['problem_text'][:300]}")
        if row["state"] == "review" and row["result"]:
            lines.append(f"    result: {row['result'][:600]}")
    if len(lines) == 1:
        lines.append("It has no tasks yet.")
    return "\n".join(lines)


def _of_another() -> bool:
    """Whether the calling turn has less than the owner's rights. The board starts tasks as the owner, so what
    such a turn writes waits until a person starts it."""
    from openprogram.runtime.agent.turns.request import get_turn_request

    request = get_turn_request()
    return request is not None and getattr(request, "authority_tier", None) not in (None, "owner")


def _task_action(act: str, project_id: str, own_project: str, args: dict[str, Any]) -> ToolReturn:
    from openprogram.programs.tools.planning.work_board import runs, service, tasks

    if act in ("start", "take", "report") and project_id != own_project:
        return _err(f"{act} works on the board of this conversation's project only")
    if act == "board":
        view = service.view(project_id)
        return ToolReturn(text=_board_text(view), is_error=False, json_data=view)
    item_id = str(args.get("item_id") or "")
    if act == "start":
        item, started = runs.start_for_agent(project_id, item_id)
        return ToolReturn(text=f"Task {item.item_id} runs.\n{started}", is_error=False,
                          json_data={"item_id": item.item_id, "execution_id": item.execution_id})
    board = tasks.board_of(project_id)
    try:
        if act == "take":
            feedback = str(tasks.item_of(board, item_id).metadata.get("feedback") or "")
            item = runs.take(project_id, item_id)
            return ToolReturn(text=f"You work on task {item.item_id}.\n\n{runs.task_text(board, item, feedback=feedback)}\n"
                                   "Call report with the result when you are done.",
                              is_error=False, json_data={"item_id": item.item_id})
        if act == "report":
            item = runs.report(project_id, item_id, str(args.get("note") or args.get("description") or ""))
        elif act == "accept":
            item = runs.accept(project_id, item_id, by_agent=True)
        elif act == "send_back":
            item = runs.send_back_for_agent(project_id, item_id, str(args.get("note") or ""))
        elif act == "add":
            item = tasks.add(board, args, made_by=str(args.get("made_by") or "agent"))
        elif act == "remove" and tasks.item_of(board, item_id).status in ("review", "done"):
            return _err("the person decides about a finished task")
        else:
            args = {**args, "made_by": args.get("made_by") or "agent"}
            item = {"edit": tasks.edit, "move": tasks.move, "split": tasks.split, "remove": tasks.remove,
                    "restore": tasks.restore}[act](board, args)
    finally:
        tasks.changed(project_id)
    if act in ("add", "edit", "split", "remove", "restore"):
        runs.pump_soon(project_id)
    parts = [known.item_id for known in board.list_items() if known.parent_id == item.item_id] if act == "split" else []
    said = {"add": "Added", "edit": "Changed", "move": "Moved", "split": f"Split into {', '.join(parts)}:", "report": "Reported on",
            "accept": "Accepted", "send_back": "Sent back", "remove": "Removed", "restore": "Restored"}[act]
    return ToolReturn(text=f"{said} task {item.item_id} ({item.title}).", is_error=False,
                      json_data={"item_id": item.item_id, "status": item.status, **({"parts": parts} if parts else {})})


def _work_board_impl(
    action: str,
    project_id: str = "",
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
    agent: str | None = None,
    worktree: bool | None = None,
    parent_id: str = "",
    before_id: str = "",
    parts: list[str] | None = None,
) -> ToolReturn:
    from openprogram.programs.tools.planning.work_board import tasks
    from openprogram.runtime.execution.run_control import get_current_session_id

    act = (action or "").strip().lower()
    if act not in _BOARD_ACTIONS:
        return _err(f"action must be one of {', '.join(_BOARD_ACTIONS)}")
    session_id = get_current_session_id()
    own_project = tasks.project_of(session_id)
    project_id = (project_id or "").strip() or own_project
    if act in _TASK_ACTIONS:
        try:
            return _task_action(act, project_id, own_project, {
                "item_id": item_id, "title": title or None, "description": description or None, "note": note,
                "depends_on": depends_on, "agent": agent, "worktree": worktree, "parent_id": parent_id,
                "before_id": before_id, "parts": parts, "made_by": session_id, **({"hold": True} if _of_another() else {})})
        except (KeyError, ValueError, RuntimeError) as exc:
            return _err(str(exc))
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
                metadata={"hold": True} if _of_another() else None,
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
        if act in ("transition", "handoff") and (refusal := tasks.lease_refusal(board, item_id.strip())):
            return _err(refusal)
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
        "The board of this project: the tasks of a larger piece of work, with their order, dependencies, state and "
        "results. The person sees it on the project's Board page. Use it when the person asks for the board or wants "
        "work split into tasks that several agents do; for the steps of your own turn use the todo list. "
        "board shows it. add (title, description, depends_on, agent, parent_id), edit, move (before_id), split (parts), "
        "remove, restore change tasks. start runs a ready task as a sub-agent of yours, in a git worktree when it can; "
        "its result comes back to you as a notice. take: you do the task yourself in this conversation; report (note) ends it. "
        "A finished task waits for the person to accept it, unless the board lets you accept and send_back (note). "
        "Workers with leases of their own use create, list, list_ready, claim, heartbeat, transition, handoff, "
        "reclaim_expired, summary."
    ),
    toolset=["core"],
)
def work_board_manage(
    action: str,
    project_id: str = "",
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
    agent: str | None = None,
    worktree: bool | None = None,
    parent_id: str = "",
    before_id: str = "",
    parts: list[str] | None = None,
) -> ToolReturn:
    """The tasks of the project's board. ``project_id`` is this conversation's project when it is left out;
    ``worktree`` false lets a task work in the project folder itself."""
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
        agent=agent,
        worktree=worktree,
        parent_id=parent_id,
        before_id=before_id,
        parts=parts,
    )


# Reading the board is a read: it needs no review, and it may run beside others.
tool_profiles.register("work_board_manage", tool_profiles.ToolProfile(
    reads_only=lambda args: str((args or {}).get("action") or "").strip().lower() in ("board", "list", "list_ready", "summary"),
))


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
