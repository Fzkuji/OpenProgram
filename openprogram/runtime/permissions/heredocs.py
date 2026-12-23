"""Take the bodies of here-documents out of a shell command.

A body is input, not shell text: an apostrophe in it opens no string. A
reader that pairs quotes over the whole command would otherwise take the
commands after the body for part of a quoted string.
"""
from __future__ import annotations

import re

# After an escaped ``<`` the second one only opens a file: ``\<<name``.
_START = re.compile(r"(?<!<)(?<!(?<!\\)\\)<<(-?)[ \t]*(['\"]?)([A-Za-z_][\w.-]*)\2")
_TEXT_ARGUMENT = re.compile(r"\"\$\([ \t]*cat[ \t]*$")


def without_heredocs(command: str) -> tuple[str, list[str]]:
    """``command`` without its here-documents, and their bodies.

    The body of ``"$(cat <<EOF`` is left out of the list: it is the text of an
    argument, such as a commit message. A here-document without its end line
    stays where it is.
    """
    if "<<" not in command:
        return command, []
    lines = command.split("\n")
    last = {line.strip("\t\r"): at for at, line in enumerate(lines)}
    kept: list[str] = []
    bodies: list[str] = []
    waiting: list[tuple[str, str, bool]] = []  # The end lines still to come, in order.
    body: list[str] = []
    for at, line in enumerate(lines):
        if not waiting:
            kept.append(line)
            waiting = [
                (found[1], found[3], bool(_TEXT_ARGUMENT.search(line, 0, found.start())))
                for found in _START.finditer(line) if last.get(found[3], -1) > at
            ]
            continue
        dash, end, is_text = waiting[0]
        text = line.rstrip("\r")
        if (text.lstrip("\t") if dash else text) != end and last[end] > at:
            body.append(line)
            continue
        if not is_text:
            bodies.append("\n".join(body))
        body = []
        # The next one may have had its last possible end line inside this body.
        waiting = [item for item in waiting[1:] if last[item[1]] > at]
    return "\n".join(kept), bodies


__all__ = ["without_heredocs"]
