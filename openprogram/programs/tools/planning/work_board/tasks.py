"""The tasks of a project's board: what a task says, its order, its parts and its settings.

Nothing here starts work (``runs``); it works without a running Worker, so the
command line can use it directly. A task is a :class:`WorkItem` of the
project's work board. What the board knows beyond the item's own columns is in
its metadata:

``agent``      the Agent or outside agent chosen for it ("" the default Agent)
``worktree``   ``False`` when its conversation works in the project folder itself
``queued``     it was started while no place was free: ``{"at"}``
``split``      it is done when its parts (``parent_id``) are
``run``        the last run: ``where`` (``conversation``, ``sub_agent`` or
               ``here``), ``agent``, ``agent_name``, ``worktree_id``,
               ``started_at``, ``ended_at``, ``cost_usd``, ``changes``,
               ``problem``, ``problem_text`` and ``problem_text_zh``
``made_by``    the conversation whose agent added it
``hold``       the board does not start it by itself; a start clears it
``feedback``   the note of a task that was sent back, until a run has begun with it
``removed``    how ``restore`` brings it back: ``{"from", "with"}``
``earlier_cost_usd``  what the runs before the last one cost
"""
from __future__ import annotations

from typing import Any

from openprogram.state.store.project import project_store
from openprogram.state.store.project.work_board import (
    ProjectWorkBoard,
    WorkItem,
    work_board_file,
    work_board_for_project,
)

#: ``host/_platform/changes.py``: a board changed; keyed by its project.
TOPIC = "project_board"
#: The owner recorded on an item the board itself runs.
RUN_OWNER = "board"
TITLE_MAX = 300
DESCRIPTION_MAX = 20_000
RESULT_MAX = 8_000
PARALLEL_DEFAULT = 3
PARALLEL_MAX = 20
#: How many unfinished tasks a board may have when an agent adds one.
AGENT_TASKS_MAX = 100
#: Into how many parts one change may split a task.
PARTS_MAX = 100
#: Metadata only the board writes: what a task runs in, and whether it may start.
OWN_FIELDS = frozenset({"queued", "split", "run", "made_by", "hold", "feedback", "removed", "earlier_cost_usd"})
_FINISHED = ("done", "cancelled")


class BoardError(ValueError):
    """A refused change; ``code`` names the reason for the interfaces, ``zh`` is the sentence in Chinese."""

    def __init__(self, code: str, message: str, zh: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.zh = zh


def project_of(session_id: str | None) -> str:
    """The project whose board a conversation uses."""
    project = project_store.project_for_session(session_id) if session_id else None
    return project.id if project is not None else project_store.DEFAULT_PROJECT_ID


def require_project(project_id: str) -> Any:
    project = project_store.get_project(project_id)
    if project is None and project_id == project_store.DEFAULT_PROJECT_ID:
        project = project_store.get_default_project()
    if project is None:
        raise BoardError("project_missing", "This project is not registered here.", "这里没有登记这个项目。")
    return project


def exists(project_id: str) -> bool:
    """Whether the project has a board; asking makes none."""
    try:
        return work_board_file(project_id).exists()
    except ValueError:
        return False


def board_of(project_id: str) -> ProjectWorkBoard:
    return work_board_for_project(project_id)


def changed(project_id: str) -> None:
    """Tell the windows that show this board."""
    from openprogram.host._platform import changes

    changes.signal(TOPIC, project_id)


def item_of(board: ProjectWorkBoard, item_id: Any) -> WorkItem:
    """The task with this id, or with this beginning of an id."""
    wanted = str(item_id or "").strip()
    if not wanted:
        raise BoardError("task_missing", "Name a task.", "请指明一个任务。")
    found = board.get_item(wanted)
    if found is None:
        alike = [item for item in board.list_items() if item.item_id.startswith(wanted)
                 or item.item_id.removeprefix("wi_").startswith(wanted)]
        if len(alike) != 1:
            if alike:
                raise BoardError("task_missing", f"{wanted!r} names more than one task; give more of its id.",
                                 f"“{wanted}”对应多个任务，请输入更长的编号。")
            raise BoardError("task_missing", f"There is no task {wanted!r} on this board.", f"看板上没有任务“{wanted}”。")
        found = alike[0]
    return found


def run_of(item: WorkItem) -> dict[str, Any]:
    run = item.metadata.get("run")
    return dict(run) if isinstance(run, dict) else {}


def lease_refusal(board: ProjectWorkBoard, item_id: str) -> str | None:
    """Why a worker with a lease may not change this task: the board runs it,
    or its result waits to be accepted."""
    item = board.get_item(item_id)
    if item is None or item.lease_expires_at is not None or not (
            (item.status == "in_progress" and (run_of(item) or item.owner_id == RUN_OWNER))
            or (item.status == "review" and run_of(item))):
        return None
    return "this task was started from the board; its result is accepted or sent back there (accept, send_back)"


def result_text(item: WorkItem) -> str:
    """What the task's last run reported."""
    if isinstance(item.output, dict):
        return str(item.output.get("text") or "")
    return "" if item.output is None else str(item.output)


def _title(value: Any) -> str:
    title = " ".join(str(value or "").split())
    if not title:
        raise BoardError("title_missing", "A task needs a title.", "任务需要标题。")
    return title[:TITLE_MAX]


def _ids(board: ProjectWorkBoard, value: Any) -> list[str]:
    if isinstance(value, str):
        value = [part for part in value.split(",")]
    if not isinstance(value, (list, tuple)):
        raise BoardError("invalid", "depends_on is a list of task ids.", "depends_on 应为任务编号的列表。")
    return [item_of(board, entry).item_id for entry in value if str(entry or "").strip()]


def _choices(args: dict[str, Any]) -> dict[str, Any]:
    """The metadata a person or an agent sets on a task."""
    found: dict[str, Any] = {}
    if args.get("agent") is not None:
        found["agent"] = str(args["agent"]).strip()[:200] or None
    if args.get("worktree") is not None:
        found["worktree"] = None if args["worktree"] else False
    return found


def children(items: list[WorkItem], item_id: str) -> list[WorkItem]:
    return [item for item in items if item.parent_id == item_id]


def _require_room(items: list[WorkItem], more: int) -> None:
    """Agents do not fill a board without end."""
    if sum(item.status not in _FINISHED for item in items) + more > AGENT_TASKS_MAX:
        raise BoardError("too_many_tasks", f"A board has at most {AGENT_TASKS_MAX} unfinished tasks; finish or remove some first.",
                         f"看板最多有 {AGENT_TASKS_MAX} 个未完成的任务，请先完成或移除一些。")


def _require_no_circle(items: list[WorkItem], item_id: str, depends_on: list[str], parent_id: str | None) -> None:
    """Refuse dependencies under which a task would wait for itself. A split
    task waits for its parts, so a part cannot wait for what waits for the whole."""
    waits: dict[str, set[str]] = {item.item_id: set(item.depends_on) for item in items}
    waits[item_id] = set(depends_on)
    for item in items:
        if item.parent_id in waits and item.item_id != item_id:
            waits[item.parent_id].add(item.item_id)
    if parent_id in waits:
        waits[parent_id].add(item_id)
    seen: set[str] = set()
    ahead = [*waits[item_id]]
    while ahead:
        found = ahead.pop()
        if found == item_id:
            raise BoardError("cycle", "These tasks would wait for each other.", "这些任务会互相等待。")
        if found not in seen:
            seen.add(found)
            ahead.extend(waits.get(found, ()))


def add(board: ProjectWorkBoard, args: dict[str, Any], *, made_by: str | None = None) -> WorkItem:
    title = _title(args.get("title"))
    items = board.list_items()
    if made_by:
        _require_room(items, 1)
    parent = item_of(board, args["parent_id"]) if args.get("parent_id") else None
    depends_on = _ids(board, args.get("depends_on") or [])
    if parent is not None:
        _require_splittable(parent)
        # Like the parts of ``split``, it waits for what the whole waits for.
        depends_on = list(dict.fromkeys([*depends_on, *parent.depends_on]))
        _require_no_circle(items, "", depends_on, parent.item_id)
    item = _guarded(lambda: board.create_item(
        title, description=str(args.get("description") or "").strip()[:DESCRIPTION_MAX],
        depends_on=depends_on, parent_id=parent.item_id if parent else None,
        metadata={**{k: v for k, v in _choices(args).items() if v is not None},
                  **({"hold": True} if args.get("hold") is True else {}),
                  **({"made_by": made_by} if made_by else {})}))
    if parent is not None:
        board.edit_item(parent.item_id, metadata={"split": True, "queued": None})
    return item


def _guarded(change: Any) -> Any:
    """Store errors as refusals the interfaces can show."""
    try:
        return change()
    except BoardError:
        raise
    except KeyError as exc:
        raise BoardError("task_missing", "The task is not on this board any more.", "这个任务已不在看板上。") from exc
    except ValueError as exc:
        if "cycle" in str(exc):
            raise BoardError("cycle", "These tasks would wait for each other.", "这些任务会互相等待。") from exc
        raise BoardError("invalid", str(exc)) from exc


def edit(board: ProjectWorkBoard, args: dict[str, Any]) -> WorkItem:
    item = item_of(board, args.get("item_id"))
    if item.status == "in_progress" and any(args.get(name) is not None for name in ("title", "description", "depends_on", "agent", "worktree")):
        raise BoardError("running", "The task is being worked on; stop it before changing it, or write in its conversation.",
                         "任务正在进行。请先停止再修改，或在它的会话中写消息。")
    title = None if args.get("title") is None else _title(args["title"])
    depends_on = None if args.get("depends_on") is None else _ids(board, args["depends_on"])
    parts: list[tuple[str, list[str]]] = []
    if depends_on is not None:
        items = board.list_items()
        _require_no_circle(items, item.item_id, depends_on, item.parent_id)
        if item.metadata.get("split"):
            # The parts wait for what the whole waits for, as when it was split.
            for part in children(items, item.item_id):
                if part.status in ("open", "blocked"):
                    own = [dep for dep in part.depends_on if dep not in item.depends_on]
                    parts.append((part.item_id, list(dict.fromkeys([*own, *depends_on]))))
                    _require_no_circle(items, part.item_id, parts[-1][1], item.item_id)
    changed_item = _guarded(lambda: board.edit_item(
        item.item_id, title=title,
        description=None if args.get("description") is None else str(args["description"]).strip()[:DESCRIPTION_MAX],
        depends_on=depends_on, metadata={**_choices(args), **_held(args)}))
    for part_id, waits in parts:
        _guarded(lambda part_id=part_id, waits=waits: board.edit_item(part_id, depends_on=waits))
    return changed_item


def _held(args: dict[str, Any]) -> dict[str, Any]:
    """``hold``: the task waits until a person starts it, whatever the board starts by itself."""
    return {"hold": True, "queued": None} if args.get("hold") is True else {}


def move(board: ProjectWorkBoard, args: dict[str, Any]) -> WorkItem:
    """``before_id``: the task it goes directly before; without one it goes last."""
    item = item_of(board, args.get("item_id"))
    before = item_of(board, args["before_id"]).item_id if args.get("before_id") else None
    _guarded(lambda: board.place_item(item.item_id, before))
    return item_of(board, item.item_id)


def _require_splittable(item: WorkItem) -> None:
    if item.status not in ("open", "blocked"):
        raise BoardError("not_open", "Only a task that is not being worked on and has no result yet can be split.",
                         "只有未在进行且还没有结果的任务可以拆分。")


def split(board: ProjectWorkBoard, args: dict[str, Any]) -> WorkItem:
    """Divide a task into parts. The parts wait for what it waited for, and
    what waits for it goes on once every part is done."""
    item = item_of(board, args.get("item_id"))
    _require_splittable(item)
    parts = args.get("parts")
    if isinstance(parts, str):
        parts = parts.splitlines()
    titles = [_title(part) for part in parts or [] if str(part or "").strip()]
    if not titles:
        raise BoardError("parts_missing", "Name the parts, one per line.", "请写出各个部分，每行一个。")
    if len(titles) > PARTS_MAX:
        raise BoardError("invalid", f"A task is split into at most {PARTS_MAX} parts at a time.", f"一次最多拆分为 {PARTS_MAX} 个部分。")
    if args.get("made_by"):
        _require_room(board.list_items(), len(titles))
    keep = {name: item.metadata[name] for name in ("agent", "worktree", "made_by", "hold") if name in item.metadata}
    keep.update({"hold": True} if args.get("hold") is True else {})
    keep.update({"made_by": str(args["made_by"])} if args.get("made_by") else {})
    for title in titles:
        part = _guarded(lambda title=title: board.create_item(
            title, parent_id=item.item_id, depends_on=item.depends_on, metadata=keep))
        board.place_item(part.item_id, item.item_id)
    return board.edit_item(item.item_id, metadata={"split": True, "queued": None}, note="split")


def roll_up(board: ProjectWorkBoard, parent_id: str | None) -> None:
    """A split task is done once its parts are, and open again when one is not."""
    seen: set[str] = set()
    while parent_id and parent_id not in seen:
        seen.add(parent_id)
        items = board.list_items()
        parent = next((item for item in items if item.item_id == parent_id), None)
        if parent is None or parent.status == "cancelled" or not parent.metadata.get("split"):
            return
        parts = children(items, parent_id)
        kept = [part for part in parts if part.status != "cancelled"]
        if not kept:
            # Every part was removed: it is an ordinary task again.
            board.edit_item(parent_id, metadata={"split": None})
        elif all(part.status == "done" for part in kept):
            if parent.status != "done":
                text = "\n\n".join(f"{part.title}\n{result_text(part)[:1500]}".strip() for part in kept)
                if parent.status == "blocked":
                    board.transition(parent_id, "open")
                # Its own dependencies are those of its parts, so they are met.
                board.transition(parent_id, "done", output={"text": text[:RESULT_MAX]}, note="its parts are done")
        elif parent.status == "done":
            board.transition(parent_id, "open", note="a part is open again")
        else:
            return
        parent_id = parent.parent_id


def complete(board: ProjectWorkBoard, args: dict[str, Any]) -> WorkItem:
    """Somebody did it without a run: a task that waits, or whose run failed, is marked done."""
    item = item_of(board, args.get("item_id"))
    if item.status not in ("open", "blocked"):
        raise BoardError("not_open", "Only a task that is not being worked on can be marked as done.",
                         "只有未在进行的任务可以标记为已完成。")
    if item.metadata.get("split"):
        raise BoardError("split", "This task is done when its parts are done.", "它的各个部分完成后，这个任务才算完成。")
    if waiting_for(item, {known.item_id: known for known in board.list_items()}):
        raise BoardError("waits", "It waits for other tasks; finish or remove them, or take them off its list first.",
                         "它在等待其他任务。请先完成或移除那些任务，或取消对它们的等待。")
    note = str(args.get("note") or "").strip()[:RESULT_MAX]
    board.edit_item(item.item_id, metadata={"queued": None})
    done = _guarded(lambda: board.transition(item.item_id, "done", output={"text": note} if note else None, note="marked as done"))
    roll_up(board, item.parent_id)
    return done


def remove(board: ProjectWorkBoard, args: dict[str, Any]) -> WorkItem:
    """Take a task off the board, with its unfinished parts. ``restore`` brings it back;
    its conversation and its worktree stay as they are."""
    item = item_of(board, args.get("item_id"))
    if item.status == "cancelled":
        return item
    items = board.list_items()
    group = [item]
    for member in group:
        group += [part for part in children(items, member.item_id) if part.status not in _FINISHED]
    if any(member.status in ("in_progress", "claimed") for member in group):
        raise BoardError("running", "It is being worked on; stop it first.", "任务正在进行，请先停止。")
    for member in group:
        board.edit_item(member.item_id, metadata={
            "removed": {"from": member.status, "with": item.item_id}, "queued": None})
        _guarded(lambda member=member: board.transition(member.item_id, "cancelled", note="removed"))
    roll_up(board, item.parent_id)
    return item_of(board, item.item_id)


def restore(board: ProjectWorkBoard, args: dict[str, Any]) -> WorkItem:
    item = item_of(board, args.get("item_id"))
    if item.status != "cancelled":
        raise BoardError("not_removed", "This task was not removed.", "这个任务没有被移除。")
    for member in [item, *(other for other in board.list_items(status="cancelled")
                           if other.item_id != item.item_id
                           and (other.metadata.get("removed") or {}).get("with") == item.item_id)]:
        before = (member.metadata.get("removed") or {}).get("from")
        # ``transition`` to open forgets the result, so a finished one goes through review.
        if before in ("review", "done"):
            board.transition(member.item_id, "review", note="restored")
            if before == "done":
                board.transition(member.item_id, "done", note="restored")
        else:
            board.transition(member.item_id, "blocked" if before == "blocked" else "open", note="restored")
        board.edit_item(member.item_id, metadata={"removed": None, **_held(args)})
    roll_up(board, item.parent_id)
    return item_of(board, item.item_id)


def delete(board: ProjectWorkBoard, args: dict[str, Any]) -> WorkItem:
    """Delete a removed task for good. What it cost still counts against the limit."""
    item = item_of(board, args.get("item_id"))
    if item.status != "cancelled":
        raise BoardError("not_removed", "Remove the task first; a removed task can be deleted for good.",
                         "请先移除任务，移除后才能永久删除。")
    cost = float(run_of(item).get("cost_usd") or 0.0) + float(item.metadata.get("earlier_cost_usd") or 0.0)
    if cost:
        board.save_settings({"other_cost_usd": float(board.settings().get("other_cost_usd") or 0.0) + cost})
    board.delete_item(item.item_id)
    roll_up(board, item.parent_id)
    return item


def limits(settings: dict[str, Any]) -> dict[str, Any]:
    """The settings a person sees, with the values used when nothing is set."""
    return {"max_parallel": int(settings.get("max_parallel") or PARALLEL_DEFAULT),
            "budget_usd": settings.get("budget_usd"),
            "auto_start": bool(settings.get("auto_start")),
            "agent_accepts": bool(settings.get("agent_accepts"))}


def checked_settings(args: dict[str, Any]) -> dict[str, Any]:
    """The given settings, validated; ``None`` for a limit takes it away."""
    values: dict[str, Any] = {}
    if args.get("max_parallel") is not None:
        number = args["max_parallel"]
        if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= PARALLEL_MAX:
            raise BoardError("invalid", f"max_parallel is a whole number from 1 to {PARALLEL_MAX}.",
                             f"同时运行的任务数应为 1 到 {PARALLEL_MAX} 的整数。")
        values["max_parallel"] = number
    if "budget_usd" in args:
        budget = args["budget_usd"]
        if budget in (None, "", 0):
            values["budget_usd"] = None
        elif isinstance(budget, bool) or not isinstance(budget, (int, float)) or not 0.01 <= float(budget) < 1_000_000:
            raise BoardError("invalid", "budget_usd is an amount in US dollars of at least 0.01, or empty for no limit.",
                             "费用上限应为至少 0.01 的美元金额，留空表示不限。")
        else:
            values["budget_usd"] = round(float(budget), 2)
    for name in ("auto_start", "agent_accepts"):
        if args.get(name) is not None:
            if not isinstance(args[name], bool):
                raise BoardError("invalid", f"{name} is true or false.", f"{name} 应为 true 或 false。")
            values[name] = args[name] or None
    return values


def waiting_for(item: WorkItem, by_id: dict[str, WorkItem]) -> list[str]:
    """The tasks it still waits for."""
    return [dep for dep in item.depends_on if dep in by_id and by_id[dep].status not in _FINISHED]
