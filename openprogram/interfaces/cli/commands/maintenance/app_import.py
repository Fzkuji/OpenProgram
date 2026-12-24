"""``openprogram import`` — bring over the setup of other agents on this computer.

Lists what Claude Code, Claude Desktop, Codex, Cursor, Antigravity and Hermes
have, and what the folders of projects hold for them, asks, and copies what is
not here yet. ``--show`` prints one item, ``--history`` the imports made and
``--undo`` takes one back. A running worker does the copying, so new MCP
servers start at once; without one the files are written directly.
Conversations have their own command, ``openprogram sessions import``.
"""
from __future__ import annotations

import sys
import time
from typing import Any

from openprogram.interfaces.cli.commands._output import emit_error, emit_json

_KINDS = {
    "mcp": "MCP servers", "skill": "Skills", "command": "Commands", "plugin": "Plugins", "hook": "Hooks",
    "instructions": "Instructions", "rule_file": "Rule files", "memory": "Memories", "setting": "Settings",
}
_SETTINGS = {
    "output_style": "Output style: {}", "active_output_style": "Use the output style {}",
    "vim_mode": "Vim mode in the message box", "permission_deny": "Commands and tools never allowed",
    "permission_ask": "Commands and tools to ask about", "permission_allow": "Commands and tools allowed without asking",
    "permission_mode": "Default permission mode: {}", "model": "New conversations start on {}",
}
_STATES = {"new": "new", "present": "here", "taken": "differs", "update": "update"}
_LEFT_OUT = {
    "hook_kind": "hooks for events or of types OpenProgram does not have",
    "plugin": "plugins with nothing OpenProgram can use",
    "rule": "permission rules without a counterpart here",
}
_UNDONE = {"undone": "taken back", "kept": "changed here since, and kept", "gone": "no longer here"}
#: Copying and starting to index many memories takes a while on a slow disk.
_TIMEOUT = 600.0


def _note(note: dict[str, Any]) -> str:
    return {
        "renamed": "another one has this name here; added as {name}",
        "own_name": "OpenProgram uses this name itself; added as {name}",
        "same_name": "another one in this list has this name; added as {name}",
        "edited": "the copy here was edited; an update replaces it",
        "removed_here": "imported before and removed here",
        "plugin_taken": "another plugin of this name is installed; uninstall it first",
        "rule_files": "applies to the files it names",
        "rule_described": "read when its description fits the task",
        "replaces": "replaces the present value {value}",
        "cwd": "was started in {folder}, which has no meaning here; it starts in OpenProgram's own folder",
        "off": "switched off there, and here",
        "sign_in": "if it asks for a sign-in, sign in on the MCP page",
        "extension": "runs from Claude Desktop's own folder, and stops working when the extension is removed there",
        "size": "AGENTS.md grows to {kilobytes} KB; {limit} KB of all instructions reach the model",
        "rules": "{shown}",
    }.get(note["code"], "").format(**note, shown=_rules(note))


def _rules(note: dict[str, Any]) -> str:
    if note["code"] != "rules":
        return ""
    left = f"; {note['left_out']} without a counterpart here are not copied" if note["left_out"] else ""
    return ", ".join(note["rules"]) + left


def _title(item: dict[str, Any]) -> str:
    if item["kind"] == "setting":
        return _SETTINGS.get(item["detail"], "{}").format(item["name"])
    if item["kind"] == "memory":
        return f"{item['name']} ({item['detail']})"
    return f"{item['name']}  {item['detail']}".rstrip()


def _print(items: list[dict[str, Any]], chosen: set[str]) -> None:
    group = ()
    for item in items:
        if (item["app"], item["folder"], item["kind"]) != group:
            group = (item["app"], item["folder"], item["kind"])
            place = f" · {item['folder']}" if item["folder"] else ""
            print(f"\n{item['app_label']}{place} · {_KINDS[item['kind']]}")
        mark = "*" if item["id"] in chosen else " "
        print(f" {mark} [{_STATES[item['state']]:>7}] {_title(item)[:110]}")
        print(f"             {item['id']}")
        if item["secrets"]:
            print(f"             secrets: {', '.join(item['secrets'])}")
        if item["missing"]:
            print(f"             no value here: {', '.join(item['missing'])}")
        if item["same_as"]:
            print(f"             the same as in {item['same_as']}")
        for note in _notes(item):
            print(f"             {note}")


def _notes(item: dict[str, Any]) -> list[str]:
    notes = list(filter(None, map(_note, item["notes"])))
    if item["state"] == "present" or item["kind"] == "plugin":
        # A plugin's parts have no note each, and what is here already has none.
        notes += [f"{name['from']} is {name['to']} here" for name in item["renamed"]]
    return notes


def _worker():
    """How to ask the running worker, else None."""
    from openprogram.interfaces.cli.commands.conversations.sessions import _try_worker_endpoint, _worker_http

    endpoint = _try_worker_endpoint()
    if endpoint is None:
        return None

    def ask(method: str, body: dict[str, Any] | None = None, part: str = "") -> dict[str, Any]:
        code, payload = _worker_http(endpoint, method, f"/api/app-import{part}", body, timeout=_TIMEOUT)
        if code != 200 or not isinstance(payload, dict):
            said = payload.get("error") if isinstance(payload, dict) else ""
            raise RuntimeError(said or f"the worker answered {code}")
        return payload
    return ask


def _show(ident: str, ask: Any, as_json: bool) -> int:
    from openprogram.operations import app_import

    try:
        item = ask("POST", {"id": ident}, "/preview") if ask else app_import.preview(ident)
    except (LookupError, RuntimeError):
        return emit_error(f"not found: {ident}", as_json=as_json, code=2,
                          hint="openprogram import --list shows the ids")
    if as_json:
        emit_json(item)
        return 0
    print(f"{_title(item)}\n{item['source']}")
    for note in _notes(item):
        print(f"  {note}")
    for part in item["parts"]:
        print(f"\n--- {part['name']}")
        print(f"({part['bytes']} bytes, not text)" if "bytes" in part else part["diff"] or part["text"])
        if part["cut"]:
            print("(shortened)")
    if item["more"]:
        print(f"\n{item['more']} more files")
    return 0


def _show_history(ask: Any, as_json: bool) -> int:
    from openprogram.operations import app_import

    runs = ask("GET", None, "/history")["runs"] if ask else app_import.history()
    if as_json:
        emit_json({"runs": runs})
        return 0
    if not runs:
        print("Nothing has been imported yet.")
    for run in runs:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(run["at"]))
        print(f"{run['id']}  {when}{'  undone' if run['undone_at'] else ''}")
        for row in run["items"]:
            said = _UNDONE.get(row["undo"], row["status"])
            here = "".join(f", {name['from']} is {name['to']}" for name in row["renamed"]) if not row["undo"] else ""
            print(f"  {row['app_label']} · {_KINDS[row['kind']]} · {row['name']}: {said}{here}")
        if run["conversations"]:
            print(f"  {run['conversations']} conversations")
    return 0


def _undo(run: str, ask: Any, args: Any) -> int:
    from openprogram.operations import app_import

    if not args.yes:
        if args.json or not sys.stdin.isatty():
            return emit_error("nothing was undone", as_json=args.json, code=2, hint="add --yes to undo the import")
        print("Take back what this import added and restore what it replaced? What was changed here since stays. [y/N] ",
              end="", flush=True)
        if sys.stdin.readline().strip().lower() not in ("y", "yes"):
            return 1
    try:
        outcome = ask("POST", {"run": run}, "/undo") if ask else app_import.undo(run)
    except (LookupError, RuntimeError) as exc:
        return emit_error(str(exc), as_json=args.json)
    if not ask:
        # Without a worker nothing has these conversations open.
        from openprogram.state.store.current import current_store
        sessions = outcome.pop("conversations")
        for ident in sessions:
            current_store().delete_session(ident)
        outcome["conversations_deleted"] = len(sessions)
    failed = any(r["status"] == "failed" for r in outcome["results"])
    if args.json:
        emit_json(outcome)
        return 1 if failed else 0
    for row in outcome["results"]:
        print(f"  {row['name']}: {_UNDONE.get(row['status']) or 'not taken back: ' + row.get('error', '')}")
    if outcome["conversations_deleted"] or outcome["conversations_kept"]:
        print(f"  conversations: {outcome['conversations_deleted']} deleted, "
              f"{outcome['conversations_kept']} that went on here kept")
    return 1 if failed else 0


def cmd_import(args) -> int:
    from openprogram.interfaces.cli.commands.conversations.session_receipts import WorkerError
    from openprogram.operations import app_import

    try:
        ask = _worker()
        if args.show:
            return _show(args.show, ask, args.json)
        if args.history:
            return _show_history(ask, args.json)
        if args.undo is not None:
            return _undo(args.undo, ask, args)
        found = ask("GET") if ask else app_import.scan()
    except (WorkerError, RuntimeError) as exc:
        return emit_error(str(exc), as_json=args.json)
    items = [i for i in found["items"]
             if args.import_from in ("all", i["app"]) and (not args.only or i["kind"] in args.only)]
    if args.items:
        known = {i["id"]: i for i in items}
        unknown = [i for i in args.items if i not in known]
        if unknown:
            return emit_error(f"not found: {', '.join(unknown)}", as_json=args.json, code=2,
                              hint="openprogram import --list shows the ids")
        chosen = [i for i in args.items if known[i]["state"] != "present"]
    else:
        chosen = [i["id"] for i in items if i["suggested"]]
    if args.list_only:
        if args.json:
            emit_json({"items": items, "unreadable": found["unreadable"], "left_out": found["left_out"]})
            return 0
    if not args.json:
        if not items:
            print("Nothing to bring over was found.")
        _print(items, set(chosen))
        for file in found["unreadable"]:
            print(f"\n[warn] could not read: {file['path'] or app_import.APPS.get(file['app'], file['app'])}",
                  file=sys.stderr)
        for row in found["left_out"]:
            if args.import_from in ("all", row["app"]):
                print(f"\n{app_import.APPS[row['app']]}: {row['count']} not listed: {_LEFT_OUT[row['reason']]}")
    if args.list_only:
        return 0
    if not chosen:
        if args.json:
            emit_json({"results": [], "servers": [], "run": ""})
        else:
            print("\nNothing new to import.")
        return 0
    if not args.yes:
        if args.json or not sys.stdin.isatty():
            return emit_error("nothing was imported", as_json=args.json, code=2, hint="add --yes to import")
        with_them = ", with their secrets" if args.with_secrets else ", secrets left out"
        print(f"\nImport the {len(chosen)} marked with *{with_them}? The other apps' files are not changed. [y/N] ",
              end="", flush=True)
        if sys.stdin.readline().strip().lower() not in ("y", "yes"):
            return 1
    secrets = chosen if args.with_secrets else []
    try:
        outcome = (ask("POST", {"items": chosen, "with_secrets": secrets}) if ask
                   else app_import.bring(chosen, secrets))
    except RuntimeError as exc:
        return emit_error(str(exc), as_json=args.json)
    results = outcome["results"]
    failed = [r for r in results if r["status"] == "failed"]
    if args.json:
        emit_json(outcome)
        return 1 if failed else 0
    for result in failed:
        print(f"[error] {result['id']}: {result['error']}", file=sys.stderr)
    names = {i["id"]: i for i in items}
    for result in results:
        item = names.get(result["id"])
        if result["status"] in ("added", "updated") and item and item["kind"] == "mcp" and (
                item["missing"] or item["secrets"] and not secrets):
            print(f"  {result['target']} is switched off until it has "
                  f"{', '.join(dict.fromkeys([*item['secrets'], *item['missing']]))} (MCP page).")
    for result in results:
        for name in result.get("renamed") or ():
            print(f"  {name['from']} is {name['to']} here.")
    print(f"Imported {sum(r['status'] in ('added', 'updated') for r in results)}.")
    if outcome["run"]:
        print("`openprogram import --undo` takes it back.")
    return 1 if failed else 0
