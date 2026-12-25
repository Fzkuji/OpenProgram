"""``openprogram conversations show | export | import``: the record of one conversation, as text and as files.

It works on the record itself, without the Worker: a conversation is named by
its id, or by its folder, which may be a copy anywhere.
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json

if TYPE_CHECKING:
    from openprogram.state.store.record import Message, Part, Record

#: What a terminal would obey instead of showing it.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")


def _open(target: str) -> "Record":
    from openprogram.state.store.record import Record, open_record
    folder = Path(target)
    return Record(folder) if (folder / "record.sqlite").is_file() else open_record(target)


def _shown(text: Any) -> str:
    return _CONTROL.sub("\ufffd", str(text))


def _line_of(part: "Part") -> str:
    node = part.node
    if part.type == "call" and node is not None:
        size = node.sizes.get(1)
        length = "" if size is None else tr(f", {size} characters", f"，{size} 个字符")
        return f"[{node.name} {node.status}{length}] {node.brief or ''}"
    if part.type == "file":
        word = tr("file", "文件")
        return f"[{word} {part.file.name or part.file.stored}]" if part.file is not None else f"[{word}]"
    if part.type == "text" or part.text is None:
        return part.text or f"[{part.type}]"
    return f"[{part.type}] {part.text}"


def _print_message(message: "Message") -> None:
    node = message.node
    print(_shown(f"--- {node.role}{f' {node.name}' if node.name else ''} {node.id} ({node.status})"))
    for part in message.parts:
        if part.type not in ("round", "view"):
            print(_shown(_line_of(part)))


def _show(record: "Record", *, node_id: str | None, items: int, branch: str) -> int:
    if node_id is not None:
        node = record.node(node_id)
        if node is None:
            return emit_error(tr(f"No message or call {node_id!r} in this conversation", f"这个对话中没有消息或调用 {node_id!r}"))
        from openprogram.state.store.record import Message
        _print_message(Message(node, record.parts(node_id)))
        for name, value in ((tr("input:", "输入："), node.input), (tr("output:", "输出："), node.output)):
            if value is not None:
                print(name)
                if isinstance(value, str):
                    print(_shown(value))
                else:
                    emit_json(value)
        return 0
    for message in record.screen(branch, items):
        _print_message(message)
    return 0


def _show_json(record: "Record") -> int:
    from openprogram.state.store.record.export import lines
    for line in lines(record):
        print(json.dumps(line))
    return 0


def dispatch_conversations(args: Any, parser: Any) -> int:
    """Run ``openprogram conversations <verb>``; the exit code."""
    from openprogram.state.store.record import StoreError, export, import_record
    verb = getattr(args, "conversations_verb", None)
    if verb is None:
        parser.print_commands()
        return 2
    try:
        if verb == "import":
            print(import_record(args.folder, args.id).session_id)
            return 0
        record = _open(args.conversation)
        if verb == "export":
            print(export(record, args.folder, withdrawn=args.withdrawn))
            return 0
        if args.json:
            return _show_json(record)
        return _show(record, node_id=args.node, items=args.items, branch=args.branch)
    except FileExistsError as error:
        return emit_error(tr(f"Already there: {error.filename or error}", f"已存在：{error.filename or error}"))
    except FileNotFoundError as error:
        return emit_error(tr(f"No record of a conversation: {error.filename or error}", f"没有对话记录：{error.filename or error}"))
    except (StoreError, ValueError, OSError, sqlite3.Error) as error:
        return emit_error(f"{type(error).__name__}: {said(error)}")


__all__ = ["dispatch_conversations"]
