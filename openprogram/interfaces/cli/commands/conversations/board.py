"""``openprogram board``: the board of a project in the terminal.

It asks the running OpenProgram. Without one the board can still be read and
its tasks be changed; starting, stopping and accepting work need it.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

from openprogram.host._platform.language import read, said, tr
from openprogram.interfaces.cli import worker_client
from openprogram.interfaces.cli.commands._output import emit_error, emit_json

_HEADINGS = {"attention": ("Needs you", "需要你处理"), "working": ("Working", "进行中"), "todo": ("To do", "待办"),
             "done": ("Done", "已完成")}
STATE_WORDS = {
    "ready": ("ready", "可以开始"), "waiting": ("waits", "等待中"), "queued": ("queued", "排队中"),
    "split": ("in parts", "已拆分"), "sent_back": ("sent back", "已退回"), "starting": ("starting", "正在启动"),
    "working": ("working", "进行中"), "claimed": ("claimed", "已领取"), "needs_input": ("asks you", "向你提问"),
    "review": ("to review", "待验收"), "failed": ("failed", "失败"), "stopped": ("stopped", "已停止"),
    "interrupted": ("interrupted", "已中断"), "budget": ("cost limit", "已达费用上限"), "not_started": ("not started", "未能启动"),
    "conversation_deleted": ("conversation deleted", "对话已删除"), "blocked": ("blocked", "受阻"), "done": ("done", "已完成"),
    "removed": ("removed", "已移除"),
}
_MARKS = {"attention": "needs_input", "working": "working", "todo": "idle", "done": "done"}


class _Refused(Exception):
    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


def _project_id(named: str | None, *, register: bool) -> str:
    """The project asked for by id, name or folder; without one, that of the current folder."""
    from openprogram.state.store.project import project_store

    projects = project_store.list_projects()
    if named:
        folder = os.path.realpath(os.path.expanduser(named))
        found = [p for p in projects if p.id == named] or [
            p for p in projects if p.name.casefold() == named.casefold() or (p.path and os.path.realpath(p.path) == folder)]
        if len(found) == 1:
            return found[0].id
        raise _Refused(tr(f"More than one project is called {named!r}; use its id (openprogram projects list).",
                          f"有多个项目名为 {named!r}；请使用项目 ID（openprogram projects list）。") if found
                       else tr(f"There is no project {named!r}.", f"没有项目 {named!r}。"))
    here = Path.cwd().resolve()
    if here == Path.home().resolve():
        return project_store.get_default_project().id
    around = [p for p in projects if p.path and not p.is_default and project_store.folder_is_here(p)
              and here.is_relative_to(Path(p.path).expanduser().resolve())]
    if around:
        return max(around, key=lambda p: len(p.path)).id
    if register and (made := project_store.working_directory_project(here)):
        return made
    raise _Refused(tr(f"{here} is not a project yet; add a task to make it one, or name a project with --project.",
                      f"{here} 还不是项目；添加一个任务即可使它成为项目，或用 --project 指定项目。"))


def _endpoint() -> Any | None:
    from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint

    try:
        return resolve_backend_endpoint()
    except OwnerAuthError:
        return None


def _ask(method: str, project_id: str, rest: str = "", body: dict | None = None) -> dict[str, Any] | None:
    """The running OpenProgram's answer, or None when there is none."""
    from openprogram.interfaces.cli.worker_client import request

    endpoint = _endpoint()
    if endpoint is None:
        return None
    status, payload = request(endpoint, method, f"/api/projects/{quote(project_id, safe='')}/board{rest}", body,
                              exit_if_unreachable=False, timeout=600.0)
    if status == 0:
        if body is not None and request(endpoint, "GET", f"/api/projects/{quote(project_id, safe='')}/board", None,
                                        exit_if_unreachable=False, timeout=20.0)[0]:
            # It runs and may still carry the change out: doing it here too would do it twice.
            raise _Refused(tr("OpenProgram did not answer in time. Look at the board before you try again.",
                              "OpenProgram 没有及时响应。请先查看看板，再决定是否重试。"), "unanswered")
        return None
    if status >= 400 or not isinstance(payload, dict):
        fields = payload if isinstance(payload, dict) else {}
        raise _Refused(tr(str(fields.get("error") or fields.get("detail") or f"HTTP {status}"),
                          worker_client.problem(fields, f"HTTP {status}")), str(fields.get("code") or ""))
    return payload


def _act(project_id: str, action: str, **args: Any) -> dict[str, Any]:
    from openprogram.programs.tools.planning.work_board import service
    from openprogram.programs.tools.planning.work_board.tasks import BoardError

    body = {name: value for name, value in args.items() if value is not None}
    answer = _ask("POST", project_id, f"/{action}", body)
    if answer is not None:
        return answer
    if action in service.WORK:
        raise _Refused(tr("OpenProgram is not running.", "OpenProgram 未运行。"), "not_running")
    try:
        return service.act(project_id, action, body, worker=False)
    except BoardError as exc:
        raise _Refused(said(exc), exc.code) from exc


def _view(project_id: str) -> dict[str, Any]:
    from openprogram.programs.tools.planning.work_board import service

    found = _ask("GET", project_id)
    return {**found, "live": True} if found is not None else {**service.view(project_id, live=False), "live": False}


def _task_id(project_id: str, typed: str) -> str:
    """The full id for the short one the board prints."""
    ids = [row["id"] for row in _view(project_id)["items"]]
    alike = [known for known in ids if known == typed or known.startswith(typed) or known.removeprefix("wi_").startswith(typed)]
    if len(alike) != 1:
        raise _Refused(tr(f"There is no task {typed!r} on this board.", f"看板上没有任务 {typed!r}。") if not alike
                       else tr(f"{typed!r} names more than one task.", f"{typed!r} 匹配多个任务。"))
    return alike[0]


def _clean(value: Any, *, lines: bool = False) -> str:
    """Text an agent wrote, without the control characters that could rewrite what the terminal shows."""
    kept = "".join(c if c.isprintable() or (lines and c in "\n\t") else " " for c in str(value or ""))
    return kept if lines else " ".join(kept.split())


def _printable(row: dict[str, Any]) -> dict[str, Any]:
    changes = row["changes"] or {}
    return {**row, "title": _clean(row["title"]), "agent": _clean(row["agent"]), "agent_name": _clean(row["agent_name"]),
            "description": _clean(row["description"], lines=True), "result": _clean(row["result"], lines=True),
            "problem_text": _clean(read(row, "problem_text"), lines=True),
            "changes": {**changes, "names": [_clean(name) for name in changes.get("names", [])]} if changes else None}


def short_id(task_id: str) -> str:
    return task_id.removeprefix("wi_")[:6]


def _money(amount: float) -> str:
    return f"${amount:.2f}"


def _state_words(state: str) -> str:
    return tr(*STATE_WORDS.get(state, (state, state)))


def _print(view: dict[str, Any], *, everything: bool = False) -> None:
    from openprogram.interfaces.cli import terminal

    pen, limits = terminal.style(), view["limits"]
    view = {**view, "items": [_printable(row) for row in view["items"]]}
    print(pen.bold(view["project"]["name"]))
    spent, limit = _money(view["spent_usd"]), _money(limits["budget_usd"]) if limits["budget_usd"] else ""
    facts = [tr(f"{view['running']} of {limits['max_parallel']} running",
                f"{view['running']} 个正在运行（最多 {limits['max_parallel']} 个）"),
             tr(f"{spent} spent" + (f" of {limit}" if limit else ""), f"已用 {spent}" + (f"（上限 {limit}）" if limit else ""))]
    if limits["auto_start"]:
        facts.append(tr("ready tasks start by themselves", "自动启动可以开始的任务"))
    if view["coordinator"]:
        facts.append(tr("an agent coordinates", "由 Agent 协调"))
    print("  " + pen.plain(" · ".join(facts)))
    if view["held"] == "budget":
        terminal.say("needs_input", tr("The cost limit is reached; nothing more starts.", "已达到费用上限，不再启动任务。"),
                     hint=tr("openprogram board settings --budget <amount>", "openprogram board settings --budget <金额>"))
    if not view["live"]:
        print(tr("  OpenProgram is not running; this is the last known state.", "  OpenProgram 未运行；这里是最后已知的状态。"))
    rows = view["items"]
    titles = {row["id"]: row["title"] for row in rows}
    if not any(row["state"] != "removed" for row in rows):
        print(tr("\n  No tasks yet.", "\n  还没有任务。"))
        print(tr('  openprogram board add "<title>"        add one', '  openprogram board add "<标题>"         添加任务'))
        print(tr('  openprogram board plan "<goal>"        let an agent split a goal into tasks',
                 '  openprogram board plan "<目标>"        让 Agent 把目标拆分成任务'))
    groups = {**_HEADINGS, **({"removed": ("Removed", "已移除")} if everything else {})}
    for group, heading in groups.items():
        found = [row for row in rows if row["group"] == group]
        if not found:
            continue
        shown = found if everything or group != "done" else found[-10:]
        print(f"\n{pen.bold(tr(*heading))} ({len(found)})")
        for row in shown:
            notes = [] if row["state"] in ("ready", "done", "removed") else [_state_words(row["state"])]
            if row["waiting_for"]:
                notes = [tr("waits for ", "等待 ") + tr(", ", "、").join(titles.get(dep, dep) for dep in row["waiting_for"])]
            if row["parts"]:
                notes.append(tr(f"{row['parts']['done']} of {row['parts']['total']} parts done",
                                f"{row['parts']['total']} 个部分中已完成 {row['parts']['done']} 个"))
            if row["agent_name"] or row["agent"]:
                notes.append(str(row["agent_name"] or row["agent"]))
            if row["changes"] and row["changes"].get("files"):
                notes.append(tr(f"{row['changes']['files']} files changed", f"改动 {row['changes']['files']} 个文件"))
            if row["cost_usd"]:
                notes.append(_money(row["cost_usd"]))
            indent = "    " if row["parent_id"] in titles else "  "
            print(f"{indent}{pen.mark(_MARKS.get(group, 'idle'))} {short_id(row['id'])}  {row['title']}"
                  + (tr(f"  ({'; '.join(notes)})", f"（{'；'.join(notes)}）") if notes else ""))
            if row["problem_text"]:
                print(f"{indent}          {' '.join(row['problem_text'].split())[:160]}")
        if len(shown) < len(found):
            print(tr(f"    {pen.ellipsis} and {len(found) - len(shown)} earlier (--all)",
                     f"    {pen.ellipsis} 还有 {len(found) - len(shown)} 个更早的任务（--all）"))


def _print_task(row: dict[str, Any], titles: dict[str, str]) -> None:
    from openprogram.interfaces.cli import terminal

    pen = terminal.style()
    print(pen.bold(row["title"]))
    print(pen.plain(f"  {short_id(row['id'])} · {_state_words(row['state'])}"
                    + (f" · {_money(row['cost_usd'])}" if row["cost_usd"] else "")))
    for label, value in (
        ("Agent", row["agent_name"] or row["agent"]),
        (tr("Waits for", "等待"), tr(", ", "、").join(titles.get(d, d) for d in row["waiting_for"])),
        (tr("Part of", "所属任务"), titles.get(row["parent_id"] or "", "")), (tr("Conversation", "对话"), row["session_id"]),
        (tr("Problem", "问题"), row["problem_text"]),
    ):
        if value:
            print(tr(f"  {label}: {value}", f"  {label}：{value}"))
    changes = row["changes"] or {}
    if changes.get("files"):
        print(tr(f"  Changes: {changes['files']} files on {changes.get('branch') or 'its branch'} ({changes.get('worktree_status')})",
                 f"  改动：{changes.get('branch') or '它的分支'} 上的 {changes['files']} 个文件（{changes.get('worktree_status')}）"))
        for name in changes.get("names", [])[:20]:
            print(f"    {name}")
    if row["description"]:
        print(f"\n{row['description']}")
    if row["result"]:
        print(f"\n{pen.bold(tr('Result', '结果'))}\n{row['result']}")


def _said(action: str, title: str, answer: dict[str, Any], row: dict[str, Any] | None) -> tuple[str, str]:
    """What the command line says after a change, and the state of the task it is about."""
    if row and action in ("start", "continue", "send_back") and row["state"] in ("not_started", "failed"):
        return "failed", tr(f"{title} did not start: {row['problem_text']}", f"{title} 未能启动：{row['problem_text']}")
    if row and action == "start" and row["state"] == "queued":
        return "done", tr(f"{title} is queued; it starts when a place is free.", f"{title} 正在排队，有空位时启动。")
    words = {"add": ("Added", "已添加"), "edit": ("Changed", "已更改"), "move": ("Moved", "已移动"), "split": ("Split", "已拆分"),
             "start": ("Started", "已启动"), "stop": ("Stopped", "已停止"), "accept": ("Accepted", "已验收"),
             "send_back": ("Sent back", "已退回"), "continue": ("Goes on:", "继续进行："),
             "complete": ("Marked as done:", "已标记为已完成："), "reopen": ("Reopened", "已重新打开"),
             "remove": ("Removed", "已移除"), "restore": ("Restored", "已恢复"), "delete": ("Deleted", "已删除")}
    return "done", f"{tr(*words.get(action, (action, action)))} {title}".strip()


def dispatch_board(args: Any, parser: Any) -> int:
    as_json = bool(getattr(args, "json", False))
    verb = getattr(args, "board_verb", None) or "show"
    try:
        return _run(verb, args, as_json)
    except _Refused as exc:
        return emit_error(str(exc), as_json=as_json, hint="openprogram restart" if exc.code == "not_running" else "")
    except ValueError as exc:
        return emit_error(said(exc), as_json=as_json)


def _amount(typed: str) -> float:
    try:
        amount = float(typed.strip().removeprefix("$"))
    except ValueError:
        amount = 0.0
    if not 0.01 <= amount < 1_000_000:
        raise _Refused(tr(f"--budget is an amount in US dollars such as 5 or 2.50, or none; it was {typed!r}.",
                          f"--budget 是美元金额，例如 5 或 2.50，或 none；给出的是 {typed!r}。"))
    return amount


def _run(verb: str, args: Any, as_json: bool) -> int:
    from openprogram.interfaces.cli import terminal

    project_id = _project_id(getattr(args, "project", None), register=verb in ("add", "plan"))
    if verb == "show":
        view = _view(project_id)
        if getattr(args, "task", None):
            task_id = _task_id(project_id, args.task)
            row = next(row for row in view["items"] if row["id"] == task_id)
            if as_json:
                emit_json(row)
            else:
                _print_task(_printable(row), {known["id"]: _clean(known["title"]) for known in view["items"]})
            return 0
        if as_json:
            emit_json(view)
        else:
            _print(view, everything=getattr(args, "all", False))
        return 0
    if verb == "settings":
        given = {
            "max_parallel": args.parallel, "auto_start": None if args.auto_start is None else args.auto_start == "on",
            "agent_accepts": None if args.agent_accepts is None else args.agent_accepts == "on",
        }
        body = {name: value for name, value in given.items() if value is not None}
        if args.budget is not None:
            # 0 is no limit for the board; ``None`` would not be sent.
            body["budget_usd"] = 0 if args.budget in ("none", "off") else _amount(args.budget)
        if body:
            _act(project_id, "settings", **body)
        limits = _view(project_id)["limits"]
        if as_json:
            emit_json(limits)
        else:
            on, off = tr("on", "开"), tr("off", "关")
            for label, value in (
                (tr("Tasks at the same time:", "同时运行的任务数："), limits["max_parallel"]),
                (tr("Cost limit:", "费用上限："), _money(limits["budget_usd"]) if limits["budget_usd"] else tr("none", "不限")),
                (tr("Ready tasks start themselves:", "自动启动可以开始的任务："), on if limits["auto_start"] else off),
                (tr("The coordinator accepts:", "由协调 Agent 验收结果："), on if limits["agent_accepts"] else off),
            ):
                print(f"{terminal.fit(label, 29)} {value}")
        return 0
    action, body = verb.replace("-", "_"), {}
    if verb == "add":
        body = {"title": args.title, "description": args.details, "agent": args.agent,
                "depends_on": [_task_id(project_id, dep) for dep in args.after or []] or None,
                "parent_id": _task_id(project_id, args.part_of) if args.part_of else None,
                "worktree": False if args.in_project_folder else None}
    elif verb == "plan":
        body = {"goal": args.goal, "agent": args.agent}
    elif verb == "start" and args.ready:
        action = "start_ready"
    elif verb == "stop" and args.all:
        action = "stop_all"
    elif not args.task:
        raise _Refused(tr("Name a task (openprogram board shows them).", "请指定一个任务（openprogram board 会列出任务）。"))
    else:
        body = {"item_id": _task_id(project_id, args.task)}
        if verb == "edit":
            body.update(title=args.title, description=args.details, agent=args.agent, worktree=(
                None if args.worktree is None else args.worktree == "on"),
                depends_on=None if args.after is None else [_task_id(project_id, dep) for dep in args.after if dep])
        elif verb == "move":
            body["before_id"] = _task_id(project_id, args.before) if args.before else None
        elif verb == "split":
            body["parts"] = args.parts
        elif verb == "accept":
            body["merge"] = False if args.no_merge else None
        elif verb == "send-back":
            body["note"] = " ".join(args.note)
        elif verb == "done":
            action, body["note"] = "complete", args.note
    before = {row["id"]: _printable(row) for row in _view(project_id)["items"]} if verb == "delete" else {}
    answer = _act(project_id, action, **body)
    if as_json:
        emit_json(answer)
        return 0
    if action == "start_ready":
        terminal.say("done", tr("The ready tasks are started.", "已启动可以开始的任务。"))
    elif action == "stop_all":
        terminal.say("done", tr("Everything on the board is stopped.", "看板上的工作已全部停止。"))
    elif action == "plan":
        terminal.say("done", tr("An agent splits the goal into tasks.", "Agent 正在把目标拆分成任务。"), hint=f"openprogram --resume {answer['session_id']}")
    else:
        rows = before or {row["id"]: _printable(row) for row in _view(project_id)["items"]}
        row = rows.get(answer.get("item_id") or "")
        state, told = _said(action, row["title"] if row else "", answer, row)
        if state == "failed":
            return emit_error(told)
        terminal.say("done", told + (f" ({short_id(row['id'])})" if row else ""),
                     hint=f"openprogram board restore {short_id(row['id'])}" if row and action == "remove" else "")
    return 0
