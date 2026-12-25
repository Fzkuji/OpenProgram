"""``/terminal-setup [apply] [TERMINAL]``: Shift+Enter for the terminal OpenProgram runs in.

It changes the settings of the person's terminal, so it runs where that
terminal is: the Rich REPL passes its environment as ``terminal_env``, and the
Ink TUI runs ``openprogram terminal-setup`` itself with its own environment. A
surface with no terminal (the Web UI) is told where to run it. Without
``apply`` it only lists the changes (:mod:`openprogram.host.terminal_setup`).
"""
from __future__ import annotations

from typing import Any

from openprogram.host._platform.language import tr


def terminal_setup_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    env = session_ctx.get("terminal_env")
    if not env:
        return {"text": tr("/terminal-setup changes the settings of the terminal you run OpenProgram in, "
                           "so run it there: /terminal-setup in the terminal UI, or `openprogram terminal-setup`.",
                           "/terminal-setup 会更改你运行 OpenProgram 的终端的设置，请在那里运行："
                           "终端界面中的 /terminal-setup，或 `openprogram terminal-setup`。")}
    from openprogram.host.terminal_setup import run

    words = str(raw_args or "").split()
    apply_changes = any(word in ("apply", "--apply") for word in words)
    names = [word for word in words if word not in ("apply", "--apply")]
    _code, text = run(apply_changes=apply_changes, terminal=names[0] if names else None, env=env,
                      apply_hint=tr("Run /terminal-setup apply to make these changes.", "运行 /terminal-setup apply 进行这些更改。"))
    return {"text": text}
