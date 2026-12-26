"""``openprogram references`` handlers: the folders ``@name`` mentions refer to.

The registry is ``openprogram.state.directory_references``; ``/references``
(``runtime/commands/directory_references.py``) offers the same verbs in chat.
"""
from __future__ import annotations

import json
import os
import sys

from openprogram.host._platform.language import tr


def run(args) -> int:
    from openprogram.runtime.commands.directory_references import listing
    from openprogram.state import directory_references as references

    verb = getattr(args, "references_verb", None)
    try:
        if verb == "list":
            if getattr(args, "json", False):
                print(json.dumps([item.to_view() for item in references.list_references()], indent=2))
            else:
                print(listing())
            return 0
        if verb == "add":
            item = references.add_reference(
                args.name, args.target, writable=args.writable, branch=args.branch or "",
                description=args.description or "", base=os.getcwd())
            access = tr("writable", "可写") if item.writable else tr("read-only", "只读")
            print(tr(f"Added @{item.name} = {item.path} ({access})", f"已添加 @{item.name} = {item.path}（{access}）"))
            return 0
        if verb == "remove":
            item = references.remove_reference(args.name)
            print(tr(f"Removed @{item.name}", f"已移除 @{item.name}"))
            return 0
        if verb == "refresh":
            item = references.refresh_reference(args.name)
            print(tr(f"Refreshed @{item.name} from {item.repository}", f"已从 {item.repository} 更新 @{item.name}"))
            return 0
    except references.ReferenceError as exc:
        print(tr(f"error: {exc}", f"错误：{exc}"), file=sys.stderr)
        return 1
    args._cmd_parser.print_commands()
    return 2
