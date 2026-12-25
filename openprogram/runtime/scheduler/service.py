"""Scheduler CRUD shared by the Agent tool, REST API, and worker."""

from __future__ import annotations

from datetime import datetime
import os
import time
import logging
from typing import Any

from openprogram.state.memory.references import (
    normalize as normalize_memory_refs,
    resolve as resolve_memory_refs,
)
from openprogram.runtime.scheduler import store

logger = logging.getLogger(__name__)


TASK_TYPES = frozenset({"once", "recurring", "monitor", "webhook", "event"})
# Task types whose cron may check a ``watch`` command instead of firing outright.
WATCH_TYPES = frozenset({"recurring", "monitor"})


def _parse_run_at(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("run_at must be an ISO 8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError("run_at must include a timezone")
    return parsed.isoformat()


def _run_minute(run_at: Any) -> datetime | None:
    """The moment a one-time task runs, to the minute: the editor shows no seconds
    and sends the time back in UTC, so the same time can be written differently."""
    try:
        return datetime.fromisoformat(str(run_at).replace("Z", "+00:00")).replace(second=0, microsecond=0)
    except ValueError:
        return None


def _validate_schedule(task_type: str, cron: str | None, run_at: str | None) -> tuple[str | None, str | None]:
    if task_type == "webhook":
        if cron or run_at:
            raise ValueError("webhook tasks run when called, not on a schedule")
        return None, None
    if task_type == "event" and not cron and not run_at:
        return None, None  # a chat message is pushed; other kinds have been given their interval
    if task_type == "once":
        if cron:
            raise ValueError("once tasks use run_at, not cron")
        if not run_at:
            raise ValueError("run_at is required for an enabled once task")
        return None, _parse_run_at(run_at)
    if run_at:
        raise ValueError(f"{task_type} tasks use cron, not run_at")
    if not cron or not store._valid_cron(cron):
        raise ValueError("cron must be a supported five-field expression or macro")
    return cron.strip(), None


def _validate_watch(task_type: str, watch: Any) -> str | None:
    watch = str(watch or "").strip() or None
    if watch and task_type not in WATCH_TYPES:
        raise ValueError("watch applies only to recurring and monitor tasks")
    if watch and len(watch) > 4000:
        raise ValueError("watch must be at most 4000 characters")
    return watch


def _validate_event(task_type: str, event: Any, cron: Any) -> tuple[dict[str, Any] | None, str | None]:
    """(what the task waits for, how often it looks) of an event task."""
    if task_type != "event":
        if event:
            raise ValueError("event applies only to event tasks")
        return None, cron
    from openprogram.runtime.scheduler import event_sources

    checked = event_sources.normalized(event)
    usual = event_sources.DEFAULT_CRON[checked["kind"]]
    if usual is None:
        return checked, None
    return checked, str(cron or "").strip() or usual


def _check_command(prompt: str | None, reminder: str | None, wake: bool) -> None:
    """Refuse a prompt that begins with a command (``/research``) and cannot run with nobody there."""
    text = str(prompt or (reminder if wake else "") or "").strip()
    if not text.startswith("/"):
        return
    from openprogram.runtime.conversation import turn_hooks
    from openprogram.runtime.scheduler.event_sources import EventError

    command = turn_hooks.provider("task_command")
    if command is None or not command.handles(text):
        return
    if not prompt:
        raise EventError(f"A reminder cannot run {text.split()[0]}. Make it a task whose prompt begins with it.",
                         f"提醒不能运行 {text.split()[0]}。请改为提示词以它开头的任务。")
    command.check(text)


def _refuse_denied(event: dict[str, Any] | None, session_id: str) -> None:
    """A task whose look a deny rule forbids is not saved; every client learns it here."""
    from openprogram.runtime.scheduler import event_sources

    if event:
        try:
            event_sources.refuse_denied(event, session_id, time.time())
        except event_sources.SourceError as exc:
            raise event_sources.EventError(exc.en, exc.zh) from exc


def _wake_origin(task_type: str, wake: bool, previous: dict | None = None) -> str | None:
    """Only a one-time wake created by an executing turn has that turn's lifetime."""
    if task_type != "once" or not wake:
        return None
    if previous and previous.get("type") == "once" and previous.get("wake"):
        spec, error = store._verify_execution_spec(previous.get("execution"))
        if error:
            raise ValueError(error)
        return spec.get("origin_execution_id")
    from openprogram.runtime.execution.run_control import get_current_execution_id

    return get_current_execution_id()


def create_task(
    *,
    title: str,
    task_type: str,
    prompt: str | None = None,
    command: str | None = None,
    reminder: str | None = None,
    workflow: str | None = None,
    input_data: dict[str, Any] | None = None,
    wake: bool = False,
    cron: str | None = None,
    run_at: str | None = None,
    enabled: bool = True,
    memory_refs: list[dict[str, str]] | None = None,
    notes: str = "",
    cwd: str | None = None,
    authority: dict[str, Any] | None = None,
    watch: str | None = None,
    event: dict[str, Any] | None = None,
) -> dict[str, Any]:
    task_type = str(task_type or "").strip().lower()
    if task_type not in TASK_TYPES:
        raise ValueError("task_type must be once, recurring, monitor, webhook, or event")
    event, cron = _validate_event(task_type, event, cron)
    _refuse_denied(event, store._origin_session()[0])
    watch = _validate_watch(task_type, watch)
    title = str(title or "").strip()
    if not title or len(title) > 200:
        raise ValueError("title is required and must be at most 200 characters")
    prompt = str(prompt or "").strip() or None
    command = str(command or "").strip() or None
    reminder = str(reminder or "").strip() or None
    workflow = str(workflow or "").strip() or None
    if sum(bool(body) for body in (prompt, command, reminder, workflow)) != 1:
        raise ValueError("pass exactly one of prompt, command, reminder, or workflow")
    if task_type == "monitor" and not prompt:
        raise ValueError("monitor tasks require a prompt")
    _check_command(prompt, reminder, wake)
    if wake and not reminder:
        raise ValueError("wake applies only to reminders")
    if input_data is not None and not isinstance(input_data, dict):
        raise ValueError("input_data must be a mapping")
    if not enabled and task_type == "once" and not run_at:
        cron_value, run_at_value = None, None
    else:
        cron_value, run_at_value = _validate_schedule(task_type, cron, run_at)
    refs = normalize_memory_refs(memory_refs)
    resolve_memory_refs(refs)
    if refs and not prompt:
        raise ValueError("memory_refs are supported only for prompt tasks")
    if cwd is None:
        from openprogram.state.worktree.context import current_worktree_path

        cwd = current_worktree_path() or os.getcwd()
    if not os.path.isabs(cwd) or not os.path.isdir(cwd):
        raise ValueError("cwd must be an existing absolute directory")
    if authority is None:
        from openprogram.runtime.permissions.authority import local_owner_authority

        authority = local_owner_authority()
    path = store._resolve_path()
    with store._store_lock(path):
        entry_id = store._mint_id()
        body_kind, body = next(
            (kind, value) for kind, value in
            (("prompt", prompt), ("command", command), ("reminder", reminder), ("workflow", workflow)) if value
        )
        now = int(time.time())
        entry: dict[str, Any] = {
            "id": entry_id,
            "title": title,
            "type": task_type,
            "enabled": bool(enabled),
            "notes": str(notes or ""),
            "created_at": now,
            "updated_at": now,
            "memory_refs": refs,
            body_kind: body,
        }
        if body_kind == "workflow" and input_data:
            entry["input_data"] = dict(input_data)
        if body_kind == "reminder":
            entry["wake"] = bool(wake)
        # Where the task was set, for that conversation's Activity panel. Not
        # authority: what runs is the signed execution spec.
        origin_session = store._origin_session()[0]
        if origin_session:
            entry["session_id"] = origin_session
        if watch:
            entry["watch"] = watch
        if event:
            entry["event"] = event
        if task_type == "webhook":
            from . import hooks
            entry["hook_key"] = hooks.new_key()
        if cron_value:
            entry["cron"] = cron_value
        if run_at_value:
            entry["run_at"] = run_at_value
        entry["execution"] = store._build_execution_spec(
            kind=body_kind,
            body=body,
            cwd=cwd,
            entry_id=entry_id,
            authority=authority,
            memory_refs=refs,
            wake=bool(wake),
            origin_execution_id=_wake_origin(task_type, bool(wake)),
            watch=watch,
            event=event,
            input_data=input_data if body_kind == "workflow" else None,
        )
        entries = store._load(path)
        entries.append(entry)
        store.upsert_task_entry(path, entries, entry)
    _tasks_changed()
    if event:
        from openprogram.runtime.scheduler import event_tasks

        event_tasks.begin_soon(entry)
    return entry


def _tasks_changed() -> None:
    from openprogram.runtime.scheduler import task_runs
    task_runs.tasks_changed()


def list_tasks() -> list[dict[str, Any]]:
    return store._load(store._resolve_path())


def once_result(task: dict[str, Any]) -> dict[str, Any] | None:
    """What came of a one-time task that has fired, or ``None`` before it does.

    ``status`` is the recorded end of that run (``task_runs``). It is ``None``
    while the run is going, and for a reminder, which records no run.
    """
    from openprogram.runtime.scheduler import task_runs, worker

    if task.get("type") != "once":
        return None
    task_id = str(task.get("id") or "")
    state = worker._load_state()
    if worker._last_stamp(state, task_id) is None or worker._start_abandoned(state.get(task_id)):
        return None
    try:
        due = datetime.fromisoformat(str(task.get("run_at") or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return {"status": None}
    # A task moved to a later time keeps the runs of its earlier one.
    run = next((run for run in task_runs.recent(task_id) if float(run.get("at") or 0) >= due), None)
    return {"status": run.get("status") if run else None}


def get_task(task_id: str) -> dict[str, Any] | None:
    return next((row for row in list_tasks() if row.get("id") == task_id), None)


def update_task(
    task_id: str,
    patch: dict[str, Any],
    *,
    authority: dict[str, Any] | None = None,
) -> dict[str, Any]:
    allowed = {
        "title", "enabled", "notes", "cron", "run_at", "prompt", "command",
        "reminder", "workflow", "input_data", "wake", "memory_refs", "cwd", "watch", "event",
    }
    if not isinstance(patch, dict) or not set(patch).issubset(allowed):
        raise ValueError("unsupported scheduler update field")
    path = store._resolve_path()
    with store._store_lock(path):
        entries = store._load(path)
        for index, current in enumerate(entries):
            if current.get("id") != task_id:
                continue
            updated = {**current, **patch, "updated_at": int(time.time())}
            title = str(updated.get("title") or "").strip()
            if not title or len(title) > 200:
                raise ValueError(
                    "title is required and must be at most 200 characters"
                )
            task_type = updated.get("type") or "recurring"
            watch = _validate_watch(task_type, updated.get("watch"))
            if watch:
                updated["watch"] = watch
            else:
                updated.pop("watch", None)
            event, updated["cron"] = _validate_event(task_type, updated.get("event"), updated.get("cron"))
            if event:
                updated["event"] = event
                if patch.get("event"):
                    _refuse_denied(event, str((current.get("execution") or {}).get("session_id") or ""))
            else:
                updated.pop("event", None)
            if not updated["cron"]:
                del updated["cron"]
            enabled = bool(updated.get("enabled", True))
            if not enabled and task_type == "once" and not updated.get("run_at"):
                pass
            else:
                cron_value, run_at_value = _validate_schedule(
                    task_type, updated.get("cron"), updated.get("run_at")
                )
                if cron_value:
                    updated["cron"] = cron_value
                    updated.pop("run_at", None)
                if run_at_value:
                    updated["run_at"] = run_at_value
                    updated.pop("cron", None)
            bodies = [kind for kind in store.EXECUTION_KINDS if kind in patch]
            if len(bodies) > 1:
                raise ValueError("update one of prompt, command, or reminder")
            for kind in bodies:
                body = str(patch.get(kind) or "").strip()
                if not body:
                    raise ValueError(f"{kind} must not be empty")
                if task_type == "monitor" and kind != "prompt":
                    raise ValueError("monitor tasks require a prompt")
                for other in store.EXECUTION_KINDS:
                    updated.pop(other, None)
                updated[kind] = body
                if kind != "prompt":
                    updated["memory_refs"] = []
            if bodies or patch.get("wake"):
                _check_command(updated.get("prompt"), updated.get("reminder"), bool(updated.get("wake")))
            if "reminder" in updated:
                updated["wake"] = bool(updated.get("wake"))
            else:
                if patch.get("wake"):
                    raise ValueError("wake applies only to reminders")
                updated.pop("wake", None)
            refs = normalize_memory_refs(updated.get("memory_refs"))
            resolve_memory_refs(refs)
            if refs and "prompt" not in updated:
                raise ValueError("memory_refs are supported only for prompt tasks")
            updated["memory_refs"] = refs
            execution = current.get("execution") or {}
            cwd = str(patch.get("cwd") or execution.get("cwd") or "")
            if not os.path.isabs(cwd) or not os.path.isdir(cwd):
                raise ValueError("cwd must be an existing absolute directory")
            if authority is None:
                from openprogram.runtime.permissions.authority import local_owner_authority

                authority = local_owner_authority()
            body_kind = next(
                kind for kind in store.EXECUTION_KINDS if kind in updated
            )
            origin = None
            if execution.get("session_id") is not None:
                # An edit made outside the conversation keeps the task's home.
                origin = (
                    str(execution["session_id"]),
                    str(execution.get("agent_id") or "main"),
                )
            updated["execution"] = store._build_execution_spec(
                kind=body_kind,
                body=updated[body_kind],
                cwd=cwd,
                entry_id=task_id,
                authority=authority,
                memory_refs=refs,
                wake=bool(updated.get("wake")),
                origin=origin,
                origin_execution_id=_wake_origin(task_type, bool(updated.get("wake")), current),
                watch=watch,
                event=event,
                input_data=updated.get("input_data") if body_kind == "workflow" else None,
            )
            updated.pop("cwd", None)
            entries[index] = updated
            store.upsert_task_entry(path, entries, updated)
            break
        else:
            raise KeyError(task_id)
    _tasks_changed()
    if updated.get("type") == "once" and _run_minute(updated.get("run_at")) != _run_minute(current.get("run_at")):
        from openprogram.runtime.scheduler import worker

        worker.forget_firing(task_id)
    if updated.get("type") == "event":
        from openprogram.runtime.scheduler import event_sources, event_tasks

        resumed = updated.get("enabled", True) and not current.get("enabled", True)
        before = current.get("event")
        if resumed or not before or event_sources.looked_at(before) != event_sources.looked_at(updated["event"]):
            event_tasks.restart(task_id)
            event_tasks.begin_soon(updated)
    return updated


def delete_task(task_id: str, *, by: str = "") -> bool:
    """Remove a task. ``by`` names what asked (the API, the cron tool, ...):
    the worker log is then the record of when a task went and through what."""
    path = store._resolve_path()
    with store._store_lock(path):
        entries = store._load(path)
        kept = [row for row in entries if row.get("id") != task_id]
        if len(kept) == len(entries):
            return False
        gone = next(row for row in entries if row.get("id") == task_id)
        store.delete_task_entry(path, kept, task_id)
    if gone.get("type") == "event":
        from openprogram.runtime.scheduler import event_tasks

        event_tasks.forget(task_id)
    _tasks_changed()
    logger.info("scheduler task %s (%s, %s) deleted by %s", task_id, gone.get("type") or "task",
                str(gone.get("title") or "")[:60], by or "an unnamed caller")
    return True


__all__ = [
    "TASK_TYPES", "create_task", "list_tasks", "get_task", "update_task",
    "delete_task",
]
