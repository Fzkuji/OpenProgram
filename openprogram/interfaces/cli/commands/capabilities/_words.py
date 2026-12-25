"""The small words these commands share on a terminal, in the reader's language."""
from __future__ import annotations

from typing import Any, Mapping

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli.terminal import fit


def labelled(en: str, zh: str, value: Any, width: int) -> str:
    """A line of an answer: its label in ``width`` terminal cells, then ``value``."""
    return f"{fit(tr(en, zh), width)}{value}"


def flag(value: Any) -> str:
    """``True`` or ``False`` as the answers print it."""
    return tr(str(value), "是" if value else "否")


def word(words: Mapping[Any, tuple[str, str]], key: Any) -> Any:
    """What ``words`` has for a code, in both languages; the code itself where it has nothing."""
    return tr(*words[key]) if key in words else key
