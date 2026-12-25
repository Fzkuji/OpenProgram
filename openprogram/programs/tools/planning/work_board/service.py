"""The board of a project as every client shows it, and the changes a person makes on it.

``view`` is the one picture of a board (web page, terminal, command line);
``act`` carries out one change by name. ``view(live=False)`` and the actions of
:data:`OFFLINE` need no running Worker, so the command line can use them on
its own; everything that starts, stops or accepts work belongs to the Worker.
"""
from __future__ import annotations

from typing import Any, Callable

from openprogram.programs.tools.planning.work_board import tasks
from openprogram.programs.tools.planning.work_board.tasks import BoardError
from openprogram.state.store.project.work_board import ProjectWorkBoard, WorkItem

#: The four columns of the board, in their order; ``removed`` tasks are listed apart.
GROUPS = ("todo", "working", "attention", "done")
_GROUP_OF = {
    "ready": "todo", "waiting": "todo", "queued": "todo", "split": "todo", "sent_back": "todo",
    "starting": "working", "working": "working", "claimed": "working",
    "needs_input": "attention", "review": "attention", "failed": "attention", "stopped": "attention",
    "interrupted": "attention", "budget": "attention", "not_started": "attention",
    "conversation_deleted": "attention", "blocked": "attention",
    "done": "done", "removed": "removed",
}
STATES = tuple(_GROUP_OF)
CONTINUE_TEXT = ("Go on with the task from where the work stopped. Look at the actual state first; "
                 "your last message is the result.")


def _state(item: WorkItem, waiting: list[str], alive: str | None, asks: bool) -> str:
    if item.status == "cancelled":
        return "removed"
    if item.status == "done":
        return "done"
    if alive == "starting":
        return "starting"
    if alive is not None:
        return "needs_input" if asks else "working"
    if item.status == "claimed" or (item.status == "in_progress" and item.lease_expires_at is not None):
        return "claimed"
    if item.status == "in_progress":
        return "working"
    if item.status == "review":
        return "review"
    if item.metadata.get("split"):
        return "split"  # its parts are worked on, whatever came of an earlier run of the whole
    if item.status == "blocked":
        problem = str(tasks.run_of(item).get("problem") or "")
        return problem if problem in _GROUP_OF else "blocked"
    if item.metadata.get("queued"):
        return "queued"
    return "waiting" if waiting else "ready"


def _waits() -> tuple[set[str], set[str]]:
    """The executions and the conversations that wait for an answer of the person."""
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.waits import DurableWaitStore

    executions: set[str] = set()
    sessions: set[str] = set()
    for wait in DurableWaitStore(default_store()).list_open():
        executions.add(str(wait.execution_id))
        if asked_in := wait.request.get("asked_in_session"):
            sessions.add(str(asked_in))
    return executions, sessions


def _row(item: WorkItem, by_id: dict[str, WorkItem], parts: list[WorkItem], **live: Any) -> dict[str, Any]:
    from openprogram.programs.tools.planning.work_board import runs

    run = tasks.run_of(item)
    waiting = tasks.waiting_for(item, by_id)
    state = _state(item, waiting, live.get("alive"), bool(live.get("asks")))
    kept = [part for part in parts if part.status != "cancelled"]
    if state not in ("done", "removed", "review", "split") and item.session_id and live.get("gone"):
        state = "conversation_deleted" if item.status in ("blocked", "in_progress") else state
    return {
        "id": item.item_id, "title": item.title, "description": item.description,
        "state": state, "group": _GROUP_OF[state],
        "agent": item.metadata.get("agent") or "", "worktree": item.metadata.get("worktree") is not False,
        "depends_on": list(item.depends_on), "waiting_for": waiting, "parent_id": item.parent_id,
        "parts": {"done": sum(part.status == "done" for part in kept), "total": len(kept)} if kept else None,
        "session_id": None if live.get("gone") else item.session_id,
        "where": run.get("where"), "agent_name": run.get("agent_name") or None,
        "owner": item.owner_id if state == "claimed" else None,
        "started_at": run.get("started_at"), "ended_at": run.get("ended_at"),
        "problem_text": run.get("problem_text") or "" if item.status == "blocked" and state != "split" else "",
        "problem_text_zh": run.get("problem_text_zh") or "" if item.status == "blocked" and state != "split" else "",
        "changes": run.get("changes") or None, "result": tasks.result_text(item),
        "cost_usd": round(runs.cost_of(item), 4), "from_agent": bool(item.metadata.get("made_by")),
        "created_at": item.created_at, "updated_at": item.updated_at,
    }


def _repository_shown(path: str) -> bool:
    """Whether a folder looks like a git repository, without asking git at every read."""
    from pathlib import Path

    try:
        folder = Path(path)
        return bool(path) and any((place / ".git").exists() for place in (folder, *folder.parents))
    except OSError:
        return False


def view(project_id: str, *, live: bool = True) -> dict[str, Any]:
    """The whole board. ``live``: in the Worker, whose executions say what runs."""
    from openprogram.programs.tools.planning.work_board import runs
    from openprogram.state.store.project.project_store import folder_is_here

    project = tasks.require_project(project_id)
    here = folder_is_here(project)
    base = {"project": {"id": project.id, "name": project.name, "path": project.path,
                        "worktrees": here and _repository_shown(project.path)}}
    if not tasks.exists(project_id):
        # Looking at a project that has no board makes none.
        return {**base, "items": [], "limits": tasks.limits({}), "spent_usd": 0.0, "running": 0, "held": None,
                "coordinator": None}
    running = runs.reconcile(project_id) if live else None
    board = tasks.board_of(project_id)
    items, settings = board.list_items(), board.settings()
    limits = tasks.limits(settings)
    by_id = {item.item_id: item for item in items}
    asked_by, asked_in = _waits() if running is not None and (running.ids or running.sessions) else (set(), set())
    rows = []
    for item in items:
        facts: dict[str, Any] = {"gone": bool(item.session_id) and not runs.conversation_exists(item.session_id)}
        if running is not None:
            facts["alive"] = running.of(item)
            facts["asks"] = item.execution_id in asked_by or (
                tasks.run_of(item).get("where") == "conversation"
                and (item.session_id in asked_in or _asks(asked_by, item)))
        rows.append(_row(item, by_id, tasks.children(items, item.item_id), **facts))
    used = runs.spent(board, items, settings)
    at_work = sum(item.status in ("in_progress", "claimed") for item in items)
    held = None
    if limits["budget_usd"] and used >= limits["budget_usd"]:
        held = "budget"
    elif at_work >= limits["max_parallel"] and any(row["state"] == "queued" for row in rows):
        held = "parallel"
    coordinator = str(settings.get("coordinator") or "")
    if coordinator and not runs.conversation_exists(coordinator):
        coordinator = ""
    if running is not None and held is None and at_work < limits["max_parallel"] and (
            any(row["state"] == "queued" and not row["waiting_for"] for row in rows)
            or (limits["auto_start"] and any(not item.metadata.get("hold") for item in runs.ready_items(items)))
            or (coordinator and settings.get("notes") and not running.sessions.get(coordinator))):
        # After a restart nobody was told that there is room: opening the board goes on with it.
        runs.pump_soon(project_id)
    return {
        **base, "items": rows, "limits": limits, "spent_usd": round(used, 4), "running": at_work, "held": held,
        "coordinator": {"session_id": coordinator,
                        "working": bool(running is not None and running.sessions.get(coordinator))} if coordinator else None,
    }


def _asks(asked_by: set[str], item: WorkItem) -> bool:
    """A later turn of the task's conversation waits for an answer."""
    from openprogram.runtime.execution import default_store

    if not asked_by:
        return False
    store = default_store()
    return any((execution := store.get_execution(execution_id)) is not None and execution.session_id == item.session_id
               for execution_id in asked_by)


def history(project_id: str, item_id: str) -> list[dict[str, Any]]:
    """What happened to a task, oldest first."""
    if not tasks.exists(project_id):
        raise BoardError("task_missing", "This project has no board.", "这个项目还没有看板。")
    board = tasks.board_of(project_id)
    return [{"kind": event.kind.removeprefix("status:"), "note": event.note, "at": event.created_at}
            for event in board.events_for(tasks.item_of(board, item_id).item_id) if event.kind != "dependency_added"][-100:]


def agents() -> list[dict[str, str]]:
    """Whom a task can be given to: the Agents here, then the outside agents that are installed."""
    from openprogram.programs.tools.agents.agent.agent.agent import OUTSIDE_LABELS, outside_roster
    from openprogram.runtime.agent_registry import delegation

    rows = [{"id": agent_id, "name": name, "kind": "agent"} for agent_id, name, _about in delegation.roster()]
    return rows + [{"id": agent_id, "name": OUTSIDE_LABELS.get(agent_id, agent_id), "kind": "outside"}
                   for agent_id, _name, _about in outside_roster()]


# ── the changes ──────────────────────────────────────────────────────


def _on_tasks(change: Callable[[ProjectWorkBoard, dict[str, Any]], WorkItem]) -> Callable[[str, dict[str, Any]], WorkItem]:
    def run(project_id: str, args: dict[str, Any]) -> WorkItem:
        tasks.require_project(project_id)
        try:
            return change(tasks.board_of(project_id), args)
        finally:
            tasks.changed(project_id)
    return run


def _reopen(board: ProjectWorkBoard, args: dict[str, Any]) -> WorkItem:
    item = tasks.item_of(board, args.get("item_id"))
    if item.status != "done":
        raise BoardError("not_done", "Only a finished task can be reopened.", "只有已完成的任务可以重新打开。")
    if item.metadata.get("split"):
        raise BoardError("split", "Reopen the part that is to be done again.", "请重新打开需要重做的那个部分。")
    # With its output: the report of the run before stays, and the next run is told of it.
    board.transition(item.item_id, "open", output=item.output, note="reopened")
    # It does not start by itself: the person reopened it to change something first.
    board.edit_item(item.item_id, metadata={"hold": True})
    tasks.roll_up(board, item.parent_id)
    return tasks.item_of(board, item.item_id)


def _settings(project_id: str, args: dict[str, Any]) -> None:
    from openprogram.programs.tools.planning.work_board import runs

    tasks.require_project(project_id)
    values = tasks.checked_settings(args)
    tasks.board_of(project_id).save_settings(values)
    if "budget_usd" in values:
        runs.apply_budget(project_id, values["budget_usd"])
    tasks.changed(project_id)


def _start_ready(project_id: str, args: dict[str, Any]) -> None:
    from openprogram.programs.tools.planning.work_board import runs

    board = tasks.board_of(project_id)
    for item in runs.ready_items(board.list_items()):
        if not item.metadata.get("queued"):
            runs.start(project_id, item.item_id)


def _stop_all(project_id: str, args: dict[str, Any]) -> None:
    from openprogram.programs.tools.planning.work_board import runs
    from openprogram.runtime.execution.run_control.cancellation import cancel_session_executions

    board = tasks.board_of(project_id)
    board.save_settings({"auto_start": None})
    coordinator = board.settings().get("coordinator")
    runs.unfollow(project_id)
    items = board.list_items()
    for item in items:
        if item.metadata.get("queued"):
            board.edit_item(item.item_id, metadata={"queued": None, "hold": True})
    refused = None
    if coordinator and runs.Running().sessions.get(str(coordinator)):
        cancel_session_executions(str(coordinator))
    for item in items:
        if item.status == "in_progress" and runs.run_is_ours(item):
            try:
                runs.stop(project_id, item.item_id)
            except BoardError as exc:
                refused = exc
    if refused is not None:
        raise refused


def _start(project_id: str, args: dict[str, Any]) -> WorkItem:
    from openprogram.programs.tools.planning.work_board import runs
    return runs.start(project_id, str(args.get("item_id") or ""))


def _stop(project_id: str, args: dict[str, Any]) -> WorkItem:
    from openprogram.programs.tools.planning.work_board import runs
    return runs.stop(project_id, str(args.get("item_id") or ""))


def _accept(project_id: str, args: dict[str, Any]) -> WorkItem:
    from openprogram.programs.tools.planning.work_board import runs
    return runs.accept(project_id, str(args.get("item_id") or ""), merge=args.get("merge") is not False)


def _send_back(project_id: str, args: dict[str, Any]) -> WorkItem:
    from openprogram.programs.tools.planning.work_board import runs

    note = str(args.get("note") or "").strip()[:tasks.DESCRIPTION_MAX]
    if not note:
        raise BoardError("note_missing", "Say what is missing.", "请说明还缺什么。")
    return runs.again(project_id, str(args.get("item_id") or ""), note)


def _continue(project_id: str, args: dict[str, Any]) -> WorkItem:
    from openprogram.programs.tools.planning.work_board import runs

    item = tasks.item_of(tasks.board_of(project_id), args.get("item_id"))
    # A note whose run never began (a restart in between) goes along.
    kept = str(item.metadata.get("feedback") or "").removesuffix(CONTINUE_TEXT).strip()
    return runs.again(project_id, item.item_id, f"{kept}\n\n{CONTINUE_TEXT}" if kept else CONTINUE_TEXT)


def _plan(project_id: str, args: dict[str, Any]) -> str:
    from openprogram.programs.tools.planning.work_board import runs
    return runs.plan(project_id, str(args.get("goal") or "")[:tasks.DESCRIPTION_MAX], str(args.get("agent") or "").strip())


def _unfollow(project_id: str, args: dict[str, Any]) -> None:
    from openprogram.programs.tools.planning.work_board import runs
    runs.unfollow(project_id)


#: What needs no Worker: it changes the board's own records only.
OFFLINE: dict[str, Callable[[str, dict[str, Any]], Any]] = {
    "add": _on_tasks(tasks.add), "edit": _on_tasks(tasks.edit), "move": _on_tasks(tasks.move),
    "split": _on_tasks(tasks.split), "complete": _on_tasks(tasks.complete), "remove": _on_tasks(tasks.remove),
    "restore": _on_tasks(tasks.restore), "delete": _on_tasks(tasks.delete), "reopen": _on_tasks(_reopen),
    "settings": _settings,
}
#: What starts, stops or takes work.
WORK: dict[str, Callable[[str, dict[str, Any]], Any]] = {
    "start": _start, "start_ready": _start_ready, "stop": _stop, "stop_all": _stop_all, "accept": _accept,
    "send_back": _send_back, "continue": _continue, "plan": _plan, "unfollow": _unfollow,
}
ACTIONS = (*OFFLINE, *WORK)
#: After these the board may have something to start.
_MAKES_ROOM = frozenset({"add", "edit", "split", "complete", "remove", "restore", "delete", "settings", "stop"})


def act(project_id: str, action: str, args: dict[str, Any], *, worker: bool = True) -> dict[str, Any]:
    """Carry out one change; ``{"item_id", "session_id"}`` of what it made or changed.

    Raises :class:`BoardError` with a code and a sentence for the person."""
    handler = OFFLINE.get(action) or (WORK.get(action) if worker else None)
    if handler is None:
        if action in WORK:
            raise BoardError("unknown_action", "OpenProgram has to be running for this.", "这项操作需要 OpenProgram 正在运行。")
        raise BoardError("unknown_action", f"The board has no action {action!r}.", f"看板没有“{action}”这项操作。")
    done = handler(project_id, args)
    if worker and action in _MAKES_ROOM:
        from openprogram.programs.tools.planning.work_board import runs
        runs.pump_soon(project_id)
    if isinstance(done, WorkItem):
        return {"item_id": done.item_id, "session_id": done.session_id}
    return {"item_id": None, "session_id": done if isinstance(done, str) else None}
