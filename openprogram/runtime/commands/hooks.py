"""``/hooks``: the commands that run at an event (the setting ``hooks``), listed, switched and removed.

The Hooks page of the settings adds and edits them; this is the same list in
every client that has a message box, the terminal first of all.
"""
from __future__ import annotations

from typing import Any

from openprogram.runtime.events.claude_hooks import CLAUDE_EVENTS

_USAGE = "Usage: /hooks [on N | off N | remove N], N a number of the list."
_DONE = {"on": "Switched on.", "off": "Switched off.", "remove": "Removed."}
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
    off = "  (off)" if entry.get("enabled") is False else ""
    return f"{number}. {' · '.join(str(part) for part in parts if part)}: {what[:200]}{'…' if len(what) > 200 else ''}{off}"


def _listing() -> str:
    from openprogram.state.secrets.removal import remove_secrets

    entries = _entries()
    if not entries:
        return ("No hook is set. Settings > Hooks adds one, and /import brings over those of Claude Code, Codex and "
                "Cursor.")
    lines = [_shown(number, event, entry) for number, (event, _at, entry) in enumerate(entries, 1)]
    return remove_secrets("\n".join([*lines, "", "/hooks off N switches one off, /hooks on N on, /hooks remove N "
                                     "deletes it. Settings > Hooks edits them."]))


def hooks_builtin_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    from openprogram.host._platform import changes
    from openprogram.state.settings import set_setting, setting_value

    if (session_ctx or {}).get("scoped"):
        return {"text": "Only the owner of this computer can see and change its hooks."}
    words = raw_args.split()
    if not words:
        return {"text": _listing()}
    if len(words) != 2 or words[0].lower() not in ("on", "off", "remove") or not words[1].isdecimal():
        return {"text": _USAGE}
    do, entries = words[0].lower(), _entries()
    number = int(words[1])
    if not 1 <= number <= len(entries):
        return {"text": f"There is no hook {number}.\n\n{_listing()}"}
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
    return {"text": f"{_DONE[do]}\n\n{_listing()}"}


__all__ = ["hooks_builtin_handler"]
