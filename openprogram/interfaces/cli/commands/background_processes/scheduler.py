"""``openprogram scheduler <verb>`` CLI commands."""
from __future__ import annotations

from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table
from openprogram.interfaces.cli.commands.background_processes import event_tasks


def _cmd_list(*, as_json: bool = False) -> int:
    from openprogram.runtime.scheduler import service

    tasks = service.list_tasks()
    if as_json:
        emit_json({"tasks": tasks})
        return 0
    if not tasks:
        print("No scheduled tasks.")
        return 0
    from openprogram.runtime.scheduler import event_sources

    rows = [
        [
            str(t.get("id", "")),
            str(t.get("type", "")),
            "yes" if t.get("enabled") else "no",
            f"when {event_sources.told(t['event'])}" if t.get("event") else str(t.get("cron") or t.get("run_at") or "-"),
            str(t.get("title", "")),
        ]
        for t in tasks
    ]
    print(format_table(["id", "type", "enabled", "schedule", "title"], rows))
    return 0


def _cmd_show(task_id: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.scheduler import service

    task = service.get_task(task_id)
    if task is None:
        return emit_error(f"Task {task_id!r} not found", as_json=as_json)
    if as_json:
        emit_json(task)
        return 0
    for key in ("id", "title", "type", "enabled", "cron", "run_at", "watch", "cwd", "prompt", "command", "reminder", "notes"):
        val = task.get(key)
        if val not in (None, ""):
            print(f"{key:10}: {val}")
    if task.get("event"):
        from openprogram.runtime.scheduler import event_sources

        print(f"{'event':10}: {event_sources.told(task['event'])}")
        print(f"{'':10}  openprogram scheduler events {task_id}  shows what started it")
    return 0


def _cmd_add(args, *, as_json: bool = False) -> int:
    from openprogram.runtime.scheduler import service

    try:
        task = service.create_task(
            title=args.title,
            task_type=args.task_type,
            prompt=getattr(args, "prompt", None),
            command=getattr(args, "command_text", None),
            reminder=getattr(args, "reminder", None),
            cron=getattr(args, "cron", None),
            run_at=getattr(args, "run_at", None),
            enabled=not bool(getattr(args, "disabled", False)),
            notes=getattr(args, "notes", "") or "",
            cwd=getattr(args, "cwd", None),
            watch=getattr(args, "watch", None),
            event=event_tasks.event_of(args),
        )
    except Exception as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(task)
    else:
        print(f"Created task {task.get('id')!r}: {task.get('title')}")
    return 0


def _cmd_update(task_id: str, args, *, as_json: bool = False) -> int:
    from openprogram.runtime.scheduler import service

    patch = {}
    for attr, field in (
        ("title", "title"),
        ("cron", "cron"),
        ("run_at", "run_at"),
        ("prompt", "prompt"),
        ("command_text", "command"),
        ("reminder", "reminder"),
        ("notes", "notes"),
        ("cwd", "cwd"),
        ("watch", "watch"),
    ):
        val = getattr(args, attr, None)
        if val is not None:
            patch[field] = val
    try:
        event = event_tasks.event_of(args)
    except ValueError as exc:
        return emit_error(str(exc), as_json=as_json, code=2)
    if event:
        patch["event"] = event
    if not patch:
        return emit_error("Pass at least one field to update", as_json=as_json, code=2)
    try:
        task = service.update_task(task_id, patch)
    except Exception as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(task)
    else:
        print(f"Updated task {task_id!r}.")
    return 0


def _cmd_set_enabled(task_id: str, *, enabled: bool, as_json: bool = False) -> int:
    from openprogram.runtime.scheduler import service

    try:
        task = service.update_task(task_id, {"enabled": enabled})
    except Exception as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(task)
    else:
        verb = "Enabled" if enabled else "Disabled"
        print(f"{verb} task {task_id!r}.")
    return 0


def _cmd_remove(task_id: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.scheduler import service

    removed = service.delete_task(task_id, by="cli")
    if not removed:
        return emit_error(f"Task {task_id!r} not found", as_json=as_json)
    if as_json:
        emit_json({"deleted": True, "id": task_id})
    else:
        print(f"Removed task {task_id!r}.")
    return 0


def dispatch_scheduler(args, parser) -> int:
    """Run ``openprogram scheduler <verb>`` and return process exit code."""
    verb = getattr(args, "scheduler_verb", None)
    as_json = bool(getattr(args, "json", False))
    if verb == "list":
        return _cmd_list(as_json=as_json)
    if verb == "show":
        return _cmd_show(args.task_id, as_json=as_json)
    if verb == "add":
        return _cmd_add(args, as_json=as_json)
    if verb == "update":
        return _cmd_update(args.task_id, args, as_json=as_json)
    if verb == "enable":
        return _cmd_set_enabled(args.task_id, enabled=True, as_json=as_json)
    if verb == "disable":
        return _cmd_set_enabled(args.task_id, enabled=False, as_json=as_json)
    if verb == "remove":
        return _cmd_remove(args.task_id, as_json=as_json)
    answered = event_tasks.dispatch(args)
    if answered is not None:
        return answered
    parser.print_commands()
    return 2
