"""The person's keyboard shortcuts: ``<state dir>/keybindings.json``.

One file for every surface. The terminal UI reads it directly
(``apps/cli/src/keybindings/resolve.ts``); the Web UI and the desktop App
read and write it through the Worker (``GET`` / ``PUT /api/keybindings``,
``interfaces/server/routes/settings/keybindings.py``); ``/keybindings``
shows and edits it in text (``runtime/commands/keybindings.py``).

The file is a flat object of action id to keys::

    { "app.commandPalette": "mod+p", "chat.find": ["mod+f", "ctrl+s"],
      "input.queue": "none", "tabs.reopen": "mod+k mod+t" }

The actions are declared once in ``keybinding_actions.json`` beside this
module. How keys resolve (defaults, the person's keys winning, conflicts)
is ``apps/web/lib/keybindings/core.ts``, which every surface runs; this
module only reads, checks and writes the file. A write changes the given
entries and keeps every other one, so a surface never drops another's.
Design: docs/reference/design/ui/keybindings.html.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

FILE_NAME = "keybindings.json"

_MODIFIERS = {
    "mod", "ctrl", "control", "alt", "option", "opt", "meta",
    "shift", "cmd", "command", "super", "win",
}
_NAMED = {
    "escape", "esc", "enter", "return", "tab", "space", "backspace", "delete", "del",
    "insert", "ins", "up", "down", "left", "right", "home", "end", "pageup", "pgup",
    "pagedown", "pgdn", "arrowup", "arrowdown", "arrowleft", "arrowright", "plus", "minus",
    *(f"f{n}" for n in range(1, 25)),
}


class KeybindingsError(ValueError):
    """A change the file cannot take, or a file that cannot be read."""


@lru_cache(maxsize=1)
def catalog() -> dict[str, Any]:
    """The action table every surface shares."""
    path = Path(__file__).with_name("keybinding_actions.json")
    return json.loads(path.read_text(encoding="utf-8"))


def actions() -> dict[str, dict[str, Any]]:
    return {action["id"]: action for action in catalog()["actions"]}


def keybindings_path() -> Path:
    from openprogram.state.paths import get_state_dir

    return get_state_dir() / FILE_NAME


def stroke_ok(text: str) -> bool:
    """Whether one key (``mod+shift+t``, ``?``, ``mod++``) can be read."""
    text = text.strip().lower()
    if not text:
        return False
    if text == "+":
        return True
    if text.endswith("++"):
        parts = [*text[:-2].split("+"), "+"]
    else:
        parts = text.split("+")
    *mods, key = parts
    if any(mod not in _MODIFIERS for mod in mods):
        return False
    return key in _NAMED or len(key) == 1


def sequence_ok(text: str) -> bool:
    """One key, or a chord of two separated by a space."""
    steps = text.split()
    return 1 <= len(steps) <= 2 and all(stroke_ok(step) for step in steps)


def _check_value(action_id: str, value: Any) -> str | list[str]:
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not all(isinstance(v, str) for v in items):
        raise KeybindingsError(f'"{action_id}" needs a key, a list of keys, or "none"')
    for item in items:
        if item.strip().lower() != "none" and not sequence_ok(item):
            raise KeybindingsError(f'"{action_id}": cannot read key "{item}"')
    return value


def _parse(raw: bytes | None, path: Path) -> dict[str, Any]:
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode("utf-8-sig") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise KeybindingsError(f"{path} is not valid JSON ({exc}); fix or remove it first") from exc
    if not isinstance(data, dict):
        raise KeybindingsError(f"{path} must hold one object of action → key")
    return data


def read_overrides(path: Path | None = None) -> dict[str, Any]:
    """The file's object (``{}`` when there is none). Raises
    :class:`KeybindingsError` when it cannot be read."""
    path = path or keybindings_path()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = None
    return _parse(raw, path)


def update_overrides(changes: Mapping[str, Any], path: Path | None = None) -> dict[str, Any]:
    """Set (a value) or remove (``None``) the given entries and keep the
    rest; returns the file's new object. An unreadable file is never
    overwritten."""
    path = path or keybindings_path()
    known = actions()
    checked: dict[str, Any] = {}
    for action_id, value in changes.items():
        action = known.get(action_id)
        if action is None:
            raise KeybindingsError(f'unknown action "{action_id}"')
        if action.get("reserved"):
            raise KeybindingsError(f'"{action_id}" cannot be changed')
        checked[action_id] = None if value is None else _check_value(action_id, value)

    result: dict[str, Any] = {}

    def update(raw: bytes | None) -> bytes:
        data = _parse(raw, path)
        for action_id, value in checked.items():
            if value is None:
                data.pop(action_id, None)
            else:
                data[action_id] = value
        result.clear()
        result.update(data)
        return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    read_overrides(path)  # refuse an unreadable file before taking the lock
    path.parent.mkdir(parents=True, exist_ok=True)
    from openprogram.state.private_files import PrivateAtomicWriteError, _private_atomic_update

    try:
        _private_atomic_update(path, update, root=path.parent)
    except PrivateAtomicWriteError as exc:
        if isinstance(exc.__cause__, KeybindingsError):
            raise exc.__cause__ from None
        raise
    return result


def view(path: Path | None = None) -> dict[str, Any]:
    """What ``GET /api/keybindings`` answers: the file and its object."""
    path = path or keybindings_path()
    overrides = read_overrides(path)
    return {
        "path": str(path),
        "overrides": {k: v for k, v in overrides.items() if not k.startswith("$")},
    }


__all__ = [
    "FILE_NAME", "KeybindingsError", "actions", "catalog", "keybindings_path",
    "read_overrides", "sequence_ok", "stroke_ok", "update_overrides", "view",
]
