"""``openprogram share``: links this computer serves, made and ended through the running Worker."""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table

_UNITS = {"m": 1 / 60, "h": 1.0, "d": 24.0, "w": 168.0}
_NETWORKS = {"lan": ["lan"], "tailnet": ["tailnet"], "both": ["lan", "tailnet"]}


def _request(method: str, path: str, body: dict | None = None, *, as_json: bool) -> tuple[int, dict]:
    """``(0, reply)``, or the exit code after the refusal was printed."""
    from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint
    from openprogram.interfaces.cli.commands.conversations.execution import _worker_request

    try:
        resolve_backend_endpoint()
    except OwnerAuthError:
        return emit_error("Links are served by the background service, and it is not running.", as_json=as_json,
                          hint="openprogram worker start"), {}
    status, reply = _worker_request(method, path, body)
    if status >= 400 or not isinstance(reply, dict):
        said = reply.get("error") or reply.get("detail") if isinstance(reply, dict) else reply
        return emit_error(str(said or f"The background service answered {status}."), as_json=as_json), {}
    return 0, reply


def hours_of(text: str) -> float | None:
    """``90m``, ``1h``, ``7d``, ``2w`` in hours; ``None`` for ``forever``. ``ValueError`` for anything else."""
    said = text.strip().lower()
    if said in ("forever", "never"):
        return None
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([mhdw])", said)
    if match is None:
        raise ValueError(f"'{text}' is no time. Use one such as 30m, 1h, 7d, 2w or forever.")
    return float(match[1]) * _UNITS[match[2]]


def _ask_password() -> str:
    from getpass import getpass

    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\r\n")
    first = getpass("Password for the link: ")
    if getpass("Again: ") != first:
        raise ValueError("The two passwords differ.")
    return first


def _choices(args: Any) -> dict[str, Any]:
    chosen: dict[str, Any] = {}
    if args.network:
        chosen["ways"] = _NETWORKS[args.network]
    if args.duration is not None:
        chosen["hours"] = hours_of(args.duration)
    if args.password:
        chosen["password"] = _ask_password()
        if not chosen["password"]:
            raise ValueError("The password is empty.")
    elif getattr(args, "no_password", False):
        chosen["password"] = ""
    return chosen


def _until(share: dict[str, Any]) -> str:
    ends = share.get("expires_at")
    return "you end it" if ends is None else time.strftime("%Y-%m-%d %H:%M", time.localtime(ends))


def own_language() -> str:
    """The language of this computer's user, for the words around the messages."""
    import locale

    said = os.environ.get("LC_ALL") or os.environ.get("LANG") or locale.getlocale()[0] or ""
    return "zh" if said.lower().startswith(("zh", "chinese")) else "en"


def _who(way: str) -> str:
    return "this local network" if way == "lan" else "your tailnet"


def _print_share(share: dict[str, Any], reach: dict[str, Any]) -> None:
    pen = terminal.style(sys.stdout)
    for link in share["links"]:
        if link["url"]:
            print(f"{pen.bold(link['url'])}\n  for {_who(link['way'])}")
        else:
            why = "OpenProgram's port is taken by another program" if reach.get("problem") else f"this computer is not on {_who(link['way'])} now"
            print(f"No address for {_who(link['way'])}: {why}.")
    inside = [f"{share['messages']} messages"] if share["kind"] == "conversation" else []
    inside.append(f"{share['files']} files")
    print(f"Shows:    a copy made {time.strftime('%Y-%m-%d %H:%M', time.localtime(share['copied_at']))} ({', '.join(inside)})")
    print(f"Until:    {_until(share)}{'' if not share['password'] else ', with a password'}")
    if share["secrets_removed"]:
        print(f"Removed:  {share['secrets_removed']} values that look like secrets")
    if share["left_out"]:
        print(f"Left out: {share['left_out']} files that are too large, hidden or named like a secret")
    if share["missing"]:
        print(f"Missing:  {', '.join(share['missing'][:5])}{' …' if len(share['missing']) > 5 else ''}")
    print("The link opens only while this computer is on and OpenProgram runs. Nothing is put on the internet.")
    print(f"End it:   openprogram share end {share['id']}")
    if reach.get("warning"):
        print(f"\n{pen.mark('needs_input')} {reach['warning']}", file=sys.stderr)


def _message_id(session_id: str, named: str) -> str:
    """The message ``--up-to`` names: its number in the export, or an id."""
    if not named.isdigit():
        return named
    from openprogram.runtime.context.session_database import default_db

    branch = default_db().get_branch(session_id) or []
    number = int(named)
    if not 0 < number <= len(branch):
        raise ValueError(f"There is no message {number}; the conversation has {len(branch)}.")
    return str(branch[number - 1]["id"])


def _new(args: Any) -> dict[str, Any] | int:
    if args.share_verb == "page":
        return {"kind": "page", "path": os.path.abspath(Path(args.file).expanduser()), "folder": args.folder, **_choices(args)}
    from openprogram.interfaces.cli.commands.conversations import targets

    found = targets.find(args.session_id)
    if not found.session_id:
        return targets.refuse(found, as_json=args.json)
    return {"kind": "conversation", "session_id": found.session_id, "head_id": _message_id(found.session_id, args.up_to),
            "files": args.files, "tools": args.tools, "thinking": args.thinking,
            "language": args.language or own_language(), **_choices(args)}


def _id_of(named: str, *, as_json: bool) -> tuple[int, str]:
    """A link's id from its id, the start of it, or its address."""
    code, reply = _request("GET", "/api/shares", as_json=as_json)
    if code:
        return code, ""
    address = named.partition("/share/")[2].partition("/")[0]
    hits = [row["id"] for row in reply["shares"]
            if (any(f"/share/{address}/" in link["url"] for link in row["links"]) if address else row["id"].startswith(named))]
    if len(hits) != 1:
        return emit_error(f'{"Several links begin" if hits else "No link begins"} with "{named}".', as_json=as_json,
                          hint="openprogram share list"), ""
    return 0, hits[0]


def _list(as_json: bool) -> int:
    code, reply = _request("GET", "/api/shares", as_json=as_json)
    if code:
        return code
    if as_json:
        emit_json(reply)
        return 0
    if not reply["shares"]:
        print("There are no links. Make one with: openprogram share conversation <id or title>")
        return 0
    print(format_table(["ID", "Shows", "For", "Until", "Opened", "Address"], [
        [row["id"][:8], row["title"] or "(untitled)", " and ".join(map(_who, row["ways"])),
         _until(row) + (" (password)" if row["password"] else ""), str(row["views"]),
         next((link["url"] for link in row["links"] if link["url"]), "not reachable now")] for row in reply["shares"]]))
    if reply["reach"].get("warning"):
        print(reply["reach"]["warning"], file=sys.stderr)
    return 0


def dispatch_share(args: Any, parser: Any) -> int:
    verb = getattr(args, "share_verb", None)
    if not verb:
        parser.print_commands()
        return 2
    as_json = bool(args.json)
    if verb == "list":
        return _list(as_json)
    try:
        if verb in ("conversation", "page"):
            body = _new(args)
            if isinstance(body, int):
                return body
            code, reply = _request("POST", "/api/shares", body, as_json=as_json)
        elif verb == "end" and args.all_links:
            code, reply = _request("DELETE", "/api/shares", as_json=as_json)
        else:
            if not args.share_id:
                return emit_error("Name the link to end, or pass --all.", as_json=as_json, code=2, hint="openprogram share list")
            changes = _choices(args) if verb == "change" else None
            if changes == {}:
                return emit_error("Pass at least one of --network, --for, --password and --no-password.", as_json=as_json, code=2)
            code, share_id = _id_of(args.share_id, as_json=as_json)
            if code:
                return code
            method, path = {"change": ("PATCH", ""), "update": ("POST", "/update"), "end": ("DELETE", "")}[verb]
            code, reply = _request(method, f"/api/shares/{share_id}{path}", changes, as_json=as_json)
    except ValueError as exc:
        return emit_error(str(exc), as_json=as_json, code=2)
    if code:
        return code
    if as_json:
        emit_json(reply)
    elif verb == "end":
        print("All links have ended." if args.all_links else "The link has ended and its copy is deleted.")
    else:
        _print_share(reply["share"], reply["reach"])
    return 0


__all__ = ["dispatch_share", "hours_of", "own_language"]
