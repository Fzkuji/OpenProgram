"""``openprogram terminal-setup`` — Shift+Enter for the terminal this runs in.

Lists what it would change; ``--apply`` makes the changes after backing each
file up (:mod:`openprogram.host.terminal_setup`).
"""
from __future__ import annotations

import sys

from openprogram.host._platform.language import tr


def cmd_terminal_setup(args) -> int:
    from openprogram.host.terminal_setup import run

    again = "openprogram terminal-setup --apply" + (f" --terminal {args.terminal}" if args.terminal else "")
    code, text = run(apply_changes=bool(args.apply), terminal=args.terminal,
                     apply_hint=tr(f"Run `{again}` to make these changes.", f"运行 `{again}` 进行这些更改。"))
    print(text, file=sys.stderr if code else sys.stdout)
    return code
