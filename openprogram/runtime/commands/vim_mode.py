"""``/vim [on|off]``: Vim keybindings for the prompt input

The command writes the ``editor.vim_mode`` setting; the TUI and the Web
composer follow that setting, so one ``/vim`` turns Vim mode on or off in
every open input. With no argument it toggles. The editing itself lives in
``apps/web/lib/vim/vim.ts``, which both inputs share.
"""
from __future__ import annotations

from typing import Any

SETTING = "editor.vim_mode"
_ON = {"on", "vim", "true", "1"}
_OFF = {"off", "normal", "false", "0"}

ON_TEXT = ("Vim mode on. The input starts in INSERT mode; Esc switches to NORMAL, "
           "i returns to INSERT, Enter sends from either. /vim again turns it off.")
OFF_TEXT = "Vim mode off. The input edits as usual."


def vim_builtin_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    del session_ctx
    from openprogram.state.settings import set_setting, setting_value

    arg = (raw_args or "").strip().lower()
    if arg in ("", "toggle"):
        wanted = not bool(setting_value(SETTING))
    elif arg in _ON:
        wanted = True
    elif arg in _OFF:
        wanted = False
    else:
        return {"text": "Usage: /vim [on|off]. Without an argument it toggles."}
    result = set_setting(SETTING, wanted)
    if result.get("error"):
        return {"text": f"/vim: {result['error']}"}
    # Open inputs read the setting again now rather than when the
    # config-file watcher notices the write.
    from openprogram.host._platform import changes

    changes.signal("settings")
    return {"text": ON_TEXT if wanted else OFF_TEXT}


__all__ = ["OFF_TEXT", "ON_TEXT", "SETTING", "vim_builtin_handler"]
