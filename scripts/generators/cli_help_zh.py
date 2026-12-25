"""Generate the Chinese help of the command line from the catalogue of its reference.

``scripts/docs_site/reference_zh.json`` translates the generated reference
pages and is not part of an installation. What ``openprogram --help`` needs of
it is written into the package, by the English text::

    python -m scripts.generators.cli_help_zh
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CATALOGUE = ROOT / "scripts/docs_site/reference_zh.json"
TARGET = ROOT / "openprogram/interfaces/cli/help_zh.json"


def texts() -> dict[str, str]:
    """Every text the help of a command prints, with a command that prints it."""
    from openprogram.interfaces.cli.help_language import _OWN, list_rows
    from openprogram.interfaces.cli.parser import build_parser

    found: dict[str, str] = {}
    seen: set[int] = set()

    def add(parser: argparse.ArgumentParser, *given: object) -> None:
        for text in given:
            if isinstance(text, str) and text.strip() and text != argparse.SUPPRESS and text.strip() not in _OWN:
                found.setdefault(text.strip(), parser.prog)

    def walk(parser: argparse.ArgumentParser) -> None:
        if id(parser) in seen:
            return
        seen.add(id(parser))
        add(parser, parser.description, *(said for _lead, said in list_rows(parser.epilog or "")))
        for group in parser._action_groups:
            add(parser, group.title, group.description)
        for action in parser._actions:
            add(parser, action.help)
            if isinstance(action, argparse._SubParsersAction):
                add(parser, *(choice.help for choice in action._choices_actions))
                for child in action.choices.values():
                    walk(child)

    walk(build_parser())
    return found


def missing() -> dict[str, str]:
    """The texts without a Chinese one, with a command that prints each."""
    known = json.loads(CATALOGUE.read_text(encoding="utf-8"))
    return {text: command for text, command in texts().items() if text not in known}


def render() -> str:
    known = json.loads(CATALOGUE.read_text(encoding="utf-8"))
    return json.dumps({text: known[text] for text in sorted(texts()) if text in known}, ensure_ascii=False, indent=0) + "\n"


if __name__ == "__main__":
    TARGET.write_text(render(), encoding="utf-8", newline="\n")
    for text, command in missing().items():
        print(f"{command}: no Chinese in {CATALOGUE.name} for {text!r}")
