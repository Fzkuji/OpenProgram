"""Unified diffs for files whose lines end in CRLF.

A model writes a patch with LF lines whatever the file has. ``git apply``
compares lines with their endings, so such a patch does not match a file
stored with CRLF, unless ``core.autocrlf`` or an attribute has git convert it.
"""
from __future__ import annotations

import re
from pathlib import Path

_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
_ESCAPE = re.compile(rb"\\([0-7]{3}|.)")
_ESCAPED = {b"a": b"\a", b"b": b"\b", b"t": b"\t", b"n": b"\n", b"v": b"\v", b"f": b"\f", b"r": b"\r"}


def with_crlf_of_files(patch: str, folder) -> str | None:
    """``patch`` with CRLF in the hunks of each file below ``folder`` whose lines all end so.

    ``None`` when nothing changes. For a patch git refused as it was written:
    where git converts line endings itself, the LF form is the right one.
    """
    lines = patch.split("\n")
    changed = False
    old_name = ""
    crlf = False
    old_left = new_left = 0
    for index, line in enumerate(lines):
        if old_left <= 0 and new_left <= 0:
            if line.startswith("--- "):
                old_name = line[4:]
            elif line.startswith("+++ "):
                crlf = _has_crlf(folder, old_name, line[4:])
            elif hunk := _HUNK.match(line):
                old_left, new_left = (1 if count is None else int(count) for count in hunk.groups())
            continue
        kind = line[:1] or " "  # An empty line is an empty context line.
        if kind == "\\":
            continue
        old_left -= kind in " -"
        new_left -= kind in " +"
        # The line before "\ No newline at end of file" has no ending in the file.
        ended = index + 1 < len(lines) and not lines[index + 1].startswith("\\")
        if crlf and ended and not line.endswith("\r"):
            lines[index] = (line or " ") + "\r"
            changed = True
    return "\n".join(lines) if changed else None


def _unquoted(name: str) -> str:
    """A file name as git writes it in a patch: in double quotes, with C escapes, when it is not plain ASCII."""
    if len(name) < 2 or not name.startswith('"') or not name.endswith('"'):
        return name

    def byte(escape: re.Match) -> bytes:
        code = escape[1]
        return bytes([int(code, 8) & 0xFF]) if len(code) == 3 else _ESCAPED.get(code, code)

    return _ESCAPE.sub(byte, name[1:-1].encode("utf-8", "replace")).decode("utf-8", "replace")


def _has_crlf(folder, *headers: str) -> bool:
    """Whether the file a patch names in ``--- a/x`` or, renamed, in ``+++ b/x`` has only CRLF lines."""
    for header in headers:
        prefix, _, name = _unquoted(header.split("\t", 1)[0].strip()).partition("/")
        relative = Path(name)
        # A patch from elsewhere names no file outside ``folder``, nor on another computer.
        if prefix not in ("a", "b") or not name or relative.anchor or ".." in relative.parts:
            continue
        path = Path(folder, relative)
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            return False
        return b"\n" in data and data.count(b"\r\n") == data.count(b"\n")
    return False


__all__ = ["with_crlf_of_files"]
