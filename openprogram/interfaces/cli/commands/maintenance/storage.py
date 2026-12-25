"""``openprogram storage``: what the disk space goes to, and clearing what may go."""
from __future__ import annotations

import json
import sys
import time
from typing import Any

from openprogram.host._platform.filesystem import format_byte_size
from openprogram.host._platform.language import current, tr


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
            text = tr(f"Measuring: {value['files']:,} files, {_size(value['bytes'])}",
                      f"正在统计：{value['files']:,} 个文件，{_size(value['bytes'])}")
            print("\r" + terminal.fit(text, 60), end="", file=sys.stderr, flush=True)

    try:
        return report.measure_here(say)
    finally:
        if live:
            print(f"\r{'':<60}\r", end="", file=sys.stderr, flush=True)


def _disk_line(disk: dict[str, Any] | None) -> str:
    if disk is None:
        return tr("The free space of the disk could not be read.", "无法读取磁盘的剩余空间。")
    line = tr(f"{_size(disk['free'])} free of {_size(disk['total'])}", f"共 {_size(disk['total'])}，剩余 {_size(disk['free'])}")
    if disk["level"] == "full":
        return line + tr(". The disk is full: no message is sent until some space is free.", "。磁盘已满：腾出空间之前无法发送消息。")
    if disk["level"] == "low":
        return line + tr(". That is little: when it is used up, nothing can be saved any more.", "。剩余空间很少：用完后将无法保存任何内容。")
    return line


def _show(args) -> int:
    from openprogram.operations.storage import report

    _measured(bool(args.measure))
    view = report.view()
    if args.json:
        print(json.dumps(view, indent=2, ensure_ascii=False))
        return 0
    from openprogram.interfaces.cli import terminal

    now = time.time()
    age = terminal.ago(view["measured_at"], now)
    print(tr(f"{view['directory']}: ", f"{view['directory']}：") + _size(view["total"])
          + ("" if now - view["measured_at"] < 60 else tr(f" ({age} ago)", f"（{age} 前统计）")))
    print(tr("Disk: ", "磁盘：") + _disk_line(view["disk"]))
    if view["unreadable"]:
        print(tr(f"{view['unreadable']} folders could not be read and are not counted.",
                 f"有 {view['unreadable']} 个文件夹无法读取，未计入。"))
    print()
    rows = [[each["id"], tr(each["label"], each["label_zh"]), _size(each["bytes"]),
             _size(each["clearable"]) if each["clearable"] else ""] for each in view["categories"] if each["bytes"]]
    print(terminal.table(["NAME", "WHAT", "SIZE", "CAN BE CLEARED"] if current() == "en" else ["名称", "内容", "大小", "可清理"], rows)
          or tr("Nothing is stored yet.", "还没有保存任何内容。"))
    print(tr("\nopenprogram storage clear NAME deletes one and says first what is lost.",
             "\nopenprogram storage clear 名称：清理其中一项，会先说明将失去什么。"))
    print(tr("openprogram storage conversations lists the conversations by size.",
             "openprogram storage conversations：按大小列出会话。"))
    print(tr("openprogram storage recordings lists the tasks you recorded.",
             "openprogram storage recordings：列出你录制的任务。"))
    return 0


def _conversations(args) -> int:
    from openprogram.interfaces.cli import terminal
    from openprogram.operations.storage import report

    if args.limit < 1:
        print(tr("--limit must be 1 or more.", "--limit 必须大于等于 1。"), file=sys.stderr)
        return 2
    _measured(bool(args.measure))
    found = report.conversations(limit=args.limit)
    if args.json:
        print(json.dumps(found, indent=2, ensure_ascii=False))
        return 0
    if not found["rows"]:
        print(tr("There are no conversations.", "没有会话。"))
        return 0
    rows = [[row["id"], _size(row["bytes"]), _size(row["attachments"]) if row["attachments"] else "",
             tr("archived", "已归档") if row["archived"] else "", terminal.clip(row["title"] or tr("Untitled", "无标题"), 60)]
            for row in found["rows"]]
    print(terminal.table(["ID", tr("SIZE", "大小"), tr("FILES", "文件"), "", tr("TITLE", "标题")], rows))
    print(tr("\nopenprogram sessions delete ID deletes one. Archiving frees no space.",
             "\nopenprogram sessions delete ID：删除一个会话。归档不会释放空间。"))
    return 0


def _clear(args) -> int:
    from openprogram.interfaces.cli import terminal
    from openprogram.operations.storage import clearing
    from openprogram.state.free_space import free_space
    from openprogram.operations.storage.categories import BY_ID, CATEGORIES

    category = BY_ID.get(args.name)
    if category is None or not category.loses:
        if category is not None:
            print(tr(f"{category.label} is not cleared here. {category.about}",
                     f"“{category.label_zh}”不能在这里清理。{category.about_zh}"), file=sys.stderr)
        else:
            print(tr(f"There is nothing called {args.name!r}.", f"没有名为 {args.name!r} 的项目。"), file=sys.stderr)
        print(tr("Can be cleared: ", "可以清理：") + ", ".join(each.id for each in CATEGORIES if each.loses), file=sys.stderr)
        return 2
    label = tr(category.label, category.label_zh)
    size = clearing.clearable(category.id, _measured(False))
    if not size:
        print(tr(f"{label}: nothing to clear.", f"{label}：没有可以清理的内容。"))
        return 0
    if not args.yes:
        print(tr(f"{label}: {_size(size)}. {category.loses}", f"{label}：{_size(size)}。{category.loses_zh}"))
        if not terminal.is_tty(sys.stdin):
            print(tr("Nothing was deleted. Add --yes to delete without being asked.",
                     "没有删除任何内容。加 --yes 可以不经询问直接删除。"))
            return 2
        if input(tr("Delete? [y/N] ", "删除？[y/N] ")).strip().lower() not in ("y", "yes"):
            print(tr("Nothing was deleted.", "没有删除任何内容。"))
            return 0
    try:
        done = clearing.clear(category.id)
    except clearing.ClearError as error:
        print(str(error), file=sys.stderr)
        return 1
    left = done["left"]
    print(tr(f"Freed {_size(done['freed'])}." + (
        f" {left} {'part is' if left == 1 else 'parts are'} in use and stayed." if left else ""),
        f"已释放 {_size(done['freed'])}。" + (f"有 {left} 部分正在使用，已保留。" if left else "")))
    disk = free_space()
    if disk is not None:
        print(tr("Disk: ", "磁盘：") + _disk_line(disk))
    return 0


_FOR = {"routine": ("a routine", "routine"), "workflow": ("a workflow", "工作流"), "context": ("context", "上下文")}


def _recordings(args) -> int:
    from openprogram.interfaces.cli import terminal
    from openprogram.operations.storage import recordings

    if args.recordings_action == "delete":
        return _delete_recording(args)
    found = recordings.listed(unused=args.unused)
    if args.json:
        print(json.dumps(found, indent=2, ensure_ascii=False))
        return 0
    if not found["rows"]:
        print(tr("Every recording is shown by a conversation.", "每个录制都有会话显示。") if args.unused and found["bytes"]
              else tr("There are no recordings.", "没有录制。"))
        return 0
    now = time.time()
    rows = [[row["id"], terminal.ago(row["started_at"], now), tr(*_FOR.get(row["purpose"], (row["purpose"],) * 2)), str(row["steps"]),
             _size(row["bytes"]), tr("recording now", "正在录制") if row["recording"] else _shown_in(row)] for row in found["rows"]]
    print(terminal.table(["ID", tr("AGE", "时间"), tr("FOR", "用途"), tr("STEPS", "步骤"), tr("SIZE", "大小"), tr("SHOWN IN", "显示于")], rows))
    print(tr("\nopenprogram storage recordings delete ID deletes one.",
             "\nopenprogram storage recordings delete ID：删除一个录制。"))
    return 0


def _shown_in(row: dict[str, Any]) -> str:
    from openprogram.interfaces.cli import terminal

    if not row["shown"]:
        return tr("no conversation", "没有会话")
    named = [terminal.clip(each["title"] or tr("Untitled", "无标题"), 40) for each in row["conversations"]]
    if not named:
        return tr("1 conversation" if row["shown"] == 1 else f"{row['shown']} conversations", f"{row['shown']} 个会话")
    more = row["shown"] - len(named)
    return ", ".join(named) + (tr(f" and {more} more", f"，还有 {more} 个") if more else "")


def _delete_recording(args) -> int:
    from openprogram.interfaces.cli import terminal
    from openprogram.operations.storage import recordings

    row = next((row for row in recordings.listed()["rows"] if row["id"] == args.id), None)
    if row is None:
        print(tr(f"There is no recording {args.id!r}. `openprogram storage recordings` lists them.",
                 f"没有录制 {args.id!r}。用 `openprogram storage recordings` 查看列表。"), file=sys.stderr)
        return 1
    if not args.yes and not row["recording"]:
        steps = tr("1 step" if row["steps"] == 1 else f"{row['steps']} steps", f"{row['steps']} 个步骤")
        print(tr(f"{steps}, {_size(row['bytes'])}, shown in {_shown_in(row)}. Its steps and pictures are deleted for good.",
                 f"{steps}，{_size(row['bytes'])}，显示于：{_shown_in(row)}。它的步骤和图片会永久删除。"))
        if not terminal.is_tty(sys.stdin):
            print(tr("Nothing was deleted. Add --yes to delete without being asked.",
                     "没有删除任何内容。加 --yes 可以不经询问直接删除。"))
            return 2
        if input(tr("Delete? [y/N] ", "删除？[y/N] ")).strip().lower() not in ("y", "yes"):
            print(tr("Nothing was deleted.", "没有删除任何内容。"))
            return 0
    try:
        done = recordings.delete(args.id)
    except recordings.InProgress as error:
        print(str(error), file=sys.stderr)
        return 1
    except KeyError:
        print(tr("It is gone already.", "它已经被删除。"))
        return 0
    print(tr("Deleted, except files that are in use.", "已删除，正在使用的文件除外。") if done["left"]
          else tr(f"Deleted. Freed {_size(done['freed'])}.", f"已删除。释放了 {_size(done['freed'])}。"))
    return 0


def cmd_storage(args) -> int:
    verb = getattr(args, "storage_verb", None)
    try:
        return {"conversations": _conversations, "clear": _clear, "recordings": _recordings}.get(verb, _show)(args)
    except (KeyboardInterrupt, EOFError):
        print(tr("\nStopped.", "\n已停止。"), file=sys.stderr)
        return 130


def low_disk_line() -> str:
    """What to do about a disk that is low or full; empty when it is neither."""
    from openprogram.state.free_space import free_space

    disk = free_space()
    if disk is None or disk["level"] == "ok":
        return ""
    return _disk_line(disk) + tr(" `openprogram storage` shows what uses it.", "用 `openprogram storage` 查看占用情况。")


__all__ = ["cmd_storage", "low_disk_line"]
