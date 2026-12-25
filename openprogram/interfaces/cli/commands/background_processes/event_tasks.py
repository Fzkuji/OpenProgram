"""``openprogram scheduler`` verbs for tasks that start when something happens.

``check``, ``run`` and ``try`` ask the running Worker, which has the
connected services and starts the runs; ``events`` and ``accounts`` read and
write the files.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import sys
from typing import Any

from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table

#: (option, its name in the event, what it says)
_TEXT_OPTIONS = (
    ("--account", "account", "Account to read, by the id that `scheduler accounts` lists"),
    ("--mail-folder", "mail_folder", "Mail folder to look in (default: the inbox)"),
    ("--from", "from", "Only from these senders, separated by commas: boss@corp.com, @corp.com, or part of a name"),
    ("--subject", "subject", "Only with one of these words in the subject"),
    ("--contains", "contains", "Only with one of these words in the text"),
    ("--path", "path", "Folder to look in"),
    ("--pattern", "pattern", "Only files with these names, for example '*.pdf, *.docx'"),
    ("--url", "url", "Web page to look at"),
    ("--repository", "repository", "OWNER/NAME on GitHub, or the address of a GitLab project"),
    ("--events", "events", "What to wait for in a repository: issue, pull_request, comment, release, push, failed_run"),
    ("--branch", "branch", "Only pushes and runs of this branch"),
    ("--channel", "channel", "Chat channel: telegram, wechat, discord, or slack"),
    ("--chat", "chat", "Only messages of this chat, by its id"),
)
_WHAT = {"started": "started", "passed": "no run", "held": "waits", "dropped": "left out", "refused": "not started",
         "failed": "check failed", "gap": "was off", "baseline": "begins"}


def add_event_options(parser: Any) -> None:
    group = parser.add_argument_group("what an event task waits for")
    group.add_argument("--on", dest="event_kind", default=None,
                       choices=["mail", "chat", "calendar", "folder", "page", "repository", "service"],
                       help="What happens: new mail, a chat message, a calendar entry about to begin, a new file, "
                            "a changed web page, a repository event, or a new entry of a connected service")
    for option, name, about in _TEXT_OPTIONS:
        group.add_argument(option, dest=f"event_{name}", default=None, metavar=name.upper(), help=about)
    group.add_argument("--minutes-before", dest="event_minutes_before", type=int, default=None, metavar="N",
                       help="Minutes before a calendar entry begins (default: 10)")
    group.add_argument("--all-day", dest="event_all_day", action="store_true", help="Also all-day calendar entries")
    group.add_argument("--subfolders", dest="event_subfolders", action="store_true", help="Also look in subfolders")
    group.add_argument("--task-files", dest="event_task_files", action="store_true",
                       help="Also start for files that recurring, one-time and webhook tasks save")
    group.add_argument("--service", dest="event_service", default=None, metavar="SERVER/TOOL",
                       help="Connected MCP server and the tool that lists things")
    group.add_argument("--arguments", dest="event_arguments", default=None, metavar="JSON", help="Arguments of the service's tool")
    group.add_argument("--most-runs", dest="event_most_runs", type=int, default=None, metavar="N",
                       help="Most runs in an hour (default: 12)")


def event_of(args: Any) -> dict[str, Any] | None:
    """The event the options describe, or ``None`` without ``--on``. ``ValueError`` names a wrong one."""
    kind = getattr(args, "event_kind", None)
    if not kind:
        return None
    event: dict[str, Any] = {"kind": kind}
    for _option, name, _about in _TEXT_OPTIONS:
        if getattr(args, f"event_{name}", None):
            event[name] = getattr(args, f"event_{name}")
    for name in ("minutes_before", "most_runs"):
        if getattr(args, f"event_{name}", None) is not None:
            event[name] = getattr(args, f"event_{name}")
    for name in ("all_day", "subfolders", "task_files"):
        if getattr(args, f"event_{name}", False):
            event[name] = True
    chosen = getattr(args, "event_service", None)
    if chosen:
        server, _, tool = chosen.partition("/")
        try:
            arguments = json.loads(getattr(args, "event_arguments", None) or "{}")
        except ValueError as exc:
            raise ValueError("--arguments must be a JSON object") from exc
        event["service"] = {"server": server, "tool": tool, "arguments": arguments}
    return event


def _worker(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    from openprogram.interfaces.cli.worker_client import request, require_backend_endpoint

    return request(require_backend_endpoint(), method, path, body)


def _refusal(status: int, answer: Any) -> str:
    said = answer.get("error") if isinstance(answer, dict) else None
    return str(said.get("message") if isinstance(said, dict) else said or f"The Worker answered with HTTP {status}.")


def _when(at: Any) -> str:
    return dt.datetime.fromtimestamp(float(at)).strftime("%Y-%m-%d %H:%M") if at else "-"


def _print_state(state: dict[str, Any]) -> None:
    print(f"last check: {_when(state.get('checked_at'))}   next check: {_when(state.get('next_check'))}   "
          f"runs in the last hour: {state['runs_last_hour']} of {state['most_runs']}   waiting: {state['waiting']}")
    if state.get("error"):
        terminal.say("failed", state["error"][0])
    rows = [[_when(row["at"]), _WHAT.get(row["what"], row["what"]) + (f" x{row['count']}" if row["count"] > 1 else ""),
             "; ".join(filter(None, [row.get("title") or ", ".join(row.get("titles") or []), row["en"]]))]
            for row in state.get("activity") or []]
    print(format_table(["when", "what", "event"], rows) if rows else "Nothing has happened yet.")


def _state(task_id: str, *, as_json: bool) -> int:
    from openprogram.runtime.scheduler import event_tasks, service

    task = service.get_task(task_id)
    if task is None or task.get("type") != "event":
        return emit_error(f"Event task {task_id!r} not found", as_json=as_json, hint="openprogram scheduler list")
    state = event_tasks.view(task)
    if as_json:
        emit_json(state)
    else:
        _print_state(state)
    return 0


def _ask(task_id: str, verb: str, *, as_json: bool) -> int:
    status, answer = _worker("POST", f"/api/scheduler/tasks/{task_id}/{verb}")
    if status != 200 or not isinstance(answer, dict):
        return emit_error(_refusal(status, answer), as_json=as_json)
    if as_json:
        emit_json(answer)
    elif answer.get("busy"):
        print("A check of this task is going on.")
    else:
        started = answer["started_now"]
        print(f"Started a run for {started} event{'' if started == 1 else 's'}." if started else "Nothing new to start a run for.")
        _print_state(answer)
    return 1 if answer.get("error") else 0


def _try(args: Any, *, as_json: bool) -> int:
    try:
        event = event_of(args)
    except ValueError as exc:
        return emit_error(str(exc), as_json=as_json, code=2)
    if event is None:
        return emit_error("Pass --on and what to look at", as_json=as_json, code=2, hint="openprogram scheduler try --help")
    status, answer = _worker("POST", "/api/scheduler/event-sources/try", event)
    if status != 200:
        return emit_error(_refusal(status, answer), as_json=as_json)
    if as_json:
        emit_json(answer)
        return 1 if answer["error"] else 0
    if answer["error"]:
        return emit_error(answer["error"][0])
    if answer["note"][0]:
        print(answer["note"][0])
    for item in answer["items"]:
        print(f"fits:         {item['title']}")
    for row in answer["passed_over"]:
        print(f"does not fit: {row['title']} ({row['en']})")
    return 0


_SECRETS = {"mail": "App password", "calendar": "iCalendar address", "repository": "Access token"}


def _update_account(args: Any, *, as_json: bool) -> int:
    from openprogram.runtime.scheduler.event_sources import SourceError, account_check
    from openprogram.state import event_accounts

    kept = next((row for row in event_accounts.accounts() if row["id"] == args.account_id), None)
    if kept is None:
        return emit_error(f"Account {args.account_id!r} not found", as_json=as_json, hint="openprogram scheduler accounts")
    fields = {"name": args.name or kept["name"], "user": args.user, "host": args.server or kept.get("host"),
              "port": args.port or kept.get("port")}
    try:
        with contextlib.suppress(EOFError):  # nothing on standard input: the kept one stays
            fields["secret"] = terminal.read_secret(f"{_SECRETS[kept['kind']]} (not shown; empty keeps the present one): ")
        account = account_check.update(args.account_id, fields)
    except KeyboardInterrupt:
        return emit_error("Nothing was changed", as_json=as_json)
    except (ValueError, SourceError) as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(account)
    else:
        print(f"Changed account {account['id']!r}: {account['name']}. The tasks that read it keep it.")
    return 0


def _accounts(args: Any, *, as_json: bool) -> int:
    from openprogram.runtime.scheduler.event_sources import SourceError
    from openprogram.state import event_accounts

    verb = getattr(args, "accounts_verb", None) or "list"
    if verb == "list":
        rows = event_accounts.accounts()
        if as_json:
            emit_json({"accounts": rows})
        elif not rows:
            print("No accounts. Add one with: openprogram scheduler accounts add mail --user you@example.com")
        else:
            print(format_table(["id", "kind", "name", "server"],
                               [[row["id"], row["kind"], row["name"], str(row.get("host") or "")] for row in rows]))
        return 0
    if verb == "remove":
        if not event_accounts.remove(args.account_id):
            return emit_error(f"Account {args.account_id!r} not found", as_json=as_json, hint="openprogram scheduler accounts")
        if as_json:
            emit_json({"deleted": True, "id": args.account_id})
        else:
            print(f"Removed account {args.account_id!r}. Tasks that read it fail their checks until they get another one.")
        return 0
    if verb == "update":
        return _update_account(args, as_json=as_json)
    from openprogram.runtime.scheduler.event_sources import account_check

    asked = f"{_SECRETS[args.account_kind]} (not shown): "
    known = event_accounts.mail_provider(args.user or "") if args.account_kind == "mail" else {}
    if known.get("help") and not as_json:
        print(f"Where to get the app password: {known['help']}", file=sys.stderr)
    try:
        secret = terminal.read_secret(asked)
        account = account_check.add({"kind": args.account_kind, "name": args.name, "user": args.user,
                                     "host": args.server, "port": args.port, "secret": secret})
    except (EOFError, KeyboardInterrupt):
        return emit_error("No password, address or token was given", as_json=as_json)
    except (ValueError, SourceError) as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(account)
    else:
        print(f"Added {account['kind']} account {account['id']!r}: {account['name']}")
    return 0


def dispatch(args: Any) -> int | None:
    """Run one of these verbs; ``None`` when it is another one."""
    verb, as_json = getattr(args, "scheduler_verb", None), bool(getattr(args, "json", False))
    if verb == "events":
        return _state(args.task_id, as_json=as_json)
    if verb in ("check", "run"):
        return _ask(args.task_id, verb, as_json=as_json)
    if verb == "try":
        return _try(args, as_json=as_json)
    if verb == "accounts":
        return _accounts(args, as_json=as_json)
    return None


def add_verbs(sub: Any) -> None:
    for verb, about in (("events", "Show what started an event task, and why something did not"),
                        ("check", "Look now for what an event task waits for"),
                        ("run", "Run an event task now with the newest event that fits")):
        parser = sub.add_parser(verb, help=about)
        parser.add_argument("task_id", help="Scheduled task ID")
        parser.add_argument("--json", action="store_true", help="Emit JSON")
    attempt = sub.add_parser("try", help="Show what an event would find now, without making a task")
    add_event_options(attempt)
    attempt.add_argument("--json", action="store_true", help="Emit JSON")
    accounts = sub.add_parser("accounts", help="Mailboxes, calendars and tokens that event tasks read")
    accounts.add_argument("--json", action="store_true", help="Emit JSON")
    verbs = accounts.add_subparsers(dest="accounts_verb", metavar="verb")
    listed = verbs.add_parser("list", help="List the accounts")
    listed.add_argument("--json", action="store_true", help="Emit JSON")
    added = verbs.add_parser("add", help="Add an account; its password, address or token is asked for")
    added.add_argument("account_kind", choices=["mail", "calendar", "repository"], help="What the account is for")
    added.add_argument("--user", default=None, help="Mail address to sign in with")
    added.add_argument("--server", default=None, help="IMAP server, or address of the GitLab server; known for the large providers")
    added.add_argument("--port", type=int, default=None, help="Port of the IMAP server (default: 993)")
    added.add_argument("--name", default=None, help="Name to show")
    added.add_argument("--json", action="store_true", help="Emit JSON")
    changed = verbs.add_parser("update", help="Change an account; its password, address or token is asked for")
    changed.add_argument("account_id", help="Account ID")
    changed.add_argument("--user", default=None, help="Mail address to sign in with")
    changed.add_argument("--server", default=None, help="IMAP server, or address of the GitLab server; known for the large providers")
    changed.add_argument("--port", type=int, default=None, help="Port of the IMAP server (default: 993)")
    changed.add_argument("--name", default=None, help="Name to show")
    changed.add_argument("--json", action="store_true", help="Emit JSON")
    removed = verbs.add_parser("remove", help="Remove an account")
    removed.add_argument("account_id", help="Account ID")
    removed.add_argument("--json", action="store_true", help="Emit JSON")


__all__ = ["add_event_options", "add_verbs", "dispatch", "event_of"]
