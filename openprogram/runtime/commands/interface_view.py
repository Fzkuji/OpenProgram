"""``/simple-view [on|off]`` and ``/hide-personal [on|off]``

Both write a setting (``interface.view``, ``interface.hide_personal``) that
the Web page, the desktop App and the terminal interface follow, so one
command changes every open window. Without an argument they toggle. What the
simple view leaves out is decided by each client; the runtime does the same
work in either view.
"""
from __future__ import annotations

from typing import Any

VIEW_SETTING = "interface.view"
HIDE_SETTING = "interface.hide_personal"

SIMPLE_TEXT = ("Simple view on. Steps are told in ordinary words; branches, diffs, tool details, worktrees and "
               "terminals are left out. /simple-view again shows everything.")
FULL_TEXT = "Simple view off. Everything is shown."
HIDDEN_TEXT = ("Personal information hidden: your name, e-mail addresses, account labels and computer names are "
               "covered in every open window. /hide-personal again shows them.")
SHOWN_TEXT = "Personal information shown."

_WORDS = {"on": True, "true": True, "1": True, "off": False, "false": False, "0": False}


def _switch(raw_args: str, usage: str, current: bool) -> bool | dict[str, str]:
    arg = (raw_args or "").strip().lower()
    if arg in ("", "toggle"):
        return not current
    if arg in _WORDS:
        return _WORDS[arg]
    return {"text": f"Usage: {usage} [on|off]. Without an argument it toggles."}


def _write(key: str, value: Any, command: str) -> str | None:
    """Store the setting and tell the open windows; the error to show, if any."""
    from openprogram.host._platform import changes
    from openprogram.state.settings import set_setting

    result = set_setting(key, value)
    if result.get("error"):
        return f"{command}: {result['error']}"
    changes.signal("settings")
    return None


def simple_view_builtin_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    del session_ctx
    from openprogram.state.settings import setting_value

    wanted = _switch(raw_args, "/simple-view", setting_value(VIEW_SETTING) == "simple")
    if isinstance(wanted, dict):
        return wanted
    error = _write(VIEW_SETTING, "simple" if wanted else "full", "/simple-view")
    return {"text": error or (SIMPLE_TEXT if wanted else FULL_TEXT)}


def hide_personal_builtin_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    del session_ctx
    from openprogram.state.settings import setting_value

    wanted = _switch(raw_args, "/hide-personal", bool(setting_value(HIDE_SETTING)))
    if isinstance(wanted, dict):
        return wanted
    error = _write(HIDE_SETTING, wanted, "/hide-personal")
    return {"text": error or (HIDDEN_TEXT if wanted else SHOWN_TEXT)}


__all__ = ["FULL_TEXT", "HIDDEN_TEXT", "HIDE_SETTING", "SHOWN_TEXT", "SIMPLE_TEXT", "VIEW_SETTING",
           "hide_personal_builtin_handler", "simple_view_builtin_handler"]
