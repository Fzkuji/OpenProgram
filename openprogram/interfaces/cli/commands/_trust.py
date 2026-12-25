"""The question before a file of a project may give instructions."""
from __future__ import annotations

import sys


def person_trusts(name: str, path: str, text: str) -> int:
    """Show ``text`` and ask the person at the terminal; 0 when they trust it.

    There is no flag that answers for them: a file is trusted by a person who
    was shown its text."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("Error: trusting a file needs a person at a terminal", file=sys.stderr)
        return 2
    # Raw control characters could hide or rewrite lines of what is shown.
    print("".join(c if c.isprintable() or c in "\n\t" else "\ufffd" for c in text))
    from openprogram.state.store.project import folder_trust

    if scripts := folder_trust.scripts_of(path):
        print(f"\nIt names these files to be run, which are trusted with it as they are now: {folder_trust.visible(', '.join(scripts))}")
    print(f"\n{path}\nEvery conversation of this project may then follow these instructions.")
    try:
        answer = input(f"Trust {name}? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer in ("y", "yes"):
        return 0
    print("Not trusted.")
    return 1
