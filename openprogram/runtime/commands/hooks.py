"""``/hooks``: the commands that run at an event (the setting ``hooks``), listed, switched, removed and dry-run tested.

The Hooks page of the settings adds and edits them; this is the same list in
every client that has a message box, the terminal first of all.
"""
from __future__ import annotations

import json
import re
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.runtime.events.claude_hooks import CLAUDE_EVENTS

_USAGE = "Usage: /hooks [on N | off N | remove N | test <event> [tool] [args_json] [--execute]], N a number of the list."
_USAGE_ZH = "用法：/hooks [on N | off N | remove N | test <事件> [工具] [args_json] [--execute]]，N 是列表中的序号。"
_DONE = {"on": ("Switched on.", "已开启。"), "off": ("Switched off.", "已关闭。"), "remove": ("Removed.", "已移除。")}
_NAMES = {event: name for name, event in CLAUDE_EVENTS.items()}


def _entries() -> list[tuple[str, int, dict[str, Any]]]:
    """Every entry with its event and its place there, in the order of the setting."""
    from openprogram.state.settings import setting_value

    hooks = setting_value("hooks")
    return [(event, at, entry) for event, listed in (hooks.items() if isinstance(hooks, dict) else ())
            for at, entry in enumerate(listed if isinstance(listed, list) else ()) if isinstance(entry, dict)]


def _shown(number: int, event: str, entry: dict[str, Any]) -> str:
    what = " ".join([str(entry.get("command") or entry.get("url") or entry.get("prompt") or ""),
                     *map(str, entry.get("args") or ())])
    what = " ".join(what.split())
    parts = [entry.get("cursor_event") or _NAMES.get(event, event), entry.get("matcher"), entry.get("if")]
    off = tr("  (off)", "（已关闭）") if entry.get("enabled") is False else ""
    return f"{number}. {' · '.join(str(part) for part in parts if part)}: {what[:200]}{'…' if len(what) > 200 else ''}{off}"


def _listing() -> str:
    from openprogram.state.secrets.removal import remove_secrets

    entries = _entries()
    if not entries:
        return tr("No hook is set. Settings > Hooks adds one, and /import brings over those of Claude Code, Codex and "
                  "Cursor.",
                  "没有设置 Hook。可以在“设置 > Hooks”中添加，/import 可以导入 Claude Code、Codex 和 Cursor 的 Hook。")
    lines = [_shown(number, event, entry) for number, (event, _at, entry) in enumerate(entries, 1)]
    return remove_secrets("\n".join([*lines, "", tr(
        "/hooks off N switches one off, /hooks on N on, /hooks remove N deletes it, /hooks test <event> [tool] dry-runs matching hooks.",
        "/hooks off N 关闭一个，/hooks on N 开启，/hooks remove N 删除，/hooks test <事件> [工具] 预检匹配的 Hook。")]))


def _parse_test_args(rest: str) -> tuple[str, str, dict[str, Any], bool, str | None, str | None]:
    """Parse ``<event> [tool] [args_json] [--execute] [--cwd PATH]``."""
    text = (rest or "").strip()
    if not text:
        return "", "", {}, False, None, tr("Usage: /hooks test <event> [tool] [args_json] [--execute]",
                                           "用法：/hooks test <事件> [工具] [args_json] [--execute]")
    execute = False
    cwd_override: str | None = None

    # Extract trailing/embedded JSON object first if present so spaces inside JSON stay intact.
    args_dict: dict[str, Any] = {}
    brace = text.find("{")
    if brace >= 0:
        decoder = json.JSONDecoder()
        try:
            obj, end = decoder.raw_decode(text, brace)
        except ValueError as exc:
            return "", "", {}, False, None, tr(f"Invalid JSON arguments: {exc}", f"JSON 参数无效：{exc}")
        if not isinstance(obj, dict):
            return "", "", {}, False, None, tr("Arguments JSON must be an object.", "JSON 参数必须是对象。")
        args_dict = obj
        left, right = brace, end
        if left > 0 and right < len(text) and text[left - 1] in ("'", '"') and text[right] == text[left - 1]:
            left -= 1
            right += 1
        text = (text[:left] + " " + text[right:]).strip()

    tokens = text.split()
    positional: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--execute":
            execute = True
            i += 1
        elif tok == "--cwd" and i + 1 < len(tokens):
            cwd_override = tokens[i + 1]
            i += 2
        elif tok.startswith("--cwd="):
            cwd_override = tok.split("=", 1)[1]
            i += 1
        elif tok.startswith("--"):
            return "", "", {}, False, None, tr(f"Unknown option: {tok}", f"未知选项：{tok}")
        else:
            positional.append(tok)
            i += 1
    if not positional:
        return "", "", {}, False, None, tr("Usage: /hooks test <event> [tool] [args_json] [--execute]",
                                           "用法：/hooks test <事件> [工具] [args_json] [--execute]")
    event_name = positional[0]
    tool_name = positional[1] if len(positional) >= 2 else ""
    if len(positional) > 2:
        # Handle unquoted non-brace trailing text cleanly.
        return "", "", {}, False, None, tr(
            "Too many arguments. Pass tool arguments as a JSON object, e.g. /hooks test PreToolUse bash {\"command\":\"ls\"}.",
            "参数过多。请以 JSON 对象传入工具参数，例如 /hooks test PreToolUse bash {\"command\":\"ls\"}。",
        )
    return event_name, tool_name, args_dict, execute, cwd_override, None


def _run_hooks_test(session_ctx: dict[str, Any], rest: str) -> dict[str, str]:
    from openprogram.host import runtime_facts
    from openprogram.runtime.events.hook_tester import dry_run_hooks

    event_name, tool_name, args_dict, execute, cwd_override, error = _parse_test_args(rest)
    if error:
        return {"text": error}
    session_id = str((session_ctx or {}).get("session_id") or "")
    cwd = cwd_override or (session_ctx or {}).get("cwd")
    if not cwd and session_id:
        try:
            cwd = runtime_facts.session_workdir(session_id)
        except Exception:
            cwd = None
    report = dry_run_hooks(
        event_name,
        tool_name=tool_name,
        args=args_dict,
        cwd=cwd,
        session_id=session_id,
        execute=execute,
    )
    return {"text": str(report.get("markdown") or "")}


def hooks_builtin_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    from openprogram.host._platform import changes
    from openprogram.state.settings import set_setting, setting_value

    if (session_ctx or {}).get("scoped"):
        return {"text": tr("Only the owner of this computer can see and change its hooks.",
                           "只有这台电脑的所有者可以查看和更改 Hook。")}
    stripped = (raw_args or "").strip()
    if not stripped:
        return {"text": _listing()}
    head_match = re.match(r"(\S+)(?:\s+(.*))?\Z", stripped, re.DOTALL)
    head = head_match[1].lower() if head_match else ""
    tail = (head_match[2] or "") if head_match else ""
    if head == "test":
        return _run_hooks_test(session_ctx, tail)

    words = stripped.split()
    if len(words) != 2 or words[0].lower() not in ("on", "off", "remove") or not words[1].isdecimal():
        return {"text": tr(_USAGE, _USAGE_ZH)}
    do, entries = words[0].lower(), _entries()
    number = int(words[1])
    if not 1 <= number <= len(entries):
        return {"text": tr(f"There is no hook {number}.", f"没有序号为 {number} 的 Hook。") + f"\n\n{_listing()}"}
    event, at, entry = entries[number - 1]
    hooks = {name: list(listed) for name, listed in setting_value("hooks").items()}
    if do == "remove":
        del hooks[event][at]
        if not hooks[event]:
            del hooks[event]
    else:
        plain = {key: value for key, value in entry.items() if key != "enabled"}
        hooks[event][at] = plain if do == "on" else {**plain, "enabled": False}
    result = set_setting("hooks", hooks)
    if result.get("error"):
        return {"text": f"/hooks: {result['error']}"}
    changes.signal("settings")
    return {"text": f"{tr(*_DONE[do])}\n\n{_listing()}"}


__all__ = ["hooks_builtin_handler"]
