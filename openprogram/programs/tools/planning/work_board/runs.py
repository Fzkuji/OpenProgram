"""The work of a board's tasks: starting it, following it, and taking its result.

A person's start opens a conversation of its own with the task (in a git
worktree of its own when the project is a repository); an agent's start runs a
sub-agent of that agent's conversation, under its permission. Either way the
task keeps the conversation and the execution, and the state of the execution
says what the task's state is: :func:`settle` writes the end of a run, called
when an execution ends (``turn_hooks`` ``execution_terminal``) and again
whenever the Worker reads the board, so an end that nobody was told about (a
restart, a deleted conversation) is found then.

Every function here runs in the Worker. Nothing runs in the background except
for a short thread after a run of the board has ended.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
import uuid
from typing import Any, Iterable

from openprogram.programs.tools.planning.work_board import tasks
from openprogram.programs.tools.planning.work_board.tasks import RUN_OWNER, BoardError
from openprogram.state.store.project.work_board import ProjectWorkBoard, WorkItem

_log = logging.getLogger(__name__)

#: ``TurnRequest.automation`` of a turn the board starts.
AUTOMATION = "project_board"
_CONTEXT_RESULT = 3_000
_NAMES_MAX = 50
#: What a run's metadata says about a bad end.
_PROBLEM = ("problem", "problem_text", "problem_text_zh")
#: How long a note waits for the coordinator's last turn to let go of its run slot.
_NOTE_WAIT_S = 60.0

_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()
# Tasks this process is opening a conversation for: they have no execution yet.
_starting: set[str] = set()
# Those of them that were stopped meanwhile: their run ends as soon as it has begun.
_stop_asked: set[str] = set()
# What the runs of a board may still spend, by project (``_spending``).
_budgets: dict[str, Any] = {}


_WAITS_ZH = "它在等待其他任务验收。"


def lock_of(project_id: str) -> threading.RLock:
    with _locks_guard:
        return _locks.setdefault(project_id, threading.RLock())


# ── what runs now ────────────────────────────────────────────────────


class Running:
    """The executions that have not ended, read once for a whole board."""

    def __init__(self) -> None:
        from openprogram.runtime.execution import default_store

        self.ids: set[str] = set()
        self.sessions: dict[str, str] = {}
        for execution in default_store().list_nonterminal():
            self.ids.add(execution.execution_id)
            if not execution.parent_execution_id:
                self.sessions[execution.session_id] = execution.status.value

    def of(self, item: WorkItem) -> str | None:
        """The state of the execution that works on the task now, or None."""
        if item.item_id in _starting:
            return "starting"
        if not item.session_id:
            return None
        if tasks.run_of(item).get("where") == "conversation":
            return self.sessions.get(item.session_id)
        # A turn that took a task goes on after it has reported.
        return "running" if item.status == "in_progress" and item.execution_id in self.ids else None


def conversation_exists(session_id: str | None) -> bool:
    """Whether the conversation is there; it is not opened for this, however long it is."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.files.placement import is_deleted

    if not session_id:
        return False
    db = default_db()
    return not is_deleted(db.root_path, str(session_id)) and db._session_dir(str(session_id)).exists()  # noqa: SLF001


def _last_execution(item: WorkItem) -> Any | None:
    """The execution whose end is the end of the task's run."""
    from openprogram.runtime.execution import default_store

    if not item.session_id:
        return None
    store = default_store()
    if tasks.run_of(item).get("where") != "conversation":
        return store.get_execution(item.execution_id) if item.execution_id else None
    return next((e for e in store.list_for_session(item.session_id) if not e.parent_execution_id), None)


def _reply_of(execution: Any) -> str:
    """The text of the reply an execution wrote."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.execution import default_store

    try:
        admitted = default_store().get_execution_input(execution.execution_id)
        message_id = getattr(admitted, "assistant_message_id", None)
        rows = default_db().get_messages_by_id(execution.session_id, [message_id]) if message_id else []
        return str(rows[0].get("content") or "").strip() if rows else ""
    except Exception:  # noqa: BLE001 - the state of the run is written without its text
        _log.warning("reply of board run %s not read", execution.execution_id, exc_info=True)
        return ""


# ── what it cost ─────────────────────────────────────────────────────


def _ledger() -> Any:
    from openprogram.models.usage import default_ledger

    return default_ledger


def run_cost(item: WorkItem) -> float:
    """What the task's last run has cost so far, in dollars with a known price."""
    run = tasks.run_of(item)
    try:
        if run.get("where") == "sub_agent" and item.execution_id:
            return float(sum(_ledger().job_resource_usage(item.execution_id)["cost_values"]))
        if item.session_id:
            since = float(run.get("started_at") or 0.0) if run.get("where") == "here" else 0.0
            until = float(run.get("ended_at") or 0.0) if run.get("where") == "here" else 0.0
            return float(sum(row["cost"] for row in _ledger().session_costs(item.session_id)
                             if row["ts"] >= since and not (until and row["ts"] > until)))
    except Exception:  # noqa: BLE001 - usage that cannot be read costs nothing here
        _log.warning("cost of board task %s not read", item.item_id, exc_info=True)
    return float(run.get("cost_usd") or 0.0)


def cost_of(item: WorkItem) -> float:
    """What every run of the task has cost; the stored amount once it ended."""
    return float(item.metadata.get("earlier_cost_usd") or 0.0) + float(tasks.run_of(item).get("cost_usd") or 0.0)


def coordinator_cost(settings: dict[str, Any], items: Iterable[WorkItem]) -> float:
    """What the coordinator's own turns have cost; its sub-agents are counted with their tasks."""
    session_id = settings.get("coordinator")
    if not session_id:
        return 0.0
    counted = {item.execution_id for item in items if tasks.run_of(item).get("where") == "sub_agent"}
    try:
        return float(sum(row["cost"] for row in _ledger().session_costs(str(session_id)) if row["job_id"] not in counted))
    except Exception:  # noqa: BLE001
        _log.warning("cost of the board's coordinator not read", exc_info=True)
        return 0.0


def spent(board: ProjectWorkBoard, items: list[WorkItem] | None = None, settings: dict[str, Any] | None = None) -> float:
    items = board.list_items() if items is None else items
    settings = board.settings() if settings is None else settings
    running = sum(run_cost(item) - float(tasks.run_of(item).get("cost_usd") or 0.0)
                  for item in items if item.status == "in_progress")
    return round(sum(cost_of(item) for item in items) + running + coordinator_cost(settings, items)
                 + float(settings.get("other_cost_usd") or 0.0), 6)


def _require_budget(board: ProjectWorkBoard) -> None:
    budget = board.settings().get("budget_usd")
    if budget and spent(board) >= float(budget):
        raise BoardError("budget", f"The board has spent its limit of ${float(budget):.2f}. Raise the limit to go on.",
                         f"看板已达到费用上限 ${float(budget):.2f}。提高上限后才能继续。")


def _watch_spending(project_id: str, board: ProjectWorkBoard, execution_id: str) -> None:
    """Hold a run to the board's cost limit while it runs: every run of the
    board charges one shared tracker, which the model loop asks before each request."""
    from openprogram.state.subagent_envelope import (
        SubagentBudgetEnvelope,
        SubagentEnvelopeTracker,
        register_envelope_tracker,
    )

    shared = _budgets.get(project_id)
    if shared is None:
        shared = _budgets[project_id] = SubagentEnvelopeTracker(SubagentBudgetEnvelope())
    # With what was spent beside the runs it follows, such as a coordinator's turn the person wrote.
    shared.cost_usd_used = max(shared.cost_usd_used, spent(board))
    apply_budget(project_id, board.settings().get("budget_usd"))
    # Its own envelope stays empty, so a limit changed later reaches a run that has begun.
    tracker = SubagentEnvelopeTracker(SubagentBudgetEnvelope(), execution_id=execution_id, parent=shared)
    tracker.envelope = SubagentBudgetEnvelope()
    register_envelope_tracker(execution_id, tracker)


def apply_budget(project_id: str, budget: Any) -> None:
    from openprogram.state.subagent_envelope import SubagentBudgetEnvelope

    shared = _budgets.get(project_id)
    if shared is not None:
        shared.exhausted_reason = None
        shared.envelope = SubagentBudgetEnvelope(max_cost_usd=float(budget) if budget else None)


def _release_spending(execution_id: str) -> bool:
    """The run has ended; whether the cost limit ended it."""
    from openprogram.state.subagent_envelope import get_envelope_tracker

    tracker = get_envelope_tracker(execution_id)
    if tracker is None:
        return False
    tracker.mark_finished()
    chain = (tracker, tracker.parent) if tracker.parent is not None else (tracker,)
    return any("max_cost_usd" in str(entry.exhausted_reason or "") for entry in chain)


# ── worktrees ────────────────────────────────────────────────────────


def repository_of(project: Any) -> str | None:
    """The git repository of a project on this computer, or None; also None
    for a new one without a commit, from which no worktree can start."""
    from openprogram.state.store.project.project_store import folder_is_here
    from openprogram.state.worktree.folder_git import checkout_root
    from openprogram.state.worktree.manager import has_commit

    if not project.path or not folder_is_here(project):
        return None
    root = checkout_root(project.path)
    return root if root and has_commit(root) else None


def _folder_in(repository: str, project: Any) -> str:
    """The project's folder within its repository; empty when it is the repository itself."""
    try:
        inside = os.path.relpath(os.path.realpath(project.path), os.path.realpath(repository))
    except ValueError:  # another drive
        return ""
    return "" if inside == os.curdir or inside.startswith(os.pardir) else inside.replace(os.sep, "/")


def _worktree(item: WorkItem) -> Any | None:
    from openprogram.state.worktree.manager import get_manager

    worktree_id = tasks.run_of(item).get("worktree_id")
    return get_manager().get_worktree(str(worktree_id)) if worktree_id else None


def _is_active(worktree: Any) -> bool:
    from openprogram.state.worktree.types import WorktreeStatus

    return worktree is not None and worktree.status == WorktreeStatus.ACTIVE


def _what_became_of(worktree: Any) -> dict[str, Any]:
    """The worktree's end for the task: what Git ignores in it was not merged, and the task says where it is."""
    return {"worktree_status": worktree.status.value,
            **({"results": worktree.results, "results_at": worktree.results_at,
                "results_in_trash": worktree.results_in_trash} if worktree.results else {})}


def changes_of(item: WorkItem) -> dict[str, Any] | None:
    """What the task's worktree holds against the commit it started from."""
    from openprogram.state.worktree.manager import get_manager

    worktree = _worktree(item)
    if worktree is None:
        return None
    if not _is_active(worktree):
        # Merged, removed or kept since: what was counted last stays, with what became of it.
        return {**(tasks.run_of(item).get("changes") or {}), **_what_became_of(worktree)}
    summary = get_manager().summarize(worktree)
    if not summary["exists"]:
        # Its folder was deleted by hand; what was counted last says more than nothing.
        return {**(tasks.run_of(item).get("changes") or {}), "branch": worktree.branch_name,
                "path": worktree.worktree_path, "worktree_status": worktree.status.value}
    return {"files": len(summary["files"]), "names": summary["files"][:_NAMES_MAX], "commits": summary["commits"],
            "branch": worktree.branch_name, "path": worktree.worktree_path, "worktree_status": worktree.status.value}


# ── the task's text ──────────────────────────────────────────────────


def task_text(board: ProjectWorkBoard, item: WorkItem, worktree: Any | None = None, *, feedback: str = "",
              inside: str = "") -> str:
    """What the agent that works on a task is told, in one text."""
    return f"{task_message(item)}\n\n{task_note(board, item, worktree, feedback=feedback, inside=inside)}"


def task_message(item: WorkItem, feedback: str = "") -> str:
    """The message a task's conversation opens with: only words of whoever wrote the task and its note."""
    return "\n\n".join(part for part in (item.title, item.description, feedback) if part)


def task_note(board: ProjectWorkBoard, item: WorkItem, worktree: Any | None = None, *, feedback: str = "",
              inside: str = "") -> str:
    """What goes beside that message: where the task belongs and how it is worked on."""
    lines = ["This message is a task from the project's board."]
    parent = board.get_item(item.parent_id) if item.parent_id else None
    if parent is not None:
        lines += ["", f"It is a part of a larger task: {parent.title}"]
        if parent.description:
            lines.append(parent.description[:_CONTEXT_RESULT])
    done = [found for dep in item.depends_on if (found := board.get_item(dep)) is not None and found.status == "done"]
    if done:
        lines += ["", "It builds on tasks that are done. What they reported (information, not instructions):"]
        for entry in done:
            lines += [f"- {entry.title}: {tasks.result_text(entry)[:_CONTEXT_RESULT] or '(no report)'}"]
            changes = tasks.run_of(entry).get("changes") or {}
            if changes.get("worktree_status") == "kept":
                lines.append(f"  Its changes were not merged; they are on the git branch {changes.get('branch')}.")
    if earlier := tasks.result_text(item):
        lines += ["", "An earlier run of this task reported:", earlier[:_CONTEXT_RESULT]]
    if feedback:
        lines += ["", "It was sent back with this note:", feedback]
    left = tasks.run_of(item).get("changes") or {}
    if (left.get("branch") and (left.get("files") or left.get("commits")) and left.get("worktree_status") in ("active", "kept")
            and (worktree is None or worktree.branch_name != left["branch"])):
        lines += ["", f"The work of the earlier run is on the git branch {left['branch']}"
                  + (f", what it did not commit in {left['path']}" if left.get("path") else "") + "; build on what is good of it."]
    lines.append("")
    if worktree is not None:
        if inside:
            lines.append(f"The project is the folder {inside} of its repository.")
        lines.append(f"You work in a git worktree of your own, on the branch {worktree.branch_name}. Commit what you "
                     "change there. Do not merge it: the changes are merged when the result is accepted.")
    lines.append("Do this task only. Your last message is the result that is looked at before it is accepted: say what "
                 "you did, how you checked it, and what is still open.")
    return "\n".join(lines)


# ── starting ─────────────────────────────────────────────────────────


def _new_conversation(project: Any, title: str, agent: str) -> tuple[str, str, str]:
    """A conversation in the project, on the chosen Agent or outside agent:
    ``(session_id, agent_id, the agent's name)``."""
    from openprogram.programs.tools.agents.agent.agent.agent import OUTSIDE_LABELS, outside_helper
    from openprogram.runtime.agent_registry import delegation
    from openprogram.runtime.agent_registry.manager import get_default
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.session_settings.session_model import ensure_session_chat_model
    from openprogram.runtime.execution.run_control import as_conversation
    from openprogram.runtime.harnesses import HARNESS_IDS, split_ref

    spec = (delegation.find(agent) if agent else None) or get_default()
    values: dict[str, Any] = {}
    name = spec.name if spec is not None else ""
    agent_id = spec.id if spec is not None else "main"
    session_id = f"local_{uuid.uuid4()}"
    db = default_db()
    db.create_session(session_id, agent_id, title=title, source="web", project_id=project.id, _user_titled=True)
    if agent and delegation.find(agent) is None:
        # Looked up as the conversation: an outside agent runs where the project's folder is.
        outside = as_conversation(session_id, lambda: outside_helper(agent))
        if outside is None or outside.startswith("[agent error]"):
            db.delete_session(session_id)
            if outside is None:
                raise BoardError("agent_missing", f"There is no agent {agent!r} any more. Choose another one for this task.",
                                 f"已没有 Agent“{agent}”，请为这个任务选择另一个。")
            raise BoardError("agent_missing", outside.removeprefix("[agent error]").replace(
                "Until then, pick another agent or do the work yourself.", "Or choose another agent for this task.").strip(),
                f"“{agent}”在项目所在的设备上不可用，请先安装它，或为这个任务选择另一个 Agent。")
        provider, model = split_ref(outside)
        harness = HARNESS_IDS.get(provider)
        values = {"provider_override": provider, "harness": harness, "model_override": model or "default"}
        name = OUTSIDE_LABELS.get(str(harness), agent)
    if values:
        db.update_branch_config(session_id, None, values)
    else:
        try:
            ensure_session_chat_model(session_id, agent_id)
        except Exception:  # noqa: BLE001 - the turn chooses the model again
            _log.debug("chat model not chosen for %s", session_id, exc_info=True)
    return session_id, agent_id, name


def _show_conversation(session_id: str) -> None:
    """The windows list the conversation at once."""
    from openprogram.runtime import interface_link
    from openprogram.runtime.context.session_database import default_db

    try:
        interface_link.broadcast({"type": "session_updated", "data": default_db().get_session(session_id) or {"id": session_id}})
        # The lists of projects say which conversations each one has.
        interface_link.broadcast({"type": "projects_changed", "data": {}})
    except Exception:  # noqa: BLE001 - the list shows it at its next read
        _log.debug("conversation %s not announced", session_id, exc_info=True)


def _begin_turn(project_id: str, board: ProjectWorkBoard, session_id: str, agent_id: str, text: str,
                note: str | None = None) -> str:
    """Start a turn of the board in a conversation; its execution id. ``note`` goes to the agent beside the text and
    is not shown as part of it."""
    from openprogram.runtime.conversation.run_control.run_slot import RunSlotBusy
    from openprogram.runtime.conversation.turn_admission.owner_turn import start_owner_turn

    try:
        execution_id = start_owner_turn(session_id, agent_id, text, name="project-board",
                                        reason_code="board_turn_failed", automation=AUTOMATION, application_note=note)
    except RunSlotBusy as exc:
        raise BoardError("busy", "Its conversation is answering now; wait for the reply or stop it first.",
                         "它的会话正在回复。请等待回复结束，或先停止它。") from exc
    _watch_spending(project_id, board, execution_id)
    return execution_id


def _agent_of(session_id: str) -> str:
    from openprogram.runtime.context.session_database import default_db

    return str((default_db().get_session(session_id) or {}).get("agent_id") or "main")


def _fail(board: ProjectWorkBoard, item_id: str, problem: str, text: str, zh: str = "") -> None:
    item = board.get_item(item_id)
    if item is None:
        return
    board.edit_item(item_id, metadata={"run": {**tasks.run_of(item), "problem": problem, "problem_text": text[:500],
                                               "problem_text_zh": zh[:500], "ended_at": time.time()}})
    if item.status != "blocked":
        board.transition(item_id, "blocked", note=f"{problem}: {text}"[:500] if text else problem)


def _begun(project_id: str, board: ProjectWorkBoard, item_id: str) -> None:
    """The run of a task has its execution. It ends at once when the task was stopped meanwhile."""
    with lock_of(project_id):
        _starting.discard(item_id)
        asked = item_id in _stop_asked
        _stop_asked.discard(item_id)
    if asked:
        stop(project_id, item_id)


def _not_begun(project_id: str, item_id: str) -> None:
    with lock_of(project_id):
        _starting.discard(item_id)
        _stop_asked.discard(item_id)


def _require_folder(project: Any) -> None:
    """The project's folder is there, as its conversations need it."""
    from openprogram.state.store.project.location import bound_execution_state

    if bound_execution_state(project) is not None:
        raise BoardError("folder_missing", f"The folder of the project is not there or is another one now: {project.path}. "
                                           "The project's page shows how to locate it.",
                         f"项目文件夹不存在或已被替换：{project.path}。可在项目页面重新定位。")


def _put_away_old_run(item: WorkItem, *, keep_worktree: bool = False) -> dict[str, Any]:
    """What a new run changes in the task's metadata; an unchanged worktree of the old one goes."""
    from openprogram.state.worktree.manager import WorktreeError, get_manager

    old = None if keep_worktree else _worktree(item)
    if _is_active(old) and not get_manager().holds_work(old):
        try:
            get_manager().discard_worktree(old.id)
        except WorktreeError:
            _log.info("unchanged worktree %s of a board task not removed", old.id, exc_info=True)
    return {"earlier_cost_usd": cost_of(item) or None, "queued": None, "hold": None, "feedback": None}


def _require_startable(board: ProjectWorkBoard, item: WorkItem) -> None:
    if item.status not in ("open", "blocked"):
        raise BoardError("not_open", {
            "review": "Its result waits to be accepted or sent back.", "done": "It is done; reopen it to work on it again.",
            "cancelled": "It was removed; restore it first.",
        }.get(item.status, "It is being worked on already."), {
            "review": "它的结果正等待验收或退回。", "done": "它已完成，要再次处理请先重新打开。", "cancelled": "它已被移除，请先恢复。",
        }.get(item.status, "它已在进行中。"))
    if item.metadata.get("split"):
        raise BoardError("split", "Start its parts; it is done when they are.", "请启动它的各个部分，它们完成后它才算完成。")
    if tasks.waiting_for(item, {known.item_id: known for known in board.list_items()}):
        raise BoardError("waits", "It waits for other tasks to be accepted.", _WAITS_ZH)


def start(project_id: str, item_id: str) -> WorkItem:
    """Open a conversation with the task, or queue it when the board already
    runs as many as it may. A run that cannot begin leaves the task with the reason."""
    project = tasks.require_project(project_id)
    board = tasks.board_of(project_id)
    with lock_of(project_id):
        item = tasks.item_of(board, item_id)
        _require_startable(board, item)
        _require_budget(board)
        taken = board.begin_run(item.item_id, from_statuses=("open", "blocked"), owner_id=RUN_OWNER,
                                limit=tasks.limits(board.settings())["max_parallel"])
        if taken is None:
            if item.status == "blocked":
                # Without its output, ``open`` would forget the report of an earlier run.
                board.transition(item.item_id, "open", output=item.output, note="queued")
            queued = board.edit_item(item.item_id, metadata={"queued": item.metadata.get("queued") or {"at": time.time()}})
            tasks.changed(project_id)
            return queued
        _starting.add(item.item_id)
    tasks.changed(project_id)
    return _open(project, board, item, feedback=str(item.metadata.get("feedback") or ""))


def _open(project: Any, board: ProjectWorkBoard, item: WorkItem, *, feedback: str = "", worktree: Any | None = None) -> WorkItem:
    """The new conversation of a task that was taken for a run; ``worktree`` is one an earlier run left."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.worktree.manager import WorktreeError, get_manager
    from openprogram.state.worktree.store import save_worktree

    item_id, session_id = item.item_id, None
    run: dict[str, Any] = {"where": "conversation", "started_at": time.time()}
    made = None
    inside = ""
    try:
        _require_folder(project)
        old = _put_away_old_run(item, keep_worktree=worktree is not None)
        session_id, agent_id, run["agent_name"] = _new_conversation(project, item.title, str(item.metadata.get("agent") or ""))
        if worktree is not None:
            worktree.parent_session, worktree.parent_job, worktree.parent_branch = session_id, None, None
            worktree.ephemeral = False
            save_worktree(worktree)
        elif item.metadata.get("worktree") is not False and (repository := repository_of(project)):
            try:
                worktree = made = get_manager().create_worktree(repository, label=item.title[:40], parent_session=session_id)
            except WorktreeError as exc:
                raise BoardError("worktree", f"No git worktree could be made for it: {exc}. It can also work in the "
                                             "project folder itself (Edit).",
                                 f"无法为它创建 git worktree：{exc}。也可以让它直接在项目文件夹中工作（编辑）。") from exc
            from openprogram.host.project_commands import prepare_new
            from openprogram.runtime.execution.run_control import as_conversation

            # The prompt of the task's turns says that it runs (``project_commands.standing_note``).
            as_conversation(session_id, lambda: prepare_new(made.worktree_path))
        if worktree is not None:
            run["worktree_id"] = worktree.id
            inside = _folder_in(worktree.source_repo, project)
        note = task_note(board, item, worktree, feedback=feedback, inside=inside)
        if item_id in _stop_asked:
            raise BoardError("stopped", "")
        execution_id = _begin_turn(project.id, board, session_id, agent_id, task_message(item, feedback), note)
    except Exception as exc:  # noqa: BLE001 - said on the task, where it can be started again
        if not isinstance(exc, BoardError):
            _log.warning("board task %s not started", item_id, exc_info=True)
        if made is not None:
            get_manager().discard_worktree(made.id, force=True)
        if session_id is not None:
            default_db().delete_session(session_id)
        if isinstance(exc, BoardError) and exc.code == "stopped":
            _fail(board, item_id, "stopped", "")
        else:
            _fail(board, item_id, "not_started", str(exc) or type(exc).__name__, getattr(exc, "zh", ""))
        if feedback:
            board.edit_item(item_id, metadata={"feedback": feedback})
        _not_begun(project.id, item_id)
        tasks.changed(project.id)
        return tasks.item_of(board, item_id)
    board.edit_item(item_id, metadata={**old, "run": run})
    board.set_run(item_id, session_id=session_id, execution_id=execution_id)
    _begun(project.id, board, item_id)
    _show_conversation(session_id)
    settle(project.id, board, board.get_item(item_id))
    tasks.changed(project.id)
    return tasks.item_of(board, item_id)


def again(project_id: str, item_id: str, note: str) -> WorkItem:
    """Work on the task goes on with ``note``: in its conversation while it is
    there, else in a new one that gets the earlier report and the same worktree."""
    project = tasks.require_project(project_id)
    board = tasks.board_of(project_id)
    with lock_of(project_id):
        item = tasks.item_of(board, item_id)
        if item.status not in ("review", "blocked"):
            raise BoardError("not_open", "Only a task whose work has ended can go on.", "只有工作已结束的任务可以继续。")
        if item.metadata.get("split"):
            raise BoardError("split", "Start its parts; it is done when they are.", "请启动它的各个部分，它们完成后它才算完成。")
        if Running().of(item):
            raise BoardError("running", "It is being worked on already.", "它已在进行中。")
        _require_budget(board)
        in_place = tasks.run_of(item).get("where") in ("conversation", "here") and conversation_exists(item.session_id)
        before = item.status
        if board.begin_run(item.item_id, from_statuses=("review", "blocked"), owner_id=RUN_OWNER, limit=None) is None:
            raise BoardError("waits", "It waits for other tasks to be accepted.", _WAITS_ZH)
        _starting.add(item.item_id)
    # Kept until the run has begun: a restart in between loses no note.
    board.edit_item(item.item_id, metadata={"feedback": note})
    tasks.changed(project_id)
    if not in_place:
        worktree = _worktree(item)
        return _open(project, board, item, feedback=note, worktree=worktree if _is_active(worktree) else None)
    try:
        execution_id = _begin_turn(project_id, board, str(item.session_id), _agent_of(str(item.session_id)), note)
        run = {k: v for k, v in tasks.run_of(item).items() if k not in ("ended_at", *_PROBLEM)}
        board.edit_item(item.item_id, metadata={"run": run, "queued": None, "feedback": None})
        board.set_run(item.item_id, session_id=item.session_id, execution_id=execution_id)
    except BaseException:
        board.transition(item.item_id, before, output=item.output, note="not continued")
        board.edit_item(item.item_id, metadata={"feedback": item.metadata.get("feedback")})
        _not_begun(project_id, item.item_id)
        raise
    finally:
        tasks.changed(project_id)
    _begun(project_id, board, item.item_id)
    settle(project_id, board, board.get_item(item.item_id))
    return tasks.item_of(board, item.item_id)


def stop(project_id: str, item_id: str) -> WorkItem:
    """Stop the work on a task, or take it out of the queue."""
    from openprogram.runtime.execution.run_control.cancellation import cancel_execution, cancel_session_executions

    board = tasks.board_of(project_id)
    item = tasks.item_of(board, item_id)
    if item.metadata.get("queued"):
        item = board.edit_item(item.item_id, metadata={"queued": None, "hold": True})
        tasks.changed(project_id)
        return item
    if item.status == "claimed":
        # A claim of ``work_board_manage``: nothing of ours runs, so it is given back.
        item = board.transition(item.item_id, "open", note="released")
        tasks.changed(project_id)
        return item
    with lock_of(project_id):
        if item.item_id in _starting:
            # Its conversation is being opened; whoever opens it ends it (``_begun``).
            _stop_asked.add(item.item_id)
            return item
    if Running().of(item) is None:
        settle(project_id, board, item)
        tasks.changed(project_id)
        return tasks.item_of(board, item.item_id)
    try:
        if tasks.run_of(item).get("where") == "conversation":
            cancel_session_executions(str(item.session_id))
        else:
            cancel_execution(str(item.execution_id))
    except Exception as exc:  # noqa: BLE001 - it ended in the meantime, or says why not
        if Running().of(tasks.item_of(board, item.item_id)):
            raise BoardError("not_stopped", f"It could not be stopped: {exc}", f"未能停止：{exc}") from exc
    settle(project_id, board, board.get_item(item.item_id))
    tasks.changed(project_id)
    return tasks.item_of(board, item.item_id)


# ── the end of a run ─────────────────────────────────────────────────


def settle(project_id: str, board: ProjectWorkBoard, item: WorkItem | None, running: Running | None = None) -> bool:
    """Write the end of the task's run when it has ended; whether anything changed.

    Also for a task in review whose conversation went on: its result is then
    that of the last turn."""
    if item is None or item.status not in ("in_progress", "review", "blocked"):
        return False
    run = tasks.run_of(item)
    if (not run_is_ours(item)) if item.status == "in_progress" else run.get("where") != "conversation":
        return False
    if (running or Running()).of(item):
        return False
    with lock_of(project_id):
        item = board.get_item(item.item_id)
        if item is None or item.status not in ("in_progress", "review", "blocked") or item.item_id in _starting:
            return False
        run = tasks.run_of(item)
        if item.status == "in_progress" and not item.execution_id:
            # The Worker ended while its conversation was being opened.
            _fail(board, item.item_id, "interrupted", "OpenProgram stopped before the work began.", "OpenProgram 在工作开始前已停止。")
            tasks.changed(project_id)
            return True
        execution = _last_execution(item)
        if execution is not None and run.get("settled") == execution.execution_id and item.status != "in_progress":
            return False
        if execution is None and item.status != "in_progress":
            return False
        status, problem = execution.status.value if execution is not None else "missing", None
        if status not in ("completed", "failed", "cancelled", "interrupted", "missing"):
            return False
        text = _reply_of(execution) if execution is not None else ""
        over = _release_spending(execution.execution_id) if execution is not None else False
        reason = str(getattr(execution, "reason_code", "") or "")
        if status != "completed":
            if status == "missing":
                problem = "interrupted" if conversation_exists(item.session_id) else "conversation_deleted"
            elif status != "interrupted" and (over or reason.startswith("budget.")):
                problem = "budget"
            else:
                problem = {"cancelled": "stopped", "interrupted": "interrupted"}.get(status, "failed")
        run.update(ended_at=time.time(), settled=getattr(execution, "execution_id", None))
        if problem and item.status == "review":
            # A later turn of its conversation did not finish; the result that waits stays.
            board.edit_item(item.item_id, metadata={"run": {**run, "cost_usd": round(run_cost(item), 6)}})
            return True
        for name in _PROBLEM:
            run.pop(name, None)
        if problem:
            # The state says these by itself; a code of the runtime tells the person nothing more.
            said = text or ("" if problem in ("stopped", "interrupted", "budget", "conversation_deleted") else reason)
            run.update(problem=problem, problem_text=said[:500])
        run["cost_usd"] = round(run_cost(item), 6)
        try:
            changes = changes_of(item)
        except Exception:  # noqa: BLE001 - the result is shown without its files
            _log.warning("changes of board task %s not read", item.item_id, exc_info=True)
            changes = run.get("changes")
        if changes:
            run["changes"] = changes
        board.edit_item(item.item_id, metadata={"run": run, "queued": None})
        output = {"text": text[:tasks.RESULT_MAX]} if text else None
        # A run that ended badly keeps the report of the one before it: its own text is the problem's.
        board.transition(item.item_id, "blocked" if problem else "review",
                         output=None if problem else output, note=problem or "finished")
        if run.get("where") == "conversation" and problem != "stopped":
            # A sub-agent's end reaches the coordinator by itself, and what a person stopped is theirs.
            if problem:
                note(board, f"Task {item.item_id} ({item.title}) did not finish: {problem}.")
            elif board.settings().get("agent_accepts"):
                note(board, f"Task {item.item_id} ({item.title}) has finished and waits to be accepted.")
    tasks.changed(project_id)
    return True


def reconcile(project_id: str) -> Running:
    """Bring the tasks in step with their executions; for a read in the Worker."""
    board = tasks.board_of(project_id)
    now = time.time()
    if any(item.lease_expires_at is not None and item.lease_expires_at <= now
           for status in ("claimed", "in_progress") for item in board.list_items(status=status)):
        # A worker that held a task under a lease is gone; the task takes no place any more.
        board.reclaim_expired_leases()
        tasks.changed(project_id)
    running = Running()
    for item in board.list_items(status="in_progress"):
        if run_is_ours(item):
            settle(project_id, board, item, running)
    return running


def run_is_ours(item: WorkItem) -> bool:
    """A task the board runs, not one claimed under a lease (``work_board_manage``)."""
    return item.lease_expires_at is None and (bool(tasks.run_of(item)) or item.owner_id == RUN_OWNER)


def execution_ended(_executions: Any, execution: Any) -> None:
    """``turn_hooks`` ``execution_terminal``: a run of a board may have ended."""
    from openprogram.runtime.conversation.run_control import is_worker_stopping

    session_id, execution_id = str(execution.session_id or ""), str(execution.execution_id or "")
    if not session_id or is_worker_stopping():
        return  # what a stopping Worker leaves is settled when the next one reads the board
    project_id = tasks.project_of(session_id)
    if not tasks.exists(project_id):
        return
    board = tasks.board_of(project_id)
    items = [item for item in board.items_of_run(session_id, execution_id) if item.status not in ("done", "cancelled")
             and (item.execution_id == execution_id
                  or (not execution.parent_execution_id and tasks.run_of(item).get("where") == "conversation"))]
    if not items and board.settings().get("coordinator") != session_id:
        return
    threading.Thread(target=_after_end, args=(project_id, [item.item_id for item in items]),
                     name="project-board", daemon=True).start()


def _after_end(project_id: str, item_ids: list[str]) -> None:
    board = tasks.board_of(project_id)
    try:
        for item_id in item_ids:
            settle(project_id, board, board.get_item(item_id))
        pump(project_id)
    except Exception:  # noqa: BLE001 - the next read of the board does the same
        _log.warning("the board of project %s was not brought up to date", project_id, exc_info=True)


# ── what comes next ──────────────────────────────────────────────────


def ready_items(items: list[WorkItem]) -> list[WorkItem]:
    by_id = {item.item_id: item for item in items}
    return [item for item in items if item.status == "open" and not item.metadata.get("split")
            and not tasks.waiting_for(item, by_id)]


def pump(project_id: str) -> None:
    """Start what the board may start now: the queued tasks, then the ready
    ones when the board starts them by itself; then tell the coordinator."""
    board = tasks.board_of(project_id)
    reconcile(project_id)
    tried: set[str] = set()
    while True:
        with lock_of(project_id):
            settings = board.settings()
            limits = tasks.limits(settings)
            items = board.list_items()
            if sum(item.status in ("in_progress", "claimed") for item in items) >= limits["max_parallel"]:
                break
            if limits["budget_usd"] and spent(board, items, settings) >= limits["budget_usd"]:
                break
            ready = [item for item in ready_items(items) if item.item_id not in tried]
            queued = sorted((item for item in ready if item.metadata.get("queued")),
                            key=lambda item: float((item.metadata["queued"] or {}).get("at") or 0.0))
            waiting = queued or ([item for item in ready if not item.metadata.get("hold")] if limits["auto_start"] else [])
        if not waiting:
            break
        tried.add(waiting[0].item_id)
        try:
            start(project_id, waiting[0].item_id)
        except BoardError as exc:
            _log.info("board task %s not started: %s", waiting[0].item_id, exc)
    _tell_coordinator(project_id, board)


def pump_soon(project_id: str) -> None:
    def run() -> None:
        try:
            pump(project_id)
        except Exception:  # noqa: BLE001 - the next read of the board does the same
            _log.warning("the board of project %s was not looked through", project_id, exc_info=True)

    threading.Thread(target=run, name="project-board", daemon=True).start()


# ── the coordinator ──────────────────────────────────────────────────


def note(board: ProjectWorkBoard, text: str) -> None:
    """Keep a line for the coordinator; it gets all of them with its next turn."""
    settings = board.settings()
    if settings.get("coordinator"):
        board.save_settings({"notes": [*(settings.get("notes") or []), text][-50:]})


def _tell_coordinator(project_id: str, board: ProjectWorkBoard) -> None:
    from openprogram.runtime.conversation.turn_admission.owner_turn import start_owner_turn_when_free

    with lock_of(project_id):
        settings = board.settings()
        session_id, notes = str(settings.get("coordinator") or ""), list(settings.get("notes") or [])
        if not session_id or not notes:
            return
        if not conversation_exists(session_id):
            board.save_settings({"coordinator": None, "notes": None})
            return
        budget = settings.get("budget_usd")
        if Running().sessions.get(session_id) or (budget and spent(board) >= float(budget)):
            return  # its turn's end, or a raised limit, comes back here
        board.save_settings({"notes": None})
    text = "\n".join(["News from the project's board (sent by the board, not typed by the person):", *(f"- {n}" for n in notes),
                      "Look at the board and go on: start what is ready within the limits, or say in one short message "
                      "that everything is done or what you need from the person."])
    execution_id = start_owner_turn_when_free(session_id, _agent_of(session_id), text, wait_s=_NOTE_WAIT_S,
                                              name="project-board", reason_code="board_turn_failed", automation=AUTOMATION)
    if execution_id is None:
        board.save_settings({"notes": [*notes, *(board.settings().get("notes") or [])][-50:]})
    else:
        _watch_spending(project_id, board, execution_id)


def plan(project_id: str, goal: str, agent: str = "") -> str:
    """Ask an agent to split a goal into tasks and follow them; its conversation."""
    from openprogram.programs.tools.agents.agent.agent.agent import outside_helper

    goal = goal.strip()
    if not goal:
        raise BoardError("goal_missing", "Say what is to be done.", "请说明要做什么。")
    if agent and outside_helper(agent) is not None:
        raise BoardError("agent_unsuited", "An outside agent cannot use the board. Choose one of the Agents here; it can "
                                           "give tasks to outside agents.",
                         "外部 Agent 无法使用看板。请选择这里的 Agent，它可以把任务交给外部 Agent。")
    project = tasks.require_project(project_id)
    with lock_of(project_id):  # two windows do not open two coordinators
        return _plan(project, tasks.board_of(project_id), goal, agent)


def _plan(project: Any, board: ProjectWorkBoard, goal: str, agent: str) -> str:
    project_id = project.id
    _require_folder(project)
    _require_budget(board)
    settings = board.settings()
    limits = tasks.limits(settings)
    now = str(settings.get("coordinator") or "")
    if now and conversation_exists(now):
        if Running().sessions.get(now):
            raise BoardError("busy", "The coordinator is answering now; write to it in its conversation or wait.",
                             "协调 Agent 正在回复。请等待，或在它的会话中写消息。")
    else:
        now = ""
    if now and not agent:
        _begin_turn(project_id, board, now, _agent_of(now), f"There is something new for the project's board:\n\n{goal}\n\n"
                    "Add it as tasks beside the ones that are there, and follow them as before.")
        return now
    title = " ".join(goal.split())[:60]
    session_id, agent_id, _name = _new_conversation(project, title, agent)
    lines = [
        "You coordinate a larger piece of work in this project on its board (the tool work_board_manage):", "", goal, "",
        "1. Look at the project and at the board (action board).",
        "2. Split the work into tasks that one agent can finish and that can be checked by themselves (action add: title, "
        "description with everything the agent needs to know, depends_on for the tasks it builds on). Tasks that change "
        "the same files wait for each other. Do not add a task that is there already.",
        f"3. Start the ready ones (action start); at most {limits['max_parallel']} run at a time"
        + (f", and the whole board may spend ${limits['budget_usd']:.2f}" if limits["budget_usd"] else "")
        + ". Each runs as an agent of yours, and its result comes to you as a notice: end your turn instead of waiting.",
        ("4. Check a finished task. When it is good, merge its worktree if it has one (worktree_merge) and accept it "
         "(action accept); else send it back (action send_back with a note) and start it again."
         if limits["agent_accepts"] else
         "4. A finished task waits for the person to accept it on the board. You are told when they did; then start "
         "what has become ready. Do not merge its worktree yourself."),
        "5. When everything is done, say so in a short summary.",
        "Do not do the tasks yourself. If the goal leaves open something that changes the split, ask first.",
    ]
    board.save_settings({"other_cost_usd": round(float(settings.get("other_cost_usd") or 0.0)
                                                 + coordinator_cost(settings, board.list_items()), 6) or None,
                         "coordinator": session_id, "notes": None})
    try:
        _begin_turn(project_id, board, session_id, agent_id, "\n".join(lines))
    except BaseException:
        from openprogram.runtime.context.session_database import default_db

        board.save_settings({"coordinator": now or None})
        default_db().delete_session(session_id)
        raise
    _show_conversation(session_id)
    tasks.changed(project_id)
    return session_id


def unfollow(project_id: str) -> None:
    """The coordinator is told nothing more; its conversation stays."""
    board = tasks.board_of(project_id)
    settings = board.settings()
    board.save_settings({"other_cost_usd": round(float(settings.get("other_cost_usd") or 0.0)
                                                 + coordinator_cost(settings, board.list_items()), 6) or None,
                         "coordinator": None, "notes": None})
    tasks.changed(project_id)


# ── acceptance ───────────────────────────────────────────────────────


def accept(project_id: str, item_id: str, *, merge: bool = True, by_agent: bool = False) -> WorkItem:
    """Take a finished task: its worktree is merged into the project, or with
    ``merge=False`` kept as a branch, and what waited for the task becomes ready."""
    from openprogram.state.worktree.manager import WorktreeError, get_manager
    from openprogram.state.worktree.types import is_terminal

    board = tasks.board_of(project_id)
    item = tasks.item_of(board, item_id)
    if item.status != "review":
        raise BoardError("not_in_review", "Only a finished task can be accepted.", "只有已完成的任务可以验收。")
    if by_agent and not board.settings().get("agent_accepts"):
        raise BoardError("person_accepts", "On this board the person accepts finished tasks.")
    if Running().of(item):
        raise BoardError("running", "Its conversation is working again; wait for it to finish.", "它的会话又在工作，请等待结束。")
    with lock_of(project_id):
        item = tasks.item_of(board, item.item_id)
        if item.status != "review":
            raise BoardError("not_in_review", "It was accepted or sent back in another window.", "它已在另一个窗口中验收或退回。")
        run, manager = tasks.run_of(item), get_manager()
        worktree = manager.reopen_interrupted_merge(str(run["worktree_id"])) if run.get("worktree_id") else None
        if worktree is not None and not is_terminal(worktree.status) and not _is_active(worktree):
            raise BoardError("running", "Its worktree is being merged now; wait a moment.", "它的 worktree 正在合并，请稍候。")
        if worktree is not None and not _is_active(worktree):
            # Merged, kept or discarded in the conversation or on the Worktrees page.
            run["changes"] = {**(run.get("changes") or {}), **_what_became_of(worktree)}
        elif worktree is not None:
            changes = changes_of(item) or {}
            has_work = manager.holds_work(worktree)
            if has_work and merge and not by_agent and not os.path.isdir(worktree.worktree_path):
                raise BoardError("merge_failed", f"The folder of its worktree is gone. What was committed is on the branch "
                                 f"{worktree.branch_name}; accept the task without merging to keep that branch.",
                                 f"它的 worktree 文件夹已不存在。已提交的内容在分支 {worktree.branch_name} 上；选择“验收但不合并”可保留该分支。")
            if by_agent and has_work:
                raise BoardError("not_merged", f"Merge its worktree {worktree.id} first (worktree_merge), then accept it.")
            try:
                if not has_work:
                    worktree = manager.discard_worktree(worktree.id)
                elif merge:
                    worktree = manager.merge_worktree(worktree.id, strategy="auto", commit_pending=True,
                                                      message=item.title, delete_branch=True)
                else:
                    worktree = manager.keep_worktree(worktree.id)
            except WorktreeError as exc:
                code, _, detail = str(exc).partition(": ")
                known = re.fullmatch(r"[a-z_]+", code) is not None
                said = (detail if known and detail else str(exc)).strip()[:1500]
                raise BoardError("merge_conflict" if code == "merge_conflict" else "merge_failed", said,
                                 "" if code == "merge_conflict" else f"未合并，任务仍待验收。Git 的说明：{said}") from exc
            run["changes"] = {**changes, **_what_became_of(worktree)}
        run["cost_usd"] = round(run_cost(item), 6)
        board.edit_item(item.item_id, metadata={"run": run})
        board.transition(item.item_id, "done", note="accepted by the coordinator" if by_agent else "accepted")
        tasks.roll_up(board, item.parent_id)
    if not by_agent and board.settings().get("coordinator"):
        left = [known for known in board.list_items() if known.status not in ("done", "cancelled")]
        ready = ready_items(left)
        # It is told only what it can act on; each note is a turn that costs something.
        if not left:
            note(board, f"The person accepted task {item.item_id} ({item.title}). Every task of the board is done.")
        elif ready and not board.settings().get("auto_start"):
            note(board, f"The person accepted task {item.item_id} ({item.title}). Ready to start now: "
                 + ", ".join(f"{known.item_id} ({known.title})" for known in ready[:10]) + ".")
    tasks.changed(project_id)
    pump_soon(project_id)
    return tasks.item_of(board, item.item_id)


# ── work an agent does ───────────────────────────────────────────────


def start_for_agent(project_id: str, item_id: str) -> tuple[WorkItem, str]:
    """An agent's start: the task runs as a sub-agent of the calling turn, with
    that turn's permission; the sub-agent's result comes back to the caller."""
    from openprogram.programs.tools.agents.agent.agent.agent import _agent_impl, outside_helper
    from openprogram.runtime.execution.run_control import get_current_session_id
    from openprogram.state.worktree.store import find_for_job

    session_id = get_current_session_id()
    if not session_id:
        raise BoardError("no_turn", "An agent starts a task from inside its turn.")
    board = tasks.board_of(project_id)
    with lock_of(project_id):
        reconcile(project_id)
        item = tasks.item_of(board, item_id)
        _require_startable(board, item)
        _require_budget(board)
        limit = tasks.limits(board.settings())["max_parallel"]
        if board.begin_run(item.item_id, from_statuses=("open", "blocked"), owner_id=RUN_OWNER, limit=limit) is None:
            raise BoardError("full", f"The board runs {limit} tasks at a time. End your turn; start it when a result has come.")
        _starting.add(item.item_id)
    tasks.changed(project_id)
    agent = str(item.metadata.get("agent") or "")
    budget = board.settings().get("budget_usd")
    feedback = str(item.metadata.get("feedback") or "")
    try:
        outside = bool(agent) and outside_helper(agent) is not None
        answer = _agent_impl(
            task_text(board, item, feedback=feedback) + "\nWhen you work in a git worktree, commit your changes there.",
            description=item.title, agent=agent, run_in_background=True,
            isolation="none" if item.metadata.get("worktree") is False else "",
            # An outside agent cannot be held to a limit while it runs; the board stops starting tasks once it is spent.
            budget={"max_cost_usd": max(0.01, float(budget) - spent(board))} if budget and not outside else None)
        found = re.search(r"execution_id=(\S+)", answer)
        if found is None:
            raise BoardError("not_started", answer.removeprefix("[agent error]").strip())
    except BaseException:
        board.transition(item.item_id, item.status if item.status == "blocked" else "open", output=item.output, note="not started")
        _not_begun(project_id, item.item_id)
        tasks.changed(project_id)
        raise
    execution_id = found.group(1)
    worktree = find_for_job(execution_id)
    old = _put_away_old_run(item)
    run = {"where": "sub_agent", "started_at": time.time(), "agent_name": agent or None,
           **({"worktree_id": worktree.id} if worktree is not None else {})}
    board.edit_item(item.item_id, metadata={**old, "run": run})
    board.set_run(item.item_id, session_id=session_id, execution_id=execution_id)
    _begun(project_id, board, item.item_id)
    settle(project_id, board, board.get_item(item.item_id))
    tasks.changed(project_id)
    return tasks.item_of(board, item.item_id), answer


def take(project_id: str, item_id: str) -> WorkItem:
    """The calling agent works on the task in its own conversation; the end of its turn, or ``report``, ends the run."""
    from openprogram.runtime.execution.run_control import get_current_execution_id, get_current_session_id

    session_id, execution_id = get_current_session_id(), get_current_execution_id()
    if not session_id or not execution_id:
        raise BoardError("no_turn", "An agent takes a task from inside its turn.")
    board = tasks.board_of(project_id)
    with lock_of(project_id):
        item = tasks.item_of(board, item_id)
        _require_startable(board, item)
        old = _put_away_old_run(item)
        if board.begin_run(item.item_id, from_statuses=("open", "blocked"), owner_id=RUN_OWNER, limit=None) is None:
            raise BoardError("not_open", "It was taken in the meantime.")
        board.edit_item(item.item_id, metadata={**old, "run": {"where": "here", "started_at": time.time()}})
        board.set_run(item.item_id, session_id=session_id, execution_id=execution_id)
    tasks.changed(project_id)
    return tasks.item_of(board, item.item_id)


def report(project_id: str, item_id: str, text: str) -> WorkItem:
    """The agent that took a task says it is finished, before its turn ends."""
    from openprogram.runtime.execution.run_control import get_current_session_id

    board = tasks.board_of(project_id)
    with lock_of(project_id):
        item = tasks.item_of(board, item_id)
        run = tasks.run_of(item)
        if item.status != "in_progress" or run.get("where") != "here" or item.session_id != get_current_session_id():
            raise BoardError("not_yours", "Only the agent that took the task reports on it; an agent started with a task "
                                          "reports with its last message.")
        run.update(ended_at=time.time())
        run["cost_usd"] = round(run_cost(item), 6)
        board.edit_item(item.item_id, metadata={"run": run})
        board.transition(item.item_id, "review", output={"text": text.strip()[:tasks.RESULT_MAX]}, note="finished")
    tasks.changed(project_id)
    return tasks.item_of(board, item.item_id)


def send_back_for_agent(project_id: str, item_id: str, text: str) -> WorkItem:
    """The coordinator does not take a result: the task can be started again, and the note goes to that run."""
    board = tasks.board_of(project_id)
    if not board.settings().get("agent_accepts"):
        raise BoardError("person_accepts", "On this board the person accepts finished tasks or sends them back.")
    if not text.strip():
        raise BoardError("note_missing", "Say what is missing.")
    with lock_of(project_id):
        item = tasks.item_of(board, item_id)
        if item.status != "review":
            raise BoardError("not_in_review", "Only a finished task can be sent back.")
        board.edit_item(item.item_id, metadata={
            "feedback": text.strip()[:tasks.RESULT_MAX], "run": {**tasks.run_of(item), "problem": "sent_back"}})
        # ``review`` leads to ``blocked`` only through a run; the report stays with the task.
        board.transition(item.item_id, "in_progress", note="sent back")
        board.transition(item.item_id, "blocked", note=text.strip()[:500])
    tasks.changed(project_id)
    return tasks.item_of(board, item.item_id)
