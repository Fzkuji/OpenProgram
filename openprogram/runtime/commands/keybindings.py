"""``/keybindings``: show or change keyboard shortcuts

The person's shortcuts are one file, ``<state dir>/keybindings.json``,
which the Web UI, the desktop App and the terminal UI all read
(:mod:`openprogram.state.user.keybindings`). The Web composer opens Settings →
Keyboard shortcuts for this command and the terminal UI opens its own
list, where a key is recorded by pressing it; this shared handler answers
everywhere else (a channel, the REPL) in text:

    /keybindings                         the file and what it changes
    /keybindings set ACTION KEYS         KEYS replaces the action's keys
    /keybindings add ACTION KEYS         KEYS joins them
    /keybindings remove ACTION           the action has no key
    /keybindings reset ACTION | all      back to the defaults

KEYS is one key such as ``mod+shift+t`` (``mod`` is ⌘ on macOS, Ctrl
elsewhere) or a chord of two, ``mod+k mod+s``.
"""
from __future__ import annotations

from typing import Any

from openprogram.host._platform.language import current, tr

USAGE = ("Usage: /keybindings [set ACTION KEYS | add ACTION KEYS | remove ACTION | reset ACTION|all]. "
         "KEYS is like mod+shift+t, or a chord: mod+k mod+s.")
USAGE_ZH = ("用法：/keybindings [set 操作 按键 | add 操作 按键 | remove 操作 | reset 操作|all]。"
            "按键的写法如 mod+shift+t，或组合键：mod+k mod+s。")


def _listing() -> str:
    from openprogram.state.user import keybindings as kb

    path = kb.keybindings_path()
    overrides = {k: v for k, v in kb.read_overrides(path).items() if not k.startswith("$")}
    lines = [tr(f"Keyboard shortcuts: {path}", f"键盘快捷键：{path}")]
    if not overrides:
        lines.append(tr("Every action has its default keys.", "所有操作都使用默认按键。"))
    else:
        lines.append(tr(f"{len(overrides)} changed:", f"已更改 {len(overrides)} 个："))
        titles = {a["id"]: a["title"][current()] for a in kb.catalog()["actions"]}
        for action_id, value in sorted(overrides.items()):
            keys = ", ".join(value) if isinstance(value, list) else value
            lines.append(f"  {action_id} = {keys}" + (f"  ({titles[action_id]})" if action_id in titles else ""))
    lines.append(tr("Change them in Settings → Keyboard shortcuts, in the terminal UI's /keybindings list, "
                    "or here: " + USAGE.removeprefix("Usage: "),
                    "可以在“设置 → 键盘快捷键”、终端界面的 /keybindings 列表中更改，或在这里："
                    + USAGE_ZH.removeprefix("用法：")))
    return "\n".join(lines)


def keybindings_builtin_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    del session_ctx
    from openprogram.state.user import keybindings as kb

    words = (raw_args or "").split()
    try:
        if not words or words[0].lower() in ("list", "show"):
            return {"text": _listing()}
        verb, rest = words[0].lower(), words[1:]
        if verb == "reset" and rest == ["all"]:
            kb.update_overrides({k: None for k in kb.read_overrides() if not k.startswith("$")})
            text = tr("Every shortcut is back to its default.", "所有快捷键已恢复默认。")
        elif verb in ("set", "add") and len(rest) >= 2:
            action_id, keys = rest[0], " ".join(rest[1:])
            if verb == "add":
                held = kb.read_overrides().get(action_id)
                if held is None:
                    action = kb.actions().get(action_id)
                    held = list(action["keys"]) if action else []
                existing = [held] if isinstance(held, str) else list(held)
                value: Any = [k for k in existing if k.strip().lower() != "none"] + [keys]
            else:
                value = keys
            kb.update_overrides({action_id: value})
            text = f"{action_id} = {keys if verb == 'set' else ', '.join(value)}"
        elif verb == "remove" and len(rest) == 1:
            kb.update_overrides({rest[0]: "none"})
            text = tr(f"{rest[0]} has no key now.", f"{rest[0]} 现在没有按键。")
        elif verb == "reset" and len(rest) == 1:
            kb.update_overrides({rest[0]: None})
            text = tr(f"{rest[0]} is back to its default keys.", f"{rest[0]} 已恢复默认按键。")
        else:
            return {"text": tr(USAGE, USAGE_ZH)}
    except kb.KeybindingsError as exc:
        return {"text": f"/keybindings: {exc}"}
    from openprogram.host._platform import changes

    changes.signal("settings", "keybindings")
    return {"text": text}


__all__ = ["USAGE", "keybindings_builtin_handler"]
