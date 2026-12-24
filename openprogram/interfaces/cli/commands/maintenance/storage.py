"""``openprogram storage``: what the disk space goes to, and clearing what may go."""
from __future__ import annotations

import json
import sys
import time
from typing import Any

from openprogram.host._platform.filesystem import format_byte_size


def _size(number: float) -> str:
    return format_byte_size(float(number)) if number >= 1024 else f"{int(number)}B"


def _measured(again: bool) -> dict[str, Any]:
    """The kept sizes when they are from the last day, else measured now with a line that says how far it is."""
    from openprogram.interfaces.cli import terminal
    from openprogram.operations.storage import report

    found = report.kept()
    if found is not None and not again and time.time() - found["measured_at"] <= report.OLD_AFTER:
        return found
    live = terminal.is_tty(sys.stderr)

    def say(value: dict[str, Any]) -> None:
        if live:
            text = f"Measuring: {value['files']:,} files, {_size(value['bytes'])}"
            print(f"\r{text:<60}", end="", file=sys.stderr, flush=True)

    try:
        return report.measure_here(say)
    finally:
        if live:
            print(f"\r{'':<60}\r", end="", file=sys.stderr, flush=True)


def _disk_line(disk: dict[str, Any] | None) -> str:
    if disk is None:
        return "The free space of the disk could not be read."
    line = f"{_size(disk['free'])} free of {_size(disk['total'])}"
    if disk["level"] == "full":
        return line + ". The disk is full: no message is sent until some space is free."
    if disk["level"] == "low":
        return line + ". That is little: when it is used up, nothing can be saved any more."
    return line


def _show(args) -> int:
    from openprogram.operations.storage import report

    _measured(bool(args.measure))
    view = report.view()
    if args.json:
        print(json.dumps(view, indent=2, ensure_ascii=False))
        return 0
    from openprogram.interfaces.cli import terminal

    age = terminal.ago(view["measured_at"], time.time())
    print(f"{view['directory']}: {_size(view['total'])}" + ("" if age == "now" else f" ({age} ago)"))
    print(f"Disk: {_disk_line(view['disk'])}")
    if view["unreadable"]:
        print(f"{view['unreadable']} folders could not be read and are not counted.")
    print()
    rows = [[each["id"], each["label"], _size(each["bytes"]),
             _size(each["clearable"]) if each["clearable"] else ""] for each in view["categories"] if each["bytes"]]
    print(terminal.table(["NAME", "WHAT", "SIZE", "CAN BE CLEARED"], rows) or "Nothing is stored yet.")
    print("\nopenprogram storage clear NAME deletes one and says first what is lost.")
    print("openprogram storage conversations lists the conversations by size.")
    return 0


def _conversations(args) -> int:
    from openprogram.interfaces.cli import terminal
    from openprogram.operations.storage import report

    if args.limit < 1:
        print("--limit must be 1 or more.", file=sys.stderr)
        return 2
    _measured(bool(args.measure))
    found = report.conversations(limit=args.limit)
    if args.json:
        print(json.dumps(found, indent=2, ensure_ascii=False))
        return 0
    if not found["rows"]:
        print("There are no conversations.")
        return 0
    rows = [[row["id"], _size(row["bytes"]), _size(row["attachments"]) if row["attachments"] else "",
             "archived" if row["archived"] else "", terminal.clip(row["title"] or "Untitled", 60)]
            for row in found["rows"]]
    print(terminal.table(["ID", "SIZE", "FILES", "", "TITLE"], rows))
    print("\nopenprogram sessions delete ID deletes one. Archiving frees no space.")
    return 0


def _clear(args) -> int:
    from openprogram.interfaces.cli import terminal
    from openprogram.operations.storage import clearing
    from openprogram.state.free_space import free_space
    from openprogram.operations.storage.categories import BY_ID, CATEGORIES

    category = BY_ID.get(args.name)
    if category is None or not category.loses:
        if category is not None:
            print(f"{category.label} is not cleared here. {category.about}", file=sys.stderr)
        else:
            print(f"There is nothing called {args.name!r}.", file=sys.stderr)
        print("Can be cleared: " + ", ".join(each.id for each in CATEGORIES if each.loses), file=sys.stderr)
        return 2
    size = clearing.clearable(category.id, _measured(False))
    if not size:
        print(f"{category.label}: nothing to clear.")
        return 0
    if not args.yes:
        print(f"{category.label}: {_size(size)}. {category.loses}")
        if not terminal.is_tty(sys.stdin):
            print("Nothing was deleted. Add --yes to delete without being asked.")
            return 2
        if input("Delete? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing was deleted.")
            return 0
    try:
        done = clearing.clear(category.id)
    except clearing.ClearError as error:
        print(str(error), file=sys.stderr)
        return 1
    left = done["left"]
    print(f"Freed {_size(done['freed'])}." + (
        f" {left} {'part is' if left == 1 else 'parts are'} in use and stayed." if left else ""))
    disk = free_space()
    if disk is not None:
        print(f"Disk: {_disk_line(disk)}")
    return 0


def cmd_storage(args) -> int:
    verb = getattr(args, "storage_verb", None)
    try:
        return {"conversations": _conversations, "clear": _clear}.get(verb, _show)(args)
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.", file=sys.stderr)
        return 130


def low_disk_line() -> str:
    """What to do about a disk that is low or full; empty when it is neither."""
    from openprogram.state.free_space import free_space

    disk = free_space()
    if disk is None or disk["level"] == "ok":
        return ""
    return f"{_disk_line(disk)} `openprogram storage` shows what uses it."


__all__ = ["cmd_storage", "low_disk_line"]
