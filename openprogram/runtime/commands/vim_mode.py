"""``/vim [on|off]``: Vim keybindings for the prompt input

The command writes the ``editor.vim_mode`` setting; the TUI and the Web
composer follow that setting, so one ``/vim`` turns Vim mode on or off in
every open input. With no argument it toggles. The editing itself lives in
``apps/web/lib/vim/vim.ts``, which both inputs share.
"""
from __future__ import annotations

from typing import Any

from openprogram.host._platform.language import tr

SETTING = "editor.vim_mode"
_ON = {"on", "vim", "true", "1"}
_OFF = {"off", "normal", "false", "0"}

ON_TEXT = ("Vim mode on. The input starts in INSERT mode; Esc switches to NORMAL, "
           "i returns to INSERT, Enter sends from either. /vim again turns it off.")
ON_ZH = "已打开 Vim 模式。输入框从 INSERT 模式开始；Esc 切换到 NORMAL，i 返回 INSERT，两种模式下都用 Enter 发送。再次输入 /vim 关闭。"
OFF_TEXT = "Vim mode off. The input edits as usual."
OFF_ZH = "已关闭 Vim 模式，输入框恢复普通编辑。"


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
        return {"text": tr("Usage: /vim [on|off]. Without an argument it toggles.", "用法：/vim [on|off]。不带参数时切换。")}
    result = set_setting(SETTING, wanted)
    if result.get("error"):
        return {"text": f"/vim: {result['error']}"}
    # Open inputs read the setting again now rather than when the
    # config-file watcher notices the write.
    from openprogram.host._platform import changes

    changes.signal("settings")
    return {"text": tr(ON_TEXT, ON_ZH) if wanted else tr(OFF_TEXT, OFF_ZH)}


__all__ = ["OFF_TEXT", "ON_TEXT", "SETTING", "vim_builtin_handler"]
