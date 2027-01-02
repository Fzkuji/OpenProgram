"""A message that tells the user to run ``openprogram <command>`` names a command the parser has."""
from __future__ import annotations

import argparse
import re
from pathlib import Path

from openprogram.interfaces.cli.parser import build_parser

ROOT = Path(__file__).resolve().parents[3]
_HINT = re.compile(r"(?:[Rr]un|with|via|运行|使用)[:： ]*`?openprogram ([a-z][a-z-]+)(?: ([a-z][a-z-]+))?")


def _commands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    return next((dict(action.choices) for action in parser._actions if isinstance(action, argparse._SubParsersAction)), {})


def test_every_command_a_hint_names_exists():
    commands = _commands(build_parser())
    hints = [(path.relative_to(ROOT).as_posix(), *found.groups())
             for path in sorted((ROOT / "openprogram").rglob("*.py"))
             for found in _HINT.finditer(path.read_text(encoding="utf-8"))]
    assert len(hints) > 50, "the pattern no longer finds the hints"
    unknown = [hint for hint in hints if hint[1] not in commands
               or hint[2] and (below := _commands(commands[hint[1]])) and hint[2] not in below]
    assert unknown == []
