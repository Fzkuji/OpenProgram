"""``openprogram redaction`` — the secrets hidden from model providers.

Shows what was hidden, adds values and patterns of the user's own, lets the
model see a value again and takes that back. A value is read from a hidden
prompt or from standard input, never from an argument, which a shell keeps
in its history.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table

_PLACES = {"message": "your message", "reply": "a reply", "tool_result": "a tool result", "instructions": "instructions",
           "tools": "a tool's description", "request": "a request"}


def _when(at: Any) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(at or 0)))


def _amount(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def _hidden_table(rows: list[dict[str, Any]]) -> str:
    return format_table(["ID", "What", "Name", "Found in", "Requests", "Last"], [
        [row["id"], row["label"], row["name"] or "-",
         _PLACES.get(row["place"], row["place"]) + (f" of {row['agent_name']}" if row["agent"] else ""),
         str(row["requests"]), _when(row["last"])] for row in rows])


def _status(as_json: bool) -> int:
    from openprogram.operations import request_redaction

    view = request_redaction.overview()
    if as_json:
        emit_json(view)
        return 0
    summary = view["summary"]
    print("Redact secrets in requests: " + ("on" if view["enabled"] else
          "off (openprogram config set privacy.redact_requests true turns it on)"))
    if view["problem"]:
        print(f"Your own entries and allowed values were not read, so they have no effect: {view['problem']}")
    if summary["values"]:
        different = f", {_amount(summary['different'], 'different value')}" if summary["different"] else ""
        print(f"Last {summary['days']} days: {_amount(summary['values'], 'replacement')} in "
              f"{_amount(summary['requests'], 'request')}{different}")
    else:
        print(f"Last {summary['days']} days: nothing had to be hidden.")
    for row in summary["kinds"]:
        print(f"  {row['amount']:>6}  {row['label']}")
    if view["recent"]:
        print("\nHidden last\n" + _hidden_table(view["recent"]))
    if view["own"]:
        print("\nYour own entries\n" + format_table(["ID", "Name", "Hides"], [
            [row["id"], row["name"] or "-", "nothing: it cannot be decrypted, so remove it and add it again"
             if row["unreadable"] else row.get("pattern") or f"a value of {row.get('length')} characters"]
            for row in view["own"]]))
    if view["allowed"]:
        print("\nValues the model may see\n" + format_table(["ID", "What", "Name", "Where"], [
            [row["id"], row["label"], row["name"] or "-",
             "everywhere" if row["scope"] == "always" else f"project {row['project_name']}"] for row in view["allowed"]]))
    if summary["kept"]:
        print(f"\n{summary['kept']} values are kept encrypted for reasoning only the provider can read, "
              f"{summary['kept_days']} days after their last use. `openprogram redaction forget` removes them.")
    return 0


def _session(session_id: str, as_json: bool) -> int:
    from openprogram.operations import request_redaction

    view = request_redaction.conversation(session_id)
    if as_json:
        emit_json(view)
    elif not view["secrets"]:
        print("Nothing was hidden in this conversation.")
    else:
        print(_hidden_table(view["secrets"]))
    return 0


def _read_value(from_stdin: bool) -> str:
    if from_stdin or not sys.stdin.isatty():
        return sys.stdin.read().rstrip("\r\n")
    import getpass

    return getpass.getpass("Value to hide (not shown): ")


def _add(args: Any) -> int:
    from openprogram.operations import request_redaction

    kind, text = ("pattern", args.pattern) if args.pattern else ("value", _read_value(args.stdin))
    entry = request_redaction.add(args.name, kind, text)
    if args.json:
        emit_json(entry)
    else:
        print(f"Hidden from now on: {entry['name'] or entry['id']} (id {entry['id']})")
    return 0


def _allow(args: Any) -> int:
    from openprogram.operations import request_redaction

    project_id = ""
    if args.project:
        from openprogram.state.store.project.project_store import list_projects

        found = [p for p in list_projects() if args.project in (p.id, p.name)]
        if len(found) != 1:
            return emit_error(f"{'No' if not found else 'More than one'} project {args.project!r}. "
                              "`openprogram projects list` shows the ids.", as_json=args.json)
        project_id = found[0].id
    entry = request_redaction.allow(args.id, "project" if project_id else "always", project_id=project_id)
    if args.json:
        emit_json(entry)
    else:
        where = f"in the project {entry['project_name']}" if project_id else "in every conversation"
        print(f"Model providers get this value {where} from now on. "
              f"`openprogram redaction revoke {entry['id']}` hides it again.")
    return 0


def _check(args: Any) -> int:
    from openprogram.operations import request_redaction

    try:
        text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        return emit_error(f"{args.file} could not be read: {error.strerror or error}", as_json=args.json)
    found = request_redaction.check(text)
    if args.json:
        emit_json(found)
    elif not found:
        print("Nothing in it would be hidden.")
    else:
        print(format_table(["Line", "What", "Name", "Characters"], [
            [str(row["line"]), row["label"], row["name"] or "-", str(row["length"])] for row in found]))
    return 0


def cmd_redaction(args: Any) -> int:
    from openprogram.operations import request_redaction

    verb = getattr(args, "redaction_verb", None) or "status"
    as_json = bool(getattr(args, "json", False))
    try:
        if verb == "status":
            session = getattr(args, "session", None)
            return _session(session, as_json) if session else _status(as_json)
        if verb == "add":
            return _add(args)
        if verb == "allow":
            return _allow(args)
        if verb == "check":
            return _check(args)
        if verb == "forget":
            count = request_redaction.forget_kept()
            print(f"Removed {count} kept value{'s' if count != 1 else ''}.")
            return 0
        if verb == "remove":
            request_redaction.remove(args.id)
            print("Removed. This entry hides nothing any more.")
            return 0
        request_redaction.revoke(args.id)
        print("Hidden again.")
        return 0
    except (request_redaction.NotAccepted, request_redaction.NotFound, request_redaction.NotStored) as error:
        return emit_error(str(error), as_json=as_json)
    except KeyboardInterrupt:
        print()
        return 130
