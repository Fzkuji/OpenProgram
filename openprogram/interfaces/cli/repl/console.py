"""The console of the plain chat, on which a square bracket is a style only when it names one."""
from __future__ import annotations

import re
from typing import Any

from rich.console import Console
from rich.errors import StyleSyntaxError
from rich.style import Style
from rich.text import Text

#: What Rich reads as a tag, after the backslashes that would escape it.
_TAG = re.compile(r"(\\*)(\[([a-z#/@][^\[]*?)\])")


def _tag_or_text(found: re.Match[str]) -> str:
    backslashes, tag, style = found.groups()
    try:
        Style.parse(style.removeprefix("/"))
    except StyleSyntaxError:
        return f"{backslashes}{backslashes}\\{tag}"
    return found[0]


class ChatConsole(Console):
    """Rich reads ``[port]``, ``[y/N]`` and a bracket of a file name as tags and leaves them out.
    Here only ``[bold]``, ``[/]`` and the other styles are tags, in a line and in a table's cell."""

    def render_str(self, text: str, *, markup: bool | None = None, **options: Any) -> Text:
        if markup or markup is None and self._markup:
            text = _TAG.sub(_tag_or_text, text)
        return super().render_str(text, markup=markup, **options)


__all__ = ["ChatConsole"]
