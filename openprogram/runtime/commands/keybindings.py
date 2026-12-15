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

USAGE = ("Usage: /keybindings [set ACTION KEYS | add ACTION KEYS | remove ACTION | reset ACTION|all]. "
         "KEYS is like mod+shift+t, or a chord: mod+k mod+s.")


def _listing() -> str:
    from openprogram.state.user import keybindings as kb

    path = kb.keybindings_path()
    overrides = {k: v for k, v in kb.read_overrides(path).items() if not k.startswith("$")}
    lines = [f"Keyboard shortcuts: {path}"]
    if not overrides:
        lines.append("Every action has its default keys.")
    else:
        lines.append(f"{len(overrides)} changed:")
        titles = {a["id"]: a["title"]["en"] for a in kb.catalog()["actions"]}
        for action_id, value in sorted(overrides.items()):
            keys = ", ".join(value) if isinstance(value, list) else value
            lines.append(f"  {action_id} = {keys}" + (f"  ({titles[action_id]})" if action_id in titles else ""))
    lines.append("Change them in Settings → Keyboard shortcuts, in the terminal UI's /keybindings list, "
                 "or here: " + USAGE.removeprefix("Usage: "))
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
            current = kb.read_overrides()
            kb.update_overrides({k: None for k in current if not k.startswith("$")})
            text = "Every shortcut is back to its default."
        elif verb in ("set", "add") and len(rest) >= 2:
            action_id, keys = rest[0], " ".join(rest[1:])
            if verb == "add":
                current = kb.read_overrides().get(action_id)
                if current is None:
                    action = kb.actions().get(action_id)
                    current = list(action["keys"]) if action else []
                existing = [current] if isinstance(current, str) else list(current)
                value: Any = [k for k in existing if k.strip().lower() != "none"] + [keys]
            else:
                value = keys
            kb.update_overrides({action_id: value})
            text = f"{action_id} = {keys if verb == 'set' else ', '.join(value)}"
        elif verb == "remove" and len(rest) == 1:
            kb.update_overrides({rest[0]: "none"})
            text = f"{rest[0]} has no key now."
        elif verb == "reset" and len(rest) == 1:
            kb.update_overrides({rest[0]: None})
            text = f"{rest[0]} is back to its default keys."
        else:
            return {"text": USAGE}
    except kb.KeybindingsError as exc:
        return {"text": f"/keybindings: {exc}"}
    from openprogram.host._platform import changes

    changes.signal("settings", "keybindings")
    return {"text": text}


__all__ = ["USAGE", "keybindings_builtin_handler"]
