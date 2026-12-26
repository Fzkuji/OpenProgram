"""``openprogram scheduler <verb>`` CLI commands."""
from __future__ import annotations

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table
from openprogram.interfaces.cli.commands.background_processes import event_tasks

#: The fields ``show`` prints, in Chinese; in English a field is its own word.
_FIELDS_ZH = {"id": "ID", "title": "标题", "type": "类型", "enabled": "已启用", "cron": "Cron", "run_at": "运行时间", "watch": "监视",
              "cwd": "工作目录", "prompt": "提示词", "command": "命令", "reminder": "提醒", "notes": "备注", "event": "事件"}


def _cmd_list(*, as_json: bool = False) -> int:
    from openprogram.runtime.scheduler import service

    tasks = service.list_tasks()
    if as_json:
        emit_json({"tasks": tasks})
        return 0
    if not tasks:
        print(tr("No scheduled tasks.", "没有定时任务。"))
        return 0
    from openprogram.runtime.scheduler import event_sources

    rows = [
        [
            str(t.get("id", "")),
            str(t.get("type", "")),
            tr("yes", "是") if t.get("enabled") else tr("no", "否"),
            tr(f"when {event_sources.told(t['event'])}", f"事件：{event_sources.told(t['event'], True)}") if t.get("event") else str(t.get("cron") or t.get("run_at") or "-"),
            str(t.get("title", "")),
        ]
        for t in tasks
    ]
    print(format_table(["id", tr("type", "类型"), tr("enabled", "已启用"), tr("schedule", "计划"), tr("title", "标题")], rows))
    return 0


def _cmd_show(task_id: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.scheduler import service

    task = service.get_task(task_id)
    if task is None:
        return emit_error(tr(f"Task {task_id!r} not found", f"没有任务 {task_id!r}"), as_json=as_json)
    if as_json:
        emit_json(task)
        return 0

    def show(key: str, value: object) -> None:
        print(terminal.fit(tr(key, _FIELDS_ZH[key]), 10) + tr(f": {value}", f"：{value}"))

    for key in _FIELDS_ZH:
        val = task.get(key)
        if key != "event" and val not in (None, ""):
            show(key, tr(str(val), "是" if val else "否") if isinstance(val, bool) else val)
    if task.get("event"):
        from openprogram.runtime.scheduler import event_sources

        show("event", tr(event_sources.told(task["event"]), event_sources.told(task["event"], True)))
        print(f"{'':10}  " + tr(f"openprogram scheduler events {task_id}  shows what started it",
                                 f"查看是什么启动了它：openprogram scheduler events {task_id}"))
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
        return emit_error(said(exc), as_json=as_json)
    if as_json:
        emit_json(task)
    else:
        print(tr(f"Created task {task.get('id')!r}: {task.get('title')}", f"已创建任务 {task.get('id')!r}：{task.get('title')}"))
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
        return emit_error(said(exc), as_json=as_json, code=2)
    if event:
        patch["event"] = event
    if not patch:
        return emit_error(tr("Pass at least one field to update", "请至少指定一个要更新的字段"), as_json=as_json, code=2)
    try:
        task = service.update_task(task_id, patch)
    except Exception as exc:
        return emit_error(said(exc), as_json=as_json)
    if as_json:
        emit_json(task)
    else:
        print(tr(f"Updated task {task_id!r}.", f"已更新任务 {task_id!r}。"))
    return 0


def _cmd_set_enabled(task_id: str, *, enabled: bool, as_json: bool = False) -> int:
    from openprogram.runtime.scheduler import service

    try:
        task = service.update_task(task_id, {"enabled": enabled})
    except Exception as exc:
        return emit_error(said(exc), as_json=as_json)
    if as_json:
        emit_json(task)
    else:
        print(tr(f"{'Enabled' if enabled else 'Disabled'} task {task_id!r}.", f"已{'启用' if enabled else '禁用'}任务 {task_id!r}。"))
    return 0


def _cmd_remove(task_id: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.scheduler import service

    removed = service.delete_task(task_id, by="cli")
    if not removed:
        return emit_error(tr(f"Task {task_id!r} not found", f"没有任务 {task_id!r}"), as_json=as_json)
    if as_json:
        emit_json({"deleted": True, "id": task_id})
    else:
        print(tr(f"Removed task {task_id!r}.", f"已移除任务 {task_id!r}。"))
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
