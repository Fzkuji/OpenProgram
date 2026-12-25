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

from openprogram.host._platform.language import read, said, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table

_PLACES = {"message": ("your message", "你的消息"), "reply": ("a reply", "回复"), "tool_result": ("a tool result", "工具结果"),
           "instructions": ("instructions", "指令"), "tools": ("a tool's description", "工具说明"), "request": ("a request", "请求")}


def _when(at: Any) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(at or 0)))


def _amount(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def _hidden_table(rows: list[dict[str, Any]]) -> str:
    def place(row: dict[str, Any]) -> str:
        words = tr(*_PLACES.get(row["place"], (row["place"],) * 2))
        return tr(f"{words} of {row['agent_name']}", f"{row['agent_name']} 的{words}") if row["agent"] else words

    return format_table(["ID", tr("What", "类型"), tr("Name", "名称"), tr("Found in", "位置"), tr("Requests", "请求数"),
                         tr("Last", "最近一次")], [
        [row["id"], read(row, "label"), row["name"] or "-", place(row), str(row["requests"]), _when(row["last"])] for row in rows])


def _status(as_json: bool) -> int:
    from openprogram.operations import request_redaction

    view = request_redaction.overview()
    if as_json:
        emit_json(view)
        return 0
    summary = view["summary"]
    print(tr("Redact secrets in requests: ", "隐去请求里的密钥：") + (tr("on", "开") if view["enabled"] else
          tr("off (openprogram config set privacy.redact_requests true turns it on)",
             "关（openprogram config set privacy.redact_requests true 可以打开）")))
    if view["problem"]:
        print(tr(f"Your own entries and allowed values were not read, so they have no effect: {view['problem']}",
                 f"没有读到你的条目和允许的值，因此它们没有生效：{view['problem']}"))
    if summary["values"]:
        different = tr(f", {_amount(summary['different'], 'different value')}",
                       f"，共 {summary['different']} 个不同的值") if summary["different"] else ""
        print(tr(f"Last {summary['days']} days: {_amount(summary['values'], 'replacement')} in "
                 f"{_amount(summary['requests'], 'request')}{different}",
                 f"最近 {summary['days']} 天：在 {summary['requests']} 个请求中隐去 {summary['values']} 处{different}"))
    else:
        print(tr(f"Last {summary['days']} days: nothing had to be hidden.", f"最近 {summary['days']} 天：没有需要隐去的内容。"))
    for row in summary["kinds"]:
        print(f"  {row['amount']:>6}  {read(row, 'label')}")
    if view["recent"]:
        print(tr("\nHidden last\n", "\n最近隐去的值\n") + _hidden_table(view["recent"]))
    if view["own"]:
        print(tr("\nYour own entries\n", "\n你的条目\n") + format_table(["ID", tr("Name", "名称"), tr("Hides", "隐去的内容")], [
            [row["id"], row["name"] or "-", tr("nothing: it cannot be decrypted, so remove it and add it again",
                                               "无：无法解密，请移除后重新添加")
             if row["unreadable"] else row.get("pattern") or tr(f"a value of {row.get('length')} characters",
                                                                f"长度为 {row.get('length')} 个字符的值")]
            for row in view["own"]]))
    if view["allowed"]:
        print(tr("\nValues the model may see\n", "\n允许模型看到的值\n") + format_table(
            ["ID", tr("What", "类型"), tr("Name", "名称"), tr("Where", "范围")], [
                [row["id"], read(row, "label"), row["name"] or "-", tr("everywhere", "所有对话") if row["scope"] == "always"
                 else tr(f"project {row['project_name']}", f"项目 {row['project_name']}")] for row in view["allowed"]]))
    if summary["kept"]:
        print(tr(f"\n{summary['kept']} values are kept encrypted for reasoning only the provider can read, "
                 f"{summary['kept_days']} days after their last use. `openprogram redaction forget` removes them.",
                 f"\n为只有服务商能读取的加密推理保留了 {summary['kept']} 个值，它们已加密，最后一次使用后保留 {summary['kept_days']} 天。"
                 "`openprogram redaction forget` 可以移除它们。"))
    return 0


def _session(session_id: str, as_json: bool) -> int:
    from openprogram.operations import request_redaction

    view = request_redaction.conversation(session_id)
    if as_json:
        emit_json(view)
    elif not view["secrets"]:
        print(tr("Nothing was hidden in this conversation.", "这个对话中没有隐去任何内容。"))
    else:
        print(_hidden_table(view["secrets"]))
    return 0


def _read_value(from_stdin: bool) -> str:
    if from_stdin or not sys.stdin.isatty():
        return sys.stdin.read().rstrip("\r\n")
    import getpass

    return getpass.getpass(tr("Value to hide (not shown): ", "要隐去的值（不显示）："))


def _add(args: Any) -> int:
    from openprogram.operations import request_redaction

    kind, text = ("pattern", args.pattern) if args.pattern else ("value", _read_value(args.stdin))
    entry = request_redaction.add(args.name, kind, text)
    if args.json:
        emit_json(entry)
    else:
        print(tr(f"Hidden from now on: {entry['name'] or entry['id']} (id {entry['id']})",
                 f"从现在起隐去：{entry['name'] or entry['id']}（ID {entry['id']}）"))
    return 0


def _allow(args: Any) -> int:
    from openprogram.operations import request_redaction

    project_id = ""
    if args.project:
        from openprogram.state.store.project.project_store import list_projects

        found = [p for p in list_projects() if args.project in (p.id, p.name)]
        if len(found) != 1:
            return emit_error(tr(f"{'No' if not found else 'More than one'} project {args.project!r}. "
                                 "`openprogram projects list` shows the ids.",
                                 f"{'没有' if not found else '有多个'}项目 {args.project!r}。`openprogram projects list` 可查看 ID。"),
                              as_json=args.json)
        project_id = found[0].id
    entry = request_redaction.allow(args.id, "project" if project_id else "always", project_id=project_id)
    if args.json:
        emit_json(entry)
    else:
        where = (tr(f"in the project {entry['project_name']}", f"在项目 {entry['project_name']} 中") if project_id
                 else tr("in every conversation", "在所有对话中"))
        print(tr(f"Model providers get this value {where} from now on. "
                 f"`openprogram redaction revoke {entry['id']}` hides it again.",
                 f"从现在起，{where}会把这个值发给模型服务商。`openprogram redaction revoke {entry['id']}` 可以重新隐去它。"))
    return 0


def _check(args: Any) -> int:
    from openprogram.operations import request_redaction

    try:
        text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        return emit_error(tr(f"{args.file} could not be read: {error.strerror or error}",
                             f"无法读取 {args.file}：{error.strerror or error}"), as_json=args.json)
    found = request_redaction.check(text)
    if args.json:
        emit_json(found)
    elif not found:
        print(tr("Nothing in it would be hidden.", "其中没有会被隐去的内容。"))
    else:
        print(format_table([tr("Line", "行"), tr("What", "类型"), tr("Name", "名称"), tr("Characters", "字符数")], [
            [str(row["line"]), read(row, "label"), row["name"] or "-", str(row["length"])] for row in found]))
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
            print(tr(f"Removed {count} kept value{'s' if count != 1 else ''}.", f"已移除 {count} 个保留的值。"))
            return 0
        if verb == "remove":
            request_redaction.remove(args.id)
            print(tr("Removed. This entry hides nothing any more.", "已移除。这个条目不再隐去任何内容。"))
            return 0
        request_redaction.revoke(args.id)
        print(tr("Hidden again.", "已重新隐去。"))
        return 0
    except (request_redaction.NotAccepted, request_redaction.NotFound, request_redaction.NotStored) as error:
        return emit_error(said(error), as_json=as_json)
    except KeyboardInterrupt:
        print()
        return 130
