"""``/references``: list, add, remove and refresh directory references.

The same verbs as ``openprogram references`` (``interfaces/cli``), on the
shared command registry so the Web composer and the TUI both have them. The
registry itself is ``openprogram.state.directory_references``.
"""
from __future__ import annotations

import argparse
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.state import directory_references as references

USAGE = ("Usage: /references [list] | /references add NAME FOLDER|REPOSITORY_URL "
         "[--writable] [--branch BRANCH] [--description TEXT] | /references remove NAME | "
         "/references refresh NAME")
USAGE_ZH = ("用法：/references [list] | /references add 名称 文件夹|仓库地址 "
            "[--writable] [--branch 分支] [--description 说明] | /references remove 名称 | "
            "/references refresh 名称")


def _usage() -> str:
    return tr(USAGE, USAGE_ZH)


def _access(item: references.Reference) -> str:
    return tr("writable", "可写") if item.writable else tr("read-only", "只读")


def listing() -> str:
    """Every reference, one per line, or how to add the first."""
    found = references.list_references()
    if not found:
        return tr("No references yet. Add one with /references add NAME FOLDER, then write @NAME "
                  "or @NAME/path in a message.",
                  "还没有引用。用 /references add 名称 文件夹 添加，然后在消息中写 @名称 或 @名称/路径。")
    lines = []
    for item in found:
        access = _access(item)
        source = (tr(f" from {item.repository}", f" 来自 {item.repository}")
                  + (f" ({item.branch})" if item.branch else "") if item.repository else "")
        about = f"  {item.description}" if item.description else ""
        lines.append(f"@{item.name}  {item.path}  {access}{source}{about}")
    return "\n".join(lines)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # noqa: D401 - argparse hook
        raise references.ReferenceError(message)


def _add_parser() -> _Parser:
    parser = _Parser(prog="/references add", add_help=False)
    parser.add_argument("name")
    parser.add_argument("target")
    parser.add_argument("--writable", action="store_true")
    parser.add_argument("--branch", default="")
    parser.add_argument("--description", default="")
    return parser


def _base_folder(session_id: str) -> str | None:
    """Where a relative folder is read from: the conversation's working directory."""
    if not session_id:
        return None
    try:
        from openprogram.host import runtime_facts
        return runtime_facts.session_workdir(session_id) or None
    except Exception:  # noqa: BLE001 - then only absolute paths are accepted
        return None


def run(raw_args: str, *, session_id: str = "") -> str:
    """The reply to ``/references <raw_args>``."""
    try:
        from openprogram.runtime.commands.template import split_words

        words = split_words(raw_args or "")
    except ValueError as exc:
        return f"{exc}. {_usage()}"
    verb = words[0] if words else "list"
    rest = words[1:]
    try:
        if verb == "list" and not rest:
            return listing()
        if verb == "add":
            parsed = _add_parser().parse_args(rest)
            item = references.add_reference(
                parsed.name, parsed.target, writable=parsed.writable, branch=parsed.branch,
                description=parsed.description, base=_base_folder(session_id))
            return tr(f"Added @{item.name} = {item.path} ({_access(item)}). Write @{item.name}/path in a message to use it.",
                      f"已添加 @{item.name} = {item.path}（{_access(item)}）。在消息中写 @{item.name}/路径 即可使用。")
        if verb in ("remove", "refresh") and len(rest) == 1:
            if verb == "remove":
                item = references.remove_reference(rest[0])
                return tr(f"Removed @{item.name}.", f"已移除 @{item.name}。")
            item = references.refresh_reference(rest[0])
            return tr(f"Refreshed @{item.name} from {item.repository}.", f"已从 {item.repository} 更新 @{item.name}。")
    except references.ReferenceError as exc:
        return f"{exc}. {_usage()}"
    return _usage()


def references_builtin_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    return {"text": run(raw_args, session_id=str((session_ctx or {}).get("session_id") or ""))}
