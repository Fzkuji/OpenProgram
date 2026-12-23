"""``openprogram import`` — bring over the setup of other agents on this computer.

Lists what Claude Code, Codex, Cursor, Antigravity and Hermes have, asks,
and copies what is not here yet. A running worker does the copying, so new
MCP servers start at once; without one the files are written directly.
Conversations have their own command, ``openprogram sessions import``.
"""
from __future__ import annotations

import sys
from typing import Any

from openprogram.interfaces.cli.commands._output import emit_error, emit_json

_KINDS = {
    "mcp": "MCP servers", "skill": "Skills", "command": "Commands", "instructions": "Instructions",
    "memory": "Memories", "setting": "Settings",
}
_SETTINGS = {
    "output_style": "Output style: {}", "active_output_style": "Use the output style {}",
    "vim_mode": "Vim mode in the message box", "permission_deny": "Commands and tools never allowed",
    "permission_ask": "Commands and tools to ask about", "permission_allow": "Commands and tools allowed without asking",
}
_STATES = {"new": "new", "present": "here", "taken": "differs"}
#: Copying and starting to index many memories takes a while on a slow disk.
_TIMEOUT = 600.0


def _note(note: dict[str, Any]) -> str:
    return {
        "renamed": "another one has this name here; added as {name}",
        "changed": "changed since the last import; replaces that copy in AGENTS.md",
        "replaces": "replaces the present value {value}",
        "one_folder": "was only for {folder}; here it is for every project",
        "cwd": "was started in {folder}; here it starts in OpenProgram's own folder",
        "off": "switched off there, and here",
        "sign_in": "if it needs a sign-in, set its authentication to OAuth on the MCP page",
        "size": "AGENTS.md grows to {kilobytes} KB; {limit} KB of all instructions reach the model",
        "rules": "{shown}",
    }.get(note["code"], "").format(**note, shown=_rules(note))


def _rules(note: dict[str, Any]) -> str:
    if note["code"] != "rules":
        return ""
    left = f"; {note['left_out']} that name other tools are not copied" if note["left_out"] else ""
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
        if (item["app"], item["kind"]) != group:
            group = (item["app"], item["kind"])
            print(f"\n{item['app_label']} · {_KINDS[item['kind']]}")
        mark = "*" if item["id"] in chosen else " "
        print(f" {mark} [{_STATES[item['state']]:>7}] {_title(item)[:110]}")
        print(f"             {item['id']}")
        if item["secrets"]:
            print(f"             secrets: {', '.join(item['secrets'])}")
        if item["missing"]:
            print(f"             no value here: {', '.join(item['missing'])}")
        if item["same_as"]:
            print(f"             the same as in {item['same_as']}")
        for note in filter(None, map(_note, item["notes"])):
            print(f"             {note}")


def _worker():
    """How to ask the running worker, else None."""
    from openprogram.interfaces.cli.commands.conversations.sessions import _try_worker_endpoint, _worker_http

    endpoint = _try_worker_endpoint()
    if endpoint is None:
        return None

    def ask(method: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        code, payload = _worker_http(endpoint, method, "/api/app-import", body, timeout=_TIMEOUT)
        if code != 200 or not isinstance(payload, dict):
            said = payload.get("error") if isinstance(payload, dict) else ""
            raise RuntimeError(said or f"the worker answered {code}")
        return payload
    return ask


def cmd_import(args) -> int:
    from openprogram.interfaces.cli.commands.conversations.session_receipts import WorkerError
    from openprogram.operations import app_import

    try:
        ask = _worker()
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
            emit_json({"items": items, "unreadable": found["unreadable"]})
            return 0
    if not args.json:
        if not items:
            print("Nothing to bring over was found.")
        _print(items, set(chosen))
        for file in found["unreadable"]:
            print(f"\n[warn] could not read: {file['path'] or app_import.APPS.get(file['app'], file['app'])}",
                  file=sys.stderr)
    if args.list_only:
        return 0
    if not chosen:
        if args.json:
            emit_json({"results": [], "servers": []})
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
        if result["status"] == "added" and item and item["kind"] == "mcp" and (
                item["missing"] or item["secrets"] and not secrets):
            print(f"  {result['target']} is switched off until it has "
                  f"{', '.join(dict.fromkeys([*item['secrets'], *item['missing']]))} (MCP page).")
    print(f"Imported {sum(r['status'] == 'added' for r in results)}.")
    return 1 if failed else 0
