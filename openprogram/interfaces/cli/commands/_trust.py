"""The question before a file of a project may give instructions."""
from __future__ import annotations

import sys

from openprogram.host._platform.language import tr


def person_trusts(name: str, path: str, text: str) -> int:
    """Show ``text`` and ask the person at the terminal; 0 when they trust it.

    There is no flag that answers for them: a file is trusted by a person who
    was shown its text."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(tr("Error: trusting a file needs a person at a terminal", "错误：信任文件需要有人在终端前确认"), file=sys.stderr)
        return 2
    # Raw control characters could hide or rewrite lines of what is shown.
    print("".join(c if c.isprintable() or c in "\n\t" else "\ufffd" for c in text))
    from openprogram.state.store.project import folder_trust

    if scripts := folder_trust.scripts_of(path):
        named = folder_trust.visible(", ".join(scripts))
        print(tr(f"\nIt names these files to be run, which are trusted with it as they are now: {named}",
                 f"\n它指定运行以下文件，这些文件会按当前内容一并信任：{named}"))
    print(tr(f"\n{path}\nEvery conversation of this project may then follow these instructions.",
             f"\n{path}\n信任后，此项目的每个对话都可以遵循这些指令。"))
    try:
        answer = input(tr(f"Trust {name}? [y/N] ", f"信任 {name}？[y/N] ")).strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer in ("y", "yes"):
        return 0
    print(tr("Not trusted.", "未信任。"))
    return 1
