"""``/import`` in a conversation: what other agents on this computer have, brought over from there.

``/import`` lists what is new, ``/import all`` or ``/import <app>`` brings
over what the settings page ticks, without secrets, ``/import history``
lists the imports and ``/import undo`` takes the last one back.
"""
from __future__ import annotations

import time
from collections import Counter
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.operations import import_loading

from .found import APPS

_KINDS = {
    "mcp": ("MCP server", "MCP servers"), "skill": ("skill", "skills"), "command": ("command", "commands"),
    "plugin": ("plugin", "plugins"), "hook": ("hook", "hooks"), "instructions": ("instruction file", "instruction files"),
    "rule_file": ("rule file", "rule files"), "memory": ("memory file", "memory files"), "setting": ("setting", "settings"),
}
_KINDS_ZH = {
    "mcp": "个 MCP 服务器", "skill": "个 Skill", "command": "个命令", "plugin": "个插件", "hook": "个 Hook",
    "instructions": "个指令文件", "rule_file": "个规则文件", "memory": "个记忆文件", "setting": "项设置",
}


def counted(items: list[dict[str, Any]]) -> str:
    kinds = Counter(item["kind"] for item in items)
    return tr(", ", "、").join(tr(f"{kinds[kind]} {words[kinds[kind] != 1]}", f"{kinds[kind]} {_KINDS_ZH[kind]}")
                              for kind, words in _KINDS.items() if kinds[kind])


def renames(rows: list[dict[str, Any]], words: str) -> list[str]:
    """A line for each thing among ``rows`` that has another name here; ``words`` joins the two."""
    return [f"{name['from']} {words.format(name['to'])}{tr('.', '。')}" for row in rows for name in row.get("renamed") or ()]


def _listing(items: list[dict[str, Any]]) -> str:
    lines = []
    for app, label in APPS.items():
        new = [i for i in items if i["app"] == app and i["state"] != "present"]
        if new:
            ticked = [i for i in new if i["suggested"]]
            lines.append(tr(f"{label} ({app}): {counted(new)}", f"{label}（{app}）：{counted(new)}")
                         + (tr(f"; {len(ticked)} would be imported", f"；将导入其中 {len(ticked)} 项") if ticked
                            else tr("; none is imported without being chosen", "；需要先选择才会导入")))
            lines += [f"  {line}" for line in renames(ticked, tr("is added as {}: the name is in use", "的名称已被使用，将添加为 {}"))]
    if not lines:
        return tr("Nothing new to import from the other agents on this computer.", "这台电脑上的其他 Agent 没有新内容可以导入。")
    return "\n".join([*lines, "", tr("/import all brings over what is new, /import APP that of one app, without secrets. "
                                     "Settings > Import shows each item, with a preview.",
                                     "/import all 导入所有新内容，/import APP 只导入一个 App 的，都不包含密钥。"
                                     "“设置”的“导入”页显示每一项及其预览。")])


def _outcome(outcome: dict[str, Any]) -> str:
    done = [r for r in outcome["results"] if r["status"] in ("added", "updated")]
    failed = [r for r in outcome["results"] if r["status"] == "failed"]
    lines = [tr(f"Imported {counted(done)}.", f"已导入 {counted(done)}。") if done else tr("Nothing was imported.", "没有导入任何内容。")]
    lines += renames(done, tr("is {} here", "在这里的名称是 {}"))
    lines += [tr("Not imported: ", "未导入：") + f"{r.get('name') or r['id']}: {r['error']}" for r in failed]
    if outcome["run"]:
        lines.append(tr("/import undo takes it back.", "/import undo 可以撤销。"))
    return "\n".join(lines)


def _history(runs: list[dict[str, Any]]) -> str:
    if not runs:
        return tr("Nothing has been imported yet.", "还没有导入过内容。")
    return "\n".join(
        f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(run['at']))}  "
        f"{counted(run['items']) or tr('conversations', '对话')}{tr(' (undone)', '（已撤销）') if run['undone_at'] else ''}" for run in runs)


def undone(outcome: dict[str, Any]) -> str:
    said = Counter(r["status"] for r in outcome["results"])
    lines = [tr(f"Taken back: {said['undone']}.", f"已撤销 {said['undone']} 项。")]
    for status, words in (("kept", tr("changed here since, and kept", "之后在这里修改过，已保留")), ("gone", tr("no longer here", "已不存在"))):
        names = [r["name"] for r in outcome["results"] if r["status"] == status]
        if names:
            lines.append(tr(f"{', '.join(names)}: {words}.", f"{'、'.join(names)}：{words}。"))
    lines += [tr("Not taken back: ", "未能撤销：") + f"{r['name']}: {r.get('error', '')}" for r in outcome["results"] if r["status"] == "failed"]
    return "\n".join(lines)


def import_command(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    from . import bring, history, scan
    from .bringing import undo

    if (session_ctx or {}).get("scoped"):
        return {"text": tr("Only the owner of this computer can import its other agents' setup.",
                           "只有这台电脑的主人可以导入其他 Agent 的设置。")}
    word = " ".join(raw_args.split()).lower()
    if word == "history":
        return {"text": _history(history())}
    if word == "undo":
        try:
            outcome = undo()
        except LookupError:
            return {"text": tr("There is no import to undo.", "没有可以撤销的导入。")}
        import_loading.load(outcome)
        return {"text": undone(outcome)}
    if word and word != "all" and word not in APPS:
        return {"text": tr("Usage: /import [all | APP | history | undo], APP one of ", "用法：/import [all | APP | history | undo]，APP 是以下之一：")
                + ", ".join(APPS) + tr(".", "。")}
    items = scan()["items"]
    if not word:
        return {"text": _listing(items)}
    chosen = [i["id"] for i in items if i["suggested"] and word in ("all", i["app"])]
    if not chosen:
        return {"text": tr("Nothing new is ticked there. Settings > Import shows what can be chosen.",
                           "那里没有默认选中的新内容。“设置”的“导入”页可以逐项选择。")}
    outcome = bring(chosen)
    import_loading.load(outcome)
    return {"text": _outcome(outcome)}
