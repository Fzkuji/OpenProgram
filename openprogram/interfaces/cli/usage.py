"""What a command line that cannot run as typed gets: a few lines, not the manual.

Only imported once something is wrong, so a command that runs pays nothing.
"""
from __future__ import annotations

import argparse
import sys
from typing import Any

from openprogram.interfaces.cli import terminal

#: The verbs of a large command by what they are for; any other one changes something.
_GROUPS = (
    ("See", {"list", "overview", "show", "read", "search", "branches", "status", "available", "doctor", "check", "test",
             "peers", "models", "aliases", "quotas", "accounts", "agents", "invoices", "cache-health", "trajectory",
             "counterfactual", "inspect", "discover"}),
    ("Talk", {"new", "send", "watch", "stop", "merge", "resume", "answer"}),
    ("Remove", {"delete", "remove", "rm", "uninstall", "disconnect", "disconnect-all", "revoke", "workspace-purge", "logout"}),
)
_ORDER = ("See", "Talk", "Change", "Remove")
#: From this many on, the verbs stand in groups without their descriptions.
_MANY = 10


def _commands(parser: argparse.ArgumentParser) -> dict[str, str]:
    """The sub-commands of ``parser`` that its help lists, with their descriptions."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return {str(choice.dest): str(choice.help or "") for choice in action._choices_actions
                    if choice.help != argparse.SUPPRESS}
    return {}


def _first(text: str) -> str:
    """The description's first clause, without the detail in brackets."""
    return text.split(". ")[0].split(" (")[0].rstrip(".")


def _near(word: str, known: list[str], *, most: int = 3) -> list[str]:
    from difflib import SequenceMatcher

    def alike(name: str) -> float:
        begins = 0.3 if len(word) > 2 and word[:2] == name[:2] else 0
        holds = 0.2 if len(word) > 2 and (word in name or name in word) else 0
        return SequenceMatcher(None, word, name).ratio() + max(begins, holds)

    scored = [(alike(name), name) for name in known]
    least = max([0.6, *(score - 0.35 for score, _ in scored)])
    return [name for score, name in sorted(scored, key=lambda item: -item[0]) if score >= least][:most]


def unknown_command(parser: argparse.ArgumentParser, word: str) -> None:
    """``word`` is no command of ``parser``: the closest ones."""
    pen, known = terminal.style(sys.stderr), _commands(parser)
    under = parser.prog.partition(" ")[2]
    print(f'{pen.mark("failed")} There is no command "{f"{under} {word}" if under else word}".', file=sys.stderr)
    near = _near(str(word).lower(), list(known))
    size = max(map(len, near), default=0)
    for index, name in enumerate(near):
        lead = "  Closest: " if index == 0 else "           "
        about = terminal.clip(_first(known[name]), max(12, pen.width - len(lead) - size - 3), pen.ellipsis)
        print(f"{lead}{pen.bold(name)}{' ' * (size - len(name))}  {pen.dim(about)}".rstrip(), file=sys.stderr)
    print(f"  {pen.dim('All commands:')} {pen.bold(f'{parser.prog} --help')}", file=sys.stderr)


def print_commands(parser: argparse.ArgumentParser) -> None:
    """The sub-commands of a command that was typed without one."""
    pen, known = terminal.style(sys.stdout), _commands(parser)
    if len(known) >= _MANY:
        groups: dict[str, list[str]] = {}
        for name in known:
            groups.setdefault(next((group for group, names in _GROUPS if name in names), "Change"), []).append(name)
        for group in _ORDER:
            if group not in groups:
                continue
            lines, room = [""], max(20, pen.width - 11)
            for name in groups[group]:
                if lines[-1] and len(lines[-1]) + 2 + len(name) > room:
                    lines.append("")
                lines[-1] += f"  {name}" if lines[-1] else name
            for index, line in enumerate(lines):
                print(f"{pen.bold(terminal.fit(group if index == 0 else '', 9))}{line}")
    else:
        size = max(map(len, known), default=0)
        for name, about in known.items():
            print(f"{pen.bold(name)}{' ' * (size - len(name))}  "
                  f"{pen.dim(terminal.clip(_first(about), max(12, pen.width - size - 2), pen.ellipsis))}".rstrip())
    example = next(iter(known), "")
    print(f"\n{pen.dim('What one does:')} {pen.bold(f'{parser.prog} {example} --help'.replace('  ', ' '))}")


def _typed(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """The command the user was typing, as far as its words are known."""
    words = iter(sys.argv[1:])
    for word in words:
        if word.startswith("-"):
            option = parser._option_string_actions.get(word)
            if option is not None and option.nargs is None:
                next(words, None)  # the option's value
            continue
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction) and word in action.choices:
                parser = action.choices[word]
                break
    return parser


def refuse(parser: argparse.ArgumentParser, message: str) -> None:
    """What is wrong with the words after a command, and where its help is."""
    missing = message.partition("arguments are required: ")[2]
    if missing and _commands(parser):
        names = {str(value) for action in parser._actions if isinstance(action, argparse._SubParsersAction)
                 for value in (action.metavar, action.dest)}
        names.add("{" + ",".join(_commands(parser)) + "}")
        if missing in names:
            print_commands(parser)
            return
    parser = _typed(parser) if parser.prog == "openprogram" else parser
    unknown = message.partition("unrecognized arguments: ")[2].split()
    more: dict[str, Any] = {}
    if unknown:
        flags = [flag for action in parser._actions for flag in action.option_strings if action.help != argparse.SUPPRESS]
        near = _near(unknown[0].partition("=")[0], flags, most=2) if unknown[0].startswith("-") else []
        more = {"detail": f"Closest: {', '.join(near)}"} if near else {}
    elif missing:
        message = f"{parser.prog} needs {missing}"
    terminal.say("failed", message.removeprefix("argument "), hint=f"{parser.prog} --help", stream=sys.stderr, **more)


__all__ = ["print_commands", "refuse", "unknown_command"]
