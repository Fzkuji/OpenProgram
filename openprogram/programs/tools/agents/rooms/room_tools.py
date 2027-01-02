"""LLM-callable Room, Shared Message Board, and Work Item tools."""
from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any

from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles

_ROOM_READ_ACTIONS = frozenset({"list", "status", "inspect"})
_WORK_READ_ACTIONS = frozenset({"list", "status"})

_ROOM_MANAGE_DESC = (
    "Create, inspect, list, spawn members into, attach existing sessions to, detach members from, "
    "or close a Multi-Agent Collaboration Room across OpenProgram and external harnesses "
    "(Codex, Claude Code, Antigravity, Cursor, Gemini CLI, DeepSeek Harness, Hermes, paired computers).\n"
    "Actions:\n"
    "  * action=\"create\" — create a Room (`name`, optional `goal`, `project_id`, `role` defaulting to `@orchestrator`);\n"
    "  * action=\"spawn\"  — spawn a new harness session bound to `@role` (`room`, `role`, optional `harness`, `model`, "
    "`working_dir`, `isolation=\"worktree\"`, `brief`, `permission_mode`) and wake it on the shared board;\n"
    "  * action=\"attach\" — attach an existing local (`session_id`) or remote (`machine_id:session_id`) session as `@role`;\n"
    "  * action=\"remove\" — detach `@role` from the Room (`stop_session=true` also cancels its active run);\n"
    "  * action=\"close\"  — close the Room;\n"
    "  * action=\"status\" — inspect full Room roster, recent board messages, and work items;\n"
    "  * action=\"list\"   — list active Rooms."
)

_BOARD_POST_DESC = (
    "Post a message to a Collaboration Room's shared message board (`room`, `text`, optional `kind`, `item_id`). "
    "Mentions like `@coder`, `@reviewer`, or `@all` automatically wake the mentioned active Room members "
    "with incremental unread board context and advance their read cursor."
)

_BOARD_READ_DESC = (
    "Read incremental messages from a Collaboration Room's shared message board (`room`, optional `since`, "
    "`limit`, `mentions_only`, `seqs`, `status`). Defaults `since` to the caller's `last_read_seq` and advances it."
)

_WORK_ITEM_DESC = (
    "Manage structured work items on a Collaboration Room's dependency/lease Work Board.\n"
    "Actions: `create` (`title`, `description`, `depends_on`, `skills`, `owner_role`), "
    "`list`, `claim` (`item_id`), `heartbeat` (`item_id`), "
    "`handoff` (`item_id`, `to_role`, `result` — transfers lease, posts to the shared board, and wakes `@to_role`), "
    "`complete` (`item_id`, `result`), `fail` (`item_id`, `error`)."
)


def _action_lower(args: Mapping[str, Any] | None) -> str:
    return str((args or {}).get("action") or "").strip().lower()


def _room_reads_only(args: Mapping[str, Any] | None) -> bool:
    return _action_lower(args) in _ROOM_READ_ACTIONS


def _room_capability(args: Mapping[str, Any] | None) -> str:
    return "fs.read" if _room_reads_only(args) else "runtime.control"


def _work_reads_only(args: Mapping[str, Any] | None) -> bool:
    return _action_lower(args) in _WORK_READ_ACTIONS


def _work_capability(args: Mapping[str, Any] | None) -> str:
    return "fs.read" if _work_reads_only(args) else "runtime.control"


tool_profiles.register(
    "room_manage",
    tool_profiles.ToolProfile(capability=_room_capability, reads_only=_room_reads_only),
)
tool_profiles.register(
    "board_post",
    tool_profiles.ToolProfile(
        capability=lambda _args: "runtime.control",
        reads_only=lambda _args: False,
    ),
)
tool_profiles.register(
    "board_read",
    tool_profiles.ToolProfile(
        capability=lambda _args: "fs.read",
        reads_only=lambda _args: True,
    ),
)
tool_profiles.register(
    "work_item",
    tool_profiles.ToolProfile(capability=_work_capability, reads_only=_work_reads_only),
)


def _dump_result(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _room_manage_impl(
    action: str,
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
    room_id: str = "",
    title: str = "",
    prompt: str = "",
    description: str = "",
) -> str:
    from openprogram.runtime.conversation.peer_agents import rooms

    try:
        res = rooms.room_manage(
            action=action,
            room=room,
            name=name,
            goal=goal,
            project_id=project_id,
            role=role,
            session_id=session_id,
            branch_id=branch_id,
            machine_id=machine_id,
            harness=harness,
            model=model,
            working_dir=working_dir,
            isolation=isolation,
            brief=brief,
            permission_mode=permission_mode,
            stop_session=stop_session,
            room_id=room_id,
            title=title,
            prompt=prompt,
            description=description,
        )
    except (KeyError, PermissionError, ValueError) as exc:
        msg = exc.args[0] if exc.args else str(exc)
        return msg if str(msg).startswith("[room_manage error]") else f"[room_manage error] {msg}"
    return _dump_result(res)


@function(name="room_manage", description=_ROOM_MANAGE_DESC, toolset=["core"])
def room_manage(
    action: str,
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
    room_id: str = "",
    title: str = "",
    prompt: str = "",
    description: str = "",
) -> str:
    """Create, populate, inspect, or close a Multi-Agent Collaboration Room.

    Args:
        action: One of ``"create"``, ``"spawn"``, ``"attach"``, ``"remove"``,
            ``"close"``, ``"status"``, or ``"list"``.
        room: Room id or room name (optional when caller belongs to one active room).
        name: Room display name (for ``action="create"``) or member session title.
        goal: Shared objective for the Room (for ``action="create"``).
        project_id: Project id owning the Room's persistent work board.
        role: Member role handle addressed as ``@role`` (e.g. ``"coder"``, ``"reviewer"``).
        session_id: Existing local session id or ``machine_id:session_id`` (for ``attach``/``remove``).
        branch_id: Specific branch head id to bind (optional).
        machine_id: Paired remote machine id when attaching a remote session (optional).
        harness: Execution engine for ``spawn`` (``openprogram``, ``codex``, ``claude-code``,
            ``antigravity``, ``cursor``, ``gemini-cli``, ``deepseek-harness``, ``hermes``).
        model: Optional model override for ``spawn``.
        working_dir: Working directory for the spawned member session.
        isolation: Set ``"worktree"`` on ``spawn`` to isolate the member in a dedicated git worktree.
        brief: Onboarding assignment posted to the shared board to wake the member immediately.
        permission_mode: Permission ceiling for ``spawn`` (clamped to caller's ``MODE_RANK``).
        stop_session: When true on ``remove`` or ``close``, stop active execution on detached sessions.
        room_id: Alias for ``room``.
        title: Alias for ``name``.
        prompt: Alias for ``brief``.
        description: Alias for ``goal``.
    """
    return _room_manage_impl(
        action=action,
        room=room,
        name=name,
        goal=goal,
        project_id=project_id,
        role=role,
        session_id=session_id,
        branch_id=branch_id,
        machine_id=machine_id,
        harness=harness,
        model=model,
        working_dir=working_dir,
        isolation=isolation,
        brief=brief,
        permission_mode=permission_mode,
        stop_session=stop_session,
        room_id=room_id,
        title=title,
        prompt=prompt,
        description=description,
    )


def _board_post_impl(
    text: str = "",
    room: str = "",
    sender_role: str = "",
    kind: str = "note",
    item_id: str = "",
    room_id: str = "",
    message: str = "",
    channel: str = "main",
) -> str:
    from openprogram.runtime.conversation.peer_agents import rooms

    try:
        res = rooms.board_post(
            room=room,
            text=text,
            sender_role=sender_role,
            kind=kind,
            item_id=item_id,
            room_id=room_id,
            message=message,
            channel=channel,
        )
    except (KeyError, PermissionError, ValueError) as exc:
        msg = exc.args[0] if exc.args else str(exc)
        return msg if str(msg).startswith("[board_post error]") else f"[board_post error] {msg}"
    return _dump_result(res)


@function(name="board_post", description=_BOARD_POST_DESC, toolset=["core"])
def board_post(
    text: str = "",
    room: str = "",
    sender_role: str = "",
    kind: str = "note",
    item_id: str = "",
    room_id: str = "",
    message: str = "",
    channel: str = "main",
) -> str:
    """Post a message to a Room's shared message board and wake ``@mentioned`` members.

    Args:
        text: Message text to post (use ``@role`` or ``@all`` to wake Room members).
        room: Target Room id or name (optional when caller belongs to one active Room).
        sender_role: Explicit sender role override (defaults to caller's bound Room role).
        kind: Message category (``"note"``, ``"brief"``, ``"handoff"``, ``"decision"``, ``"result"``).
        item_id: Optional associated work item id.
        room_id: Alias for ``room``.
        message: Alias for ``text``.
        channel: Optional board channel name (defaults to ``"main"``).
    """
    return _board_post_impl(
        text=text,
        room=room,
        sender_role=sender_role,
        kind=kind,
        item_id=item_id,
        room_id=room_id,
        message=message,
        channel=channel,
    )


def _board_read_impl(
    room: str = "",
    since: int | None = None,
    limit: int = 30,
    mentions_only: bool = False,
    room_id: str = "",
    seqs: list[int] | None = None,
    status: bool = False,
    channel: str = "main",
) -> str:
    from openprogram.runtime.conversation.peer_agents import rooms

    try:
        res = rooms.board_read(
            room=room,
            since=since,
            limit=limit,
            mentions_only=mentions_only,
            room_id=room_id,
            seqs=seqs,
            status=status,
            channel=channel,
        )
    except (KeyError, PermissionError, ValueError) as exc:
        msg = exc.args[0] if exc.args else str(exc)
        return msg if str(msg).startswith("[board_read error]") else f"[board_read error] {msg}"
    return _dump_result(res)


@function(name="board_read", description=_BOARD_READ_DESC, toolset=["core"])
def board_read(
    room: str = "",
    since: int | None = None,
    limit: int = 30,
    mentions_only: bool = False,
    room_id: str = "",
    seqs: list[int] | None = None,
    status: bool = False,
    channel: str = "main",
) -> str:
    """Read messages or roster status from a Room's shared message board.

    Args:
        room: Target Room id or name (optional when caller belongs to one active Room).
        since: Sequence cursor; returns messages strictly after ``since`` (defaults to caller's ``last_read_seq``).
        limit: Maximum messages to return (1..500, default 30).
        mentions_only: When true, filter to messages mentioning the caller's ``@role`` or ``@all``.
        room_id: Alias for ``room``.
        seqs: Specific message sequence numbers to fetch instead of a range.
        status: When true, return current Room roster status without advancing ``last_read_seq``.
        channel: Optional board channel name (defaults to ``"main"``).
    """
    return _board_read_impl(
        room=room,
        since=since,
        limit=limit,
        mentions_only=mentions_only,
        room_id=room_id,
        seqs=seqs,
        status=status,
        channel=channel,
    )


def _work_item_impl(
    action: str,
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
    room_id: str = "",
    assignee: str = "",
    role: str = "",
    note: str = "",
    lease_seconds: float = 300.0,
) -> str:
    from openprogram.runtime.conversation.peer_agents import rooms

    try:
        res = rooms.work_item(
            action=action,
            room=room,
            item_id=item_id,
            title=title,
            description=description,
            owner_role=owner_role,
            to_role=to_role,
            depends_on=depends_on,
            result=result,
            error=error,
            skills=skills,
            status=status,
            room_id=room_id,
            assignee=assignee,
            role=role,
            note=note,
            lease_seconds=lease_seconds,
        )
    except (KeyError, PermissionError, ValueError) as exc:
        msg = exc.args[0] if exc.args else str(exc)
        return msg if str(msg).startswith("[work_item error]") else f"[work_item error] {msg}"
    return _dump_result(res)


@function(name="work_item", description=_WORK_ITEM_DESC, toolset=["core"])
def work_item(
    action: str,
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
    room_id: str = "",
    assignee: str = "",
    role: str = "",
    note: str = "",
    lease_seconds: float = 300.0,
) -> str:
    """Create, list, claim, heartbeat, hand off, complete, or fail Room work items.

    Args:
        action: One of ``"create"``, ``"list"``, ``"claim"``, ``"heartbeat"``,
            ``"handoff"``, ``"complete"``, ``"fail"``, or ``"update"``.
        room: Target Room id or name (optional when caller belongs to one active Room).
        item_id: Work item id (required for heartbeat/handoff/complete/fail/update).
        title: Work item title (for ``create``/``update``).
        description: Detailed specification or acceptance criteria.
        owner_role: Role claiming or owning the item.
        to_role: Recipient ``@role`` for ``action="handoff"`` (automatically posts & wakes ``@to_role``).
        depends_on: Prerequisite work item ids that must complete before this item is ready.
        result: Completion summary or handoff note.
        error: Failure reason when ``action="fail"`` (transitions item to ``"blocked"``).
        skills: Optional required skill tags.
        status: Filter status for ``list`` or target status for ``update``.
        room_id: Alias for ``room``.
        assignee: Alias for ``owner_role`` / ``to_role``.
        role: Alias for ``owner_role``.
        note: Alias for ``result``.
        lease_seconds: Claim/handoff lease duration in seconds (default 300).
    """
    return _work_item_impl(
        action=action,
        room=room,
        item_id=item_id,
        title=title,
        description=description,
        owner_role=owner_role,
        to_role=to_role,
        depends_on=depends_on,
        result=result,
        error=error,
        skills=skills,
        status=status,
        room_id=room_id,
        assignee=assignee,
        role=role,
        note=note,
        lease_seconds=lease_seconds,
    )


__all__ = [
    "_board_post_impl",
    "_board_read_impl",
    "_room_manage_impl",
    "_work_item_impl",
    "board_post",
    "board_read",
    "room_manage",
    "work_item",
]
