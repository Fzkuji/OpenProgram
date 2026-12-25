"""``openprogram share``: links this computer serves, made and ended through the running Worker."""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli import terminal, worker_client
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
        return emit_error(tr("Links are served by the background service, and it is not running.",
                             "链接由后台服务提供，而后台服务没有运行。"), as_json=as_json,
                          hint="openprogram worker start"), {}
    status, reply = _worker_request(method, path, body)
    if status >= 400 or not isinstance(reply, dict):
        said = worker_client.problem(reply, tr(f"The background service answered {status}.", f"后台服务返回了 {status}。"))
        return emit_error(said, as_json=as_json), {}
    return 0, reply


def hours_of(text: str) -> float | None:
    """``90m``, ``1h``, ``7d``, ``2w`` in hours; ``None`` for ``forever``. ``ValueError`` for anything else."""
    said = text.strip().lower()
    if said in ("forever", "never"):
        return None
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([mhdw])", said)
    if match is None:
        raise ValueError(tr(f"'{text}' is no time. Use one such as 30m, 1h, 7d, 2w or forever.",
                            f"“{text}”不是有效时间。请使用 30m、1h、7d、2w 或 forever。"))
    return float(match[1]) * _UNITS[match[2]]


def _ask_password() -> str:
    from getpass import getpass

    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\r\n")
    first = getpass(tr("Password for the link: ", "链接的密码："))
    if getpass(tr("Again: ", "再次输入：")) != first:
        raise ValueError(tr("The two passwords differ.", "两次输入的密码不同。"))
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
            raise ValueError(tr("The password is empty.", "密码为空。"))
    elif getattr(args, "no_password", False):
        chosen["password"] = ""
    return chosen


def _until(share: dict[str, Any]) -> str:
    ends = share.get("expires_at")
    return tr("you end it", "手动结束") if ends is None else time.strftime("%Y-%m-%d %H:%M", time.localtime(ends))


def own_language() -> str:
    """The language of this computer's user, for the words around the messages of a page or a file: also
    where the command itself answers a script in English."""
    from openprogram.state.user.language import of_user

    return of_user()


def _who(way: str) -> str:
    return tr("this local network", "本地网络") if way == "lan" else tr("your tailnet", "你的 tailnet")


def _print_share(share: dict[str, Any], reach: dict[str, Any]) -> None:
    pen = terminal.style(sys.stdout)
    for link in share["links"]:
        if link["url"]:
            print(f"{pen.bold(link['url'])}\n  {tr('for', '可访问：')} {_who(link['way'])}")
        else:
            why = (tr("OpenProgram's port is taken by another program", "OpenProgram 的端口已被其他程序占用") if reach.get("problem")
                   else tr(f"this computer is not on {_who(link['way'])} now", f"这台电脑现在没有连接{_who(link['way'])}"))
            print(tr(f"No address for {_who(link['way'])}: {why}.", f"没有用于{_who(link['way'])}的地址：{why}。"))
    inside = [tr(f"{share['messages']} messages", f"{share['messages']} 条消息")] if share["kind"] == "conversation" else []
    inside.append(tr(f"{share['files']} files", f"{share['files']} 个文件"))
    made = time.strftime("%Y-%m-%d %H:%M", time.localtime(share["copied_at"]))
    print(tr(f"Shows:    a copy made {made} ({', '.join(inside)})", f"内容：    {made} 生成的副本（{'、'.join(inside)}）"))
    print(tr("Until:    ", "有效期至：") + _until(share) + (tr(", with a password", "，需要密码") if share["password"] else ""))
    if share["secrets_removed"]:
        print(tr(f"Removed:  {share['secrets_removed']} values that look like secrets", f"已移除：  {share['secrets_removed']} 个疑似密钥的值"))
    if share["left_out"]:
        print(tr(f"Left out: {share['left_out']} files that are too large, hidden or named like a secret",
                 f"未包含：  {share['left_out']} 个过大、隐藏或名称像密钥的文件"))
    if share["missing"]:
        print(tr("Missing:  ", "缺少：    ") + ", ".join(share["missing"][:5]) + (" …" if len(share["missing"]) > 5 else ""))
    print(tr("The link opens only while this computer is on and OpenProgram runs. Nothing is put on the internet.",
             "只有这台电脑开机并且 OpenProgram 正在运行时才能打开链接。不会上传任何内容到互联网。"))
    print(tr("End it:   ", "结束链接：") + f"openprogram share end {share['id']}")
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
        raise ValueError(tr(f"There is no message {number}; the conversation has {len(branch)}.",
                            f"没有第 {number} 条消息；这个会话有 {len(branch)} 条。"))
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
        return emit_error(tr(f'{"Several links begin" if hits else "No link begins"} with "{named}".',
                             f"有多个链接以“{named}”开头。" if hits else f"没有以“{named}”开头的链接。"), as_json=as_json,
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
        print(tr("There are no links. Make one with: openprogram share conversation <id or title>",
                 "没有链接。创建一个：openprogram share conversation <ID 或标题>"))
        return 0
    print(format_table(["ID", tr("Shows", "内容"), tr("For", "可访问"), tr("Until", "有效期至"), tr("Opened", "打开次数"), tr("Address", "地址")], [
        [row["id"][:8], row["title"] or tr("(untitled)", "（无标题）"), tr(" and ", "、").join(map(_who, row["ways"])),
         _until(row) + (tr(" (password)", "（需要密码）") if row["password"] else ""), str(row["views"]),
         next((link["url"] for link in row["links"] if link["url"]), tr("not reachable now", "现在无法访问"))] for row in reply["shares"]]))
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
                return emit_error(tr("Name the link to end, or pass --all.",
                                     "请指定要结束的链接，或加 --all。"), as_json=as_json, code=2, hint="openprogram share list")
            changes = _choices(args) if verb == "change" else None
            if changes == {}:
                return emit_error(tr("Pass at least one of --network, --for, --password and --no-password.",
                                     "请至少指定 --network、--for、--password 和 --no-password 中的一项。"), as_json=as_json, code=2)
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
        print(tr("All links have ended.", "所有链接都已结束。") if args.all_links
              else tr("The link has ended and its copy is deleted.", "链接已结束，副本已删除。"))
    else:
        _print_share(reply["share"], reply["reach"])
    return 0


__all__ = ["dispatch_share", "hours_of", "own_language"]
