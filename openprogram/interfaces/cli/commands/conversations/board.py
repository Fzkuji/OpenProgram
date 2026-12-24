"""``openprogram board``: the board of a project in the terminal.

It asks the running OpenProgram. Without one the board can still be read and
its tasks be changed; starting, stopping and accepting work need it.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

from openprogram.interfaces.cli.commands._output import emit_error, emit_json

_HEADINGS = (("attention", "Needs you"), ("working", "Working"), ("todo", "To do"), ("done", "Done"))
STATE_WORDS = {
    "ready": "ready", "waiting": "waits", "queued": "queued", "split": "in parts", "sent_back": "sent back",
    "starting": "starting", "working": "working", "claimed": "claimed", "needs_input": "asks you",
    "review": "to review", "failed": "failed", "stopped": "stopped", "interrupted": "interrupted",
    "budget": "cost limit", "not_started": "not started", "conversation_deleted": "conversation deleted",
    "blocked": "blocked", "done": "done", "removed": "removed",
}
_MARKS = {"attention": "needs_input", "working": "working", "todo": "idle", "done": "done"}
_NOT_RUNNING = "OpenProgram is not running."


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
        raise _Refused(f"More than one project is called {named!r}; use its id (openprogram projects list)." if found
                       else f"There is no project {named!r}.")
    here = Path.cwd().resolve()
    if here == Path.home().resolve():
        return project_store.get_default_project().id
    around = [p for p in projects if p.path and not p.is_default and project_store.folder_is_here(p)
              and here.is_relative_to(Path(p.path).expanduser().resolve())]
    if around:
        return max(around, key=lambda p: len(p.path)).id
    if register and (made := project_store.working_directory_project(here)):
        return made
    raise _Refused(f"{here} is not a project yet; add a task to make it one, or name a project with --project.")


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
            raise _Refused("OpenProgram did not answer in time. Look at the board before you try again.", "unanswered")
        return None
    if status >= 400 or not isinstance(payload, dict):
        fields = payload if isinstance(payload, dict) else {}
        raise _Refused(str(fields.get("error") or fields.get("detail") or f"HTTP {status}"), str(fields.get("code") or ""))
    return payload


def _act(project_id: str, action: str, **args: Any) -> dict[str, Any]:
    from openprogram.programs.tools.planning.work_board import service
    from openprogram.programs.tools.planning.work_board.tasks import BoardError

    body = {name: value for name, value in args.items() if value is not None}
    answer = _ask("POST", project_id, f"/{action}", body)
    if answer is not None:
        return answer
    if action in service.WORK:
        raise _Refused(_NOT_RUNNING, "not_running")
    try:
        return service.act(project_id, action, body, worker=False)
    except BoardError as exc:
        raise _Refused(str(exc), exc.code) from exc


def _view(project_id: str) -> dict[str, Any]:
    from openprogram.programs.tools.planning.work_board import service

    found = _ask("GET", project_id)
    return {**found, "live": True} if found is not None else {**service.view(project_id, live=False), "live": False}


def _task_id(project_id: str, typed: str) -> str:
    """The full id for the short one the board prints."""
    ids = [row["id"] for row in _view(project_id)["items"]]
    alike = [known for known in ids if known == typed or known.startswith(typed) or known.removeprefix("wi_").startswith(typed)]
    if len(alike) != 1:
        raise _Refused(f"There is no task {typed!r} on this board." if not alike else f"{typed!r} names more than one task.")
    return alike[0]


def _clean(value: Any, *, lines: bool = False) -> str:
    """Text an agent wrote, without the control characters that could rewrite what the terminal shows."""
    kept = "".join(c if c.isprintable() or (lines and c in "\n\t") else " " for c in str(value or ""))
    return kept if lines else " ".join(kept.split())


def _printable(row: dict[str, Any]) -> dict[str, Any]:
    changes = row["changes"] or {}
    return {**row, "title": _clean(row["title"]), "agent": _clean(row["agent"]), "agent_name": _clean(row["agent_name"]),
            "description": _clean(row["description"], lines=True), "result": _clean(row["result"], lines=True),
            "problem_text": _clean(row["problem_text"], lines=True),
            "changes": {**changes, "names": [_clean(name) for name in changes.get("names", [])]} if changes else None}


def short_id(task_id: str) -> str:
    return task_id.removeprefix("wi_")[:6]


def _money(amount: float) -> str:
    return f"${amount:.2f}"


def _print(view: dict[str, Any], *, everything: bool = False) -> None:
    from openprogram.interfaces.cli import terminal

    pen, limits = terminal.style(), view["limits"]
    view = {**view, "items": [_printable(row) for row in view["items"]]}
    print(pen.bold(view["project"]["name"]))
    facts = [f"{view['running']} of {limits['max_parallel']} running", f"{_money(view['spent_usd'])} spent"
             + (f" of {_money(limits['budget_usd'])}" if limits["budget_usd"] else "")]
    if limits["auto_start"]:
        facts.append("ready tasks start by themselves")
    if view["coordinator"]:
        facts.append("an agent coordinates")
    print("  " + pen.plain(" · ".join(facts)))
    if view["held"] == "budget":
        terminal.say("needs_input", "The cost limit is reached; nothing more starts.", hint="openprogram board settings --budget <amount>")
    if not view["live"]:
        print("  OpenProgram is not running; this is the last known state.")
    rows = view["items"]
    titles = {row["id"]: row["title"] for row in rows}
    if not any(row["state"] != "removed" for row in rows):
        print("\n  No tasks yet.")
        print('  openprogram board add "<title>"        add one')
        print('  openprogram board plan "<goal>"        let an agent split a goal into tasks')
    groups = [*_HEADINGS, *((("removed", "Removed"),) if everything else ())]
    for group, heading in groups:
        found = [row for row in rows if row["group"] == group]
        if not found:
            continue
        shown = found if everything or group != "done" else found[-10:]
        print(f"\n{pen.bold(heading)} ({len(found)})")
        for row in shown:
            notes = [] if row["state"] in ("ready", "done", "removed") else [STATE_WORDS.get(row["state"], row["state"])]
            if row["waiting_for"]:
                notes = ["waits for " + ", ".join(titles.get(dep, dep) for dep in row["waiting_for"])]
            if row["parts"]:
                notes.append(f"{row['parts']['done']} of {row['parts']['total']} parts done")
            if row["agent_name"] or row["agent"]:
                notes.append(str(row["agent_name"] or row["agent"]))
            if row["changes"] and row["changes"].get("files"):
                notes.append(f"{row['changes']['files']} files changed")
            if row["cost_usd"]:
                notes.append(_money(row["cost_usd"]))
            indent = "    " if row["parent_id"] in titles else "  "
            print(f"{indent}{pen.mark(_MARKS.get(group, 'idle'))} {short_id(row['id'])}  {row['title']}"
                  + (f"  ({'; '.join(notes)})" if notes else ""))
            if row["problem_text"]:
                print(f"{indent}          {' '.join(row['problem_text'].split())[:160]}")
        if len(shown) < len(found):
            print(f"    {pen.ellipsis} and {len(found) - len(shown)} earlier (--all)")


def _print_task(row: dict[str, Any], titles: dict[str, str]) -> None:
    from openprogram.interfaces.cli import terminal

    pen = terminal.style()
    print(pen.bold(row["title"]))
    print(pen.plain(f"  {short_id(row['id'])} · {STATE_WORDS.get(row['state'], row['state'])}"
                    + (f" · {_money(row['cost_usd'])}" if row["cost_usd"] else "")))
    for label, value in (
        ("Agent", row["agent_name"] or row["agent"]), ("Waits for", ", ".join(titles.get(d, d) for d in row["waiting_for"])),
        ("Part of", titles.get(row["parent_id"] or "", "")), ("Conversation", row["session_id"]),
        ("Problem", row["problem_text"]),
    ):
        if value:
            print(f"  {label}: {value}")
    changes = row["changes"] or {}
    if changes.get("files"):
        print(f"  Changes: {changes['files']} files on {changes.get('branch') or 'its branch'} ({changes.get('worktree_status')})")
        for name in changes.get("names", [])[:20]:
            print(f"    {name}")
    if row["description"]:
        print(f"\n{row['description']}")
    if row["result"]:
        print(f"\n{pen.bold('Result')}\n{row['result']}")


def _said(action: str, title: str, answer: dict[str, Any], row: dict[str, Any] | None) -> tuple[str, str]:
    """What the command line says after a change, and the state of the task it is about."""
    if row and action in ("start", "continue", "send_back") and row["state"] in ("not_started", "failed"):
        return "failed", f"{title} did not start: {row['problem_text']}"
    if row and action == "start" and row["state"] == "queued":
        return "done", f"{title} is queued; it starts when a place is free."
    words = {"add": "Added", "edit": "Changed", "move": "Moved", "split": "Split", "start": "Started", "stop": "Stopped",
             "accept": "Accepted", "send_back": "Sent back", "continue": "Goes on:", "complete": "Marked as done:",
             "reopen": "Reopened", "remove": "Removed", "restore": "Restored", "delete": "Deleted"}
    return "done", f"{words.get(action, action)} {title}".strip()


def dispatch_board(args: Any, parser: Any) -> int:
    as_json = bool(getattr(args, "json", False))
    verb = getattr(args, "board_verb", None) or "show"
    try:
        return _run(verb, args, as_json)
    except _Refused as exc:
        return emit_error(str(exc), as_json=as_json, hint="openprogram restart" if exc.code == "not_running" else "")
    except ValueError as exc:
        return emit_error(str(exc), as_json=as_json)


def _amount(typed: str) -> float:
    try:
        amount = float(typed.strip().removeprefix("$"))
    except ValueError:
        amount = 0.0
    if not 0.01 <= amount < 1_000_000:
        raise _Refused(f"--budget is an amount in US dollars such as 5 or 2.50, or none; it was {typed!r}.")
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
            print(f"Tasks at the same time:       {limits['max_parallel']}")
            print(f"Cost limit:                   {_money(limits['budget_usd']) if limits['budget_usd'] else 'none'}")
            print(f"Ready tasks start themselves: {'on' if limits['auto_start'] else 'off'}")
            print(f"The coordinator accepts:      {'on' if limits['agent_accepts'] else 'off'}")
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
        raise _Refused("Name a task (openprogram board shows them).")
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
        terminal.say("done", "The ready tasks are started.")
    elif action == "stop_all":
        terminal.say("done", "Everything on the board is stopped.")
    elif action == "plan":
        terminal.say("done", "An agent splits the goal into tasks.", hint=f"openprogram --resume {answer['session_id']}")
    else:
        rows = before or {row["id"]: _printable(row) for row in _view(project_id)["items"]}
        row = rows.get(answer.get("item_id") or "")
        state, said = _said(action, row["title"] if row else "", answer, row)
        if state == "failed":
            return emit_error(said)
        terminal.say("done", said + (f" ({short_id(row['id'])})" if row else ""),
                     hint=f"openprogram board restore {short_id(row['id'])}" if row and action == "remove" else "")
    return 0
