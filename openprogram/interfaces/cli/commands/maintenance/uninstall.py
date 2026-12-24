"""``openprogram uninstall``: asks whether to keep the data, and keeps it unless told otherwise."""
from __future__ import annotations

import os
import sys


def _count(folder) -> int:
    try:
        return sum(1 for entry in os.scandir(folder) if not entry.name.startswith("."))
    except OSError:
        return 0


def _what_is_in(found) -> str:
    """What deleting the data takes away, in words."""
    conversations = _count(found.state / "conversations")
    held = [f"{conversations} conversation{'s' * (conversations != 1)} with {'their' if conversations != 1 else 'its'} files",
            "Memory", "settings",
            "sign-ins and keys", "installed programs", "the backups in it"]
    worktrees = _count(found.state / "worktrees")
    if worktrees:
        held.append(f"{worktrees} Git worktree{'s' * (worktrees != 1)} of agents with changes that may be nowhere else")
    return ", ".join(held)


def _ask(question: str) -> str:
    return input(question).strip().lower()


def cmd_uninstall(args) -> int:
    from openprogram.interfaces.cli import terminal
    from openprogram.operations.storage import uninstall

    found = uninstall.look()
    asks = terminal.is_tty(sys.stdin)
    if not asks and not args.yes:
        print("Nothing was removed. Add --yes to uninstall without being asked; the data is kept unless "
              "--remove-data is given too.", file=sys.stderr)
        return 2
    if found.app_open:
        print("The OpenProgram App is open. Quit it, then run this again.", file=sys.stderr)
        return 1
    name = f"the profile {found.profile}" if found.profile else "OpenProgram"
    print(f"This removes {name} from this computer: its background service and start at login"
          + (f", the command {found.command}" if found.command else "")
          + (f", the downloaded versions in {found.store}" if found.store and not found.apps else "")
          + ". Other Apps that use its models get their own settings back.")
    print(f"Your data is in {found.state}"
          + (f", and what the App keeps in {found.app_data}." if found.app_data else "."))
    data = bool(args.remove_data) and found.own_folder
    if args.remove_data and not data:
        print(f"That folder is kept. {uninstall.WHY_KEPT}", file=sys.stderr)
    try:
        if not args.yes:
            if _ask("Uninstall? [y/N] ") not in ("y", "yes"):
                print("Nothing was removed.")
                return 0
            if not args.remove_data and not args.keep_data and found.own_folder:
                print(f"\nKeep your data? It holds {_what_is_in(found)}. OpenProgram finds it again when you "
                      "install it later. Deleted, it cannot be restored.")
                data = _ask("Type DELETE to delete it, or press Enter to keep it: ") == "delete"
            elif data:
                print(f"\nYour data is deleted too: {_what_is_in(found)}. It cannot be restored.")
                if _ask("Type DELETE to go on: ") != "delete":
                    print("Nothing was removed.")
                    return 0
    except (KeyboardInterrupt, EOFError):
        print("\nNothing was removed.")
        return 130
    problems = uninstall.remove(found, data=data)
    if not data or any("was kept" in problem for problem in problems):
        print(f"Your data stays in {found.state}.")
    if found.apps:
        print(f"The App itself is still installed: {', '.join(found.apps)}. Remove it as any other App of this "
              "computer.")
    elif found.store is None:
        print("The program itself was not installed by the OpenProgram installer. Remove it the way it was "
              "installed: the App as any other App, a Python package with pip.")
    for path in found.other_profiles:
        print(f"Another profile keeps its data in {path}.")
    for problem in problems:
        print(f"[warn] {problem}", file=sys.stderr)
    return 1 if problems or args.remove_data and not data else 0


__all__ = ["cmd_uninstall"]
