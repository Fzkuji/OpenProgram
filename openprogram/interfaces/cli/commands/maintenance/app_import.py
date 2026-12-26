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

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.commands._output import emit_error, emit_json

_KINDS = {
    "mcp": ("MCP servers", "MCP 服务器"), "skill": ("Skills", "技能"), "command": ("Commands", "命令"),
    "plugin": ("Plugins", "插件"), "hook": ("Hooks", "Hook"), "instructions": ("Instructions", "指令"),
    "rule_file": ("Rule files", "规则文件"), "memory": ("Memories", "记忆"), "setting": ("Settings", "设置"),
}
_SETTINGS = {
    "output_style": ("Output style: {}", "输出风格：{}"),
    "active_output_style": ("Use the output style {}", "使用输出风格 {}"),
    "vim_mode": ("Vim mode in the message box", "消息输入框的 Vim 模式"),
    "permission_deny": ("Commands and tools never allowed", "始终禁止的命令和工具"),
    "permission_ask": ("Commands and tools to ask about", "需要询问的命令和工具"),
    "permission_allow": ("Commands and tools allowed without asking", "无需询问即可运行的命令和工具"),
    "permission_mode": ("Default permission mode: {}", "默认权限模式：{}"),
    "model": ("New conversations start on {}", "新对话使用 {}"),
}
_STATES = {"new": ("new", "新"), "present": ("here", "已有"), "taken": ("differs", "不同"), "update": ("update", "更新")}
_LEFT_OUT = {
    "hook_kind": ("hooks for events or of types OpenProgram does not have", "OpenProgram 没有这些 Hook 使用的事件或类型"),
    "plugin": ("plugins with nothing OpenProgram can use", "这些插件中没有 OpenProgram 可以使用的内容"),
    "rule": ("permission rules without a counterpart here", "这些权限规则在这里没有对应的规则"),
}
_UNDONE = {"undone": ("taken back", "已撤销"), "kept": ("changed here since, and kept", "之后在这里改动过，已保留"),
           "gone": ("no longer here", "已不在这里")}
_BROUGHT = {"added": ("added", "已添加"), "updated": ("updated", "已更新")}
#: Copying and starting to index many memories takes a while on a slow disk.
_TIMEOUT = 600.0


def _note(note: dict[str, Any]) -> str:
    return tr(*{
        "renamed": ("another one has this name here; added as {name}", "这里已有同名的另一项，将以 {name} 添加"),
        "own_name": ("OpenProgram uses this name itself; added as {name}", "OpenProgram 自己使用这个名称，将以 {name} 添加"),
        "same_name": ("another one in this list has this name; added as {name}", "列表中的另一项使用这个名称，将以 {name} 添加"),
        "edited": ("the copy here was edited; an update replaces it", "这里的副本被修改过，更新会替换它"),
        "removed_here": ("imported before and removed here", "之前导入过，已在这里移除"),
        "plugin_taken": ("another plugin of this name is installed; uninstall it first", "已安装同名的另一个插件，请先卸载它"),
        "rule_files": ("applies to the files it names", "对它指定的文件生效"),
        "rule_described": ("read when its description fits the task", "描述与任务相符时读取"),
        "replaces": ("replaces the present value {value}", "将替换当前的值 {value}"),
        "cwd": ("was started in {folder}, which has no meaning here; it starts in OpenProgram's own folder",
                "原来在 {folder} 中启动，该位置在这里没有意义；将从 OpenProgram 自己的文件夹启动"),
        "off": ("switched off there, and here", "在原应用中已停用，在这里也停用"),
        "sign_in": ("if it asks for a sign-in, sign in on the MCP page", "如果它要求登录，请在 MCP 页面登录"),
        "extension": ("runs from Claude Desktop's own folder, and stops working when the extension is removed there",
                      "从 Claude Desktop 自己的文件夹运行，在那里移除扩展后将无法使用"),
        "size": ("AGENTS.md grows to {kilobytes} KB; {limit} KB of all instructions reach the model",
                 "AGENTS.md 将增至 {kilobytes} KB；所有指令合计只有 {limit} KB 会发给模型"),
        "rules": ("{shown}", "{shown}"),
    }.get(note["code"], ("", ""))).format(**note, shown=_rules(note))


def _rules(note: dict[str, Any]) -> str:
    if note["code"] != "rules":
        return ""
    left = tr(f"; {note['left_out']} without a counterpart here are not copied",
              f"；{note['left_out']} 条在这里没有对应的规则，未复制") if note["left_out"] else ""
    return ", ".join(note["rules"]) + left


def _title(item: dict[str, Any]) -> str:
    if item["kind"] == "setting":
        return tr(*_SETTINGS.get(item["detail"], ("{}", "{}"))).format(item["name"])
    if item["kind"] == "memory":
        return tr(f"{item['name']} ({item['detail']})", f"{item['name']}（{item['detail']} 条）")
    return f"{item['name']}  {item['detail']}".rstrip()


def _print(items: list[dict[str, Any]], chosen: set[str]) -> None:
    group = ()
    for item in items:
        if (item["app"], item["folder"], item["kind"]) != group:
            group = (item["app"], item["folder"], item["kind"])
            place = f" · {item['folder']}" if item["folder"] else ""
            print(f"\n{item['app_label']}{place} · {tr(*_KINDS[item['kind']])}")
        mark = "*" if item["id"] in chosen else " "
        print(f" {mark} [{terminal.fit(tr(*_STATES[item['state']]), 7, right=True)}] {_title(item)[:110]}")
        print(f"             {item['id']}")
        if item["secrets"]:
            print(tr(f"             secrets: {', '.join(item['secrets'])}", f"             密钥：{'、'.join(item['secrets'])}"))
        if item["missing"]:
            print(tr(f"             no value here: {', '.join(item['missing'])}",
                     f"             这里没有它们的值：{'、'.join(item['missing'])}"))
        if item["same_as"]:
            print(tr(f"             the same as in {item['same_as']}", f"             与 {item['same_as']} 中的相同"))
        for note in _notes(item):
            print(f"             {note}")


def _notes(item: dict[str, Any]) -> list[str]:
    notes = list(filter(None, map(_note, item["notes"])))
    if item["state"] == "present" or item["kind"] == "plugin":
        # A plugin's parts have no note each, and what is here already has none.
        notes += [tr(f"{name['from']} is {name['to']} here", f"{name['from']} 在这里的名称是 {name['to']}") for name in item["renamed"]]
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
            reason = payload.get("error") if isinstance(payload, dict) else ""
            raise RuntimeError(reason or tr(f"the worker answered {code}", f"Worker 返回了 {code}"))
        return payload
    return ask


def _show(ident: str, ask: Any, as_json: bool) -> int:
    from openprogram.operations import app_import

    try:
        item = ask("POST", {"id": ident}, "/preview") if ask else app_import.preview(ident)
    except (LookupError, RuntimeError):
        return emit_error(tr(f"not found: {ident}", f"未找到：{ident}"), as_json=as_json, code=2,
                          hint=tr("openprogram import --list shows the ids", "openprogram import --list 可查看编号"))
    if as_json:
        emit_json(item)
        return 0
    print(f"{_title(item)}\n{item['source']}")
    for note in _notes(item):
        print(f"  {note}")
    for part in item["parts"]:
        print(f"\n--- {part['name']}")
        print(tr(f"({part['bytes']} bytes, not text)", f"（{part['bytes']} 字节，不是文本）") if "bytes" in part
              else part["diff"] or part["text"])
        if part["cut"]:
            print(tr("(shortened)", "（已截短）"))
    if item["more"]:
        print(tr(f"\n{item['more']} more files", f"\n还有 {item['more']} 个文件"))
    return 0


def _show_history(ask: Any, as_json: bool) -> int:
    from openprogram.operations import app_import

    runs = ask("GET", None, "/history")["runs"] if ask else app_import.history()
    if as_json:
        emit_json({"runs": runs})
        return 0
    if not runs:
        print(tr("Nothing has been imported yet.", "还没有导入过内容。"))
    for run in runs:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(run["at"]))
        print(f"{run['id']}  {when}{tr('  undone', '  已撤销') if run['undone_at'] else ''}")
        for row in run["items"]:
            outcome = tr(*(_UNDONE.get(row["undo"]) or _BROUGHT.get(row["status"]) or (row["status"],) * 2))
            here = "".join(tr(f", {name['from']} is {name['to']}", f"，{name['from']} 的名称改为 {name['to']}")
                           for name in row["renamed"]) if not row["undo"] else ""
            print(f"  {row['app_label']} · {tr(*_KINDS[row['kind']])} · {row['name']}{tr(': ', '：')}{outcome}{here}")
        if run["conversations"]:
            print(tr(f"  {run['conversations']} conversations", f"  {run['conversations']} 个对话"))
    return 0


def _undo(run: str, ask: Any, args: Any) -> int:
    from openprogram.operations import app_import

    if not args.yes:
        if args.json or not sys.stdin.isatty():
            return emit_error(tr("nothing was undone", "没有撤销任何内容"), as_json=args.json, code=2,
                              hint=tr("add --yes to undo the import", "加 --yes 撤销这次导入"))
        print(tr("Take back what this import added and restore what it replaced? What was changed here since stays. [y/N] ",
                 "移除这次导入添加的内容，并恢复它替换的内容？之后在这里改动过的会保留。[y/N] "), end="", flush=True)
        if sys.stdin.readline().strip().lower() not in ("y", "yes"):
            return 1
    try:
        outcome = ask("POST", {"run": run}, "/undo") if ask else app_import.undo(run)
    except (LookupError, RuntimeError) as exc:
        return emit_error(said(exc), as_json=args.json)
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
        done = _UNDONE.get(row["status"])
        print(f"  {row['name']}{tr(': ', '：')}"
              + (tr(*done) if done else tr("not taken back: ", "未能撤销：") + row.get("error", "")))
    if outcome["conversations_deleted"] or outcome["conversations_kept"]:
        print(tr(f"  conversations: {outcome['conversations_deleted']} deleted, "
                 f"{outcome['conversations_kept']} that went on here kept",
                 f"  对话：已删除 {outcome['conversations_deleted']} 个，"
                 f"保留 {outcome['conversations_kept']} 个在这里继续过的"))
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
        return emit_error(said(exc), as_json=args.json)
    items = [i for i in found["items"]
             if args.import_from in ("all", i["app"]) and (not args.only or i["kind"] in args.only)]
    if args.items:
        known = {i["id"]: i for i in items}
        unknown = [i for i in args.items if i not in known]
        if unknown:
            return emit_error(tr(f"not found: {', '.join(unknown)}", f"未找到：{'、'.join(unknown)}"), as_json=args.json, code=2,
                              hint=tr("openprogram import --list shows the ids", "openprogram import --list 可查看编号"))
        chosen = [i for i in args.items if known[i]["state"] != "present"]
    else:
        chosen = [i["id"] for i in items if i["suggested"]]
    if args.list_only:
        if args.json:
            emit_json({"items": items, "unreadable": found["unreadable"], "left_out": found["left_out"]})
            return 0
    if not args.json:
        if not items:
            print(tr("Nothing to bring over was found.", "没有找到可以导入的内容。"))
        _print(items, set(chosen))
        for file in found["unreadable"]:
            unread = file["path"] or app_import.APPS.get(file["app"], file["app"])
            print(tr(f"\n[warn] could not read: {unread}", f"\n[警告] 无法读取：{unread}"), file=sys.stderr)
        for row in found["left_out"]:
            if args.import_from in ("all", row["app"]):
                print(tr(f"\n{app_import.APPS[row['app']]}: {row['count']} not listed: ",
                         f"\n{app_import.APPS[row['app']]}：{row['count']} 项未列出：") + tr(*_LEFT_OUT[row["reason"]]))
    if args.list_only:
        return 0
    if not chosen:
        if args.json:
            emit_json({"results": [], "servers": [], "run": ""})
        else:
            print(tr("\nNothing new to import.", "\n没有新内容可以导入。"))
        return 0
    if not args.yes:
        if args.json or not sys.stdin.isatty():
            return emit_error(tr("nothing was imported", "没有导入任何内容"), as_json=args.json, code=2,
                              hint=tr("add --yes to import", "加 --yes 开始导入"))
        with_them = (tr(", with their secrets", "（包含其中的密钥）") if args.with_secrets
                     else tr(", secrets left out", "（不包含密钥）"))
        print(tr(f"\nImport the {len(chosen)} marked with *{with_them}? The other apps' files are not changed. [y/N] ",
                 f"\n导入标有 * 的 {len(chosen)} 项{with_them}？不会改动其他应用的文件。[y/N] "), end="", flush=True)
        if sys.stdin.readline().strip().lower() not in ("y", "yes"):
            return 1
    secrets = chosen if args.with_secrets else []
    try:
        outcome = (ask("POST", {"items": chosen, "with_secrets": secrets}) if ask
                   else app_import.bring(chosen, secrets))
    except RuntimeError as exc:
        return emit_error(said(exc), as_json=args.json)
    results = outcome["results"]
    failed = [r for r in results if r["status"] == "failed"]
    if args.json:
        emit_json(outcome)
        return 1 if failed else 0
    for result in failed:
        print(tr("[error] ", "[错误] ") + f"{result['id']}: {result['error']}", file=sys.stderr)
    names = {i["id"]: i for i in items}
    for result in results:
        item = names.get(result["id"])
        if result["status"] in ("added", "updated") and item and item["kind"] == "mcp" and (
                item["missing"] or item["secrets"] and not secrets):
            needs = list(dict.fromkeys([*item["secrets"], *item["missing"]]))
            print(tr(f"  {result['target']} is switched off until it has {', '.join(needs)} (MCP page).",
                     f"  {result['target']} 已停用，在 MCP 页面填写 {'、'.join(needs)} 后可启用。"))
    for result in results:
        for name in result.get("renamed") or ():
            print(tr(f"  {name['from']} is {name['to']} here.", f"  {name['from']} 在这里的名称是 {name['to']}。"))
    brought = sum(r["status"] in ("added", "updated") for r in results)
    print(tr(f"Imported {brought}.", f"已导入 {brought} 项。"))
    if outcome["run"]:
        print(tr("`openprogram import --undo` takes it back.", "`openprogram import --undo` 可以撤销这次导入。"))
    return 1 if failed else 0
