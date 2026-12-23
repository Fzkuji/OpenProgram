"""The encoding of text a person or another program wrote.

A byte order mark at the start states it. Windows PowerShell 5.1 writes
redirected output as UTF-16, ``regedit`` exports UTF-16, and such text is half
zero bytes: a test for zero bytes alone takes it for a binary file. Text
without a mark is UTF-8, or in the Windows ANSI code page, which
``Set-Content`` of PowerShell 5.1 and older editors write.
"""
from __future__ import annotations

import codecs
import logging
import os
import sys
from pathlib import Path
from typing import Callable

from openprogram.host._platform.filesystem import filesystem_path

_log = logging.getLogger(__name__)

#: Codec of text that is not UTF-8: the ANSI code page on Windows. It does not
#: change with Python's UTF-8 mode, as the locale encoding does.
_FALLBACK = "mbcs" if sys.platform == "win32" else "utf-8"

#: UTF-32 LE before UTF-16 LE, whose mark is the start of the other's.
BYTE_ORDER_MARKS = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)


def wide_encoding(head: bytes) -> tuple[str, bytes] | None:
    """``(encoding, mark)`` when ``head``, the start of a file, is UTF-16 or UTF-32 text.

    The bytes after the mark have to decode: a binary file can begin with the
    same two bytes. ``head`` may stop inside a character.
    """
    for mark, encoding in BYTE_ORDER_MARKS:
        if encoding == "utf-8" or not head.startswith(mark):
            continue
        try:
            codecs.getincrementaldecoder(encoding)().decode(head[len(mark):])
        except UnicodeDecodeError:
            continue
        return encoding, mark
    return None


def decoded(data: bytes) -> str:
    """The text in ``data``, whose writer did not say its encoding, with ``\n`` line ends.

    A byte order mark decides; otherwise the text is UTF-8, or in the Windows
    ANSI code page when it is not valid UTF-8.
    """
    for mark, encoding in BYTE_ORDER_MARKS:
        if data.startswith(mark):
            data = data[len(mark):]
            break
    else:
        encoding = "utf-8"
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError:
        if encoding == "utf-8":
            text = _not_all_utf8(data)
        else:
            text = data.decode(encoding, errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def decoded_or_none(data: bytes) -> str | None:
    """:func:`decoded`, or ``None`` when ``data`` holds no text."""
    if _FALLBACK == "utf-8" and wide_encoding(data) is None and _utf8_or_none(data) is None:
        return None
    text = decoded(data)
    return None if "\0" in text else text


def _not_all_utf8(data: bytes) -> str:
    """Text in the ANSI code page, which may also hold lines in UTF-8.

    One ``git diff`` shows files of both kinds, and ``Add-Content`` of
    PowerShell 5.1 appends in the code page to a UTF-8 file. A valid UTF-8
    line does not prove that by itself: the two bytes of one Chinese character
    in code page 936 can form one UTF-8 character. A line that has fewer
    characters in UTF-8 than in the code page proves it. Without such a line
    all of the text is in the code page.
    """
    lines = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
    in_code_page = [line.decode(_FALLBACK, errors="replace") for line in lines]
    in_utf8 = [_utf8_or_none(line) for line in lines]
    if any(utf8 is not None and len(utf8) < len(other) for utf8, other in zip(in_utf8, in_code_page)):
        return "\n".join(other if utf8 is None else utf8 for utf8, other in zip(in_utf8, in_code_page))
    return "\n".join(in_code_page)


def _utf8_or_none(line: bytes) -> str | None:
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        return None


def read_text(path: str | os.PathLike) -> str:
    """The text of the file at ``path``, decoded by :func:`decoded`.

    ``OSError`` when it cannot be read, ``UnicodeError`` when it holds no text.
    """
    text = decoded(Path(filesystem_path(path)).read_bytes())
    if "\0" in text:
        raise UnicodeError("the file holds no text, or states no encoding that can be read")
    return text


#: Files Windows PowerShell 5.1 reads in the ANSI code page unless they start with a byte order mark.
_POWERSHELL_SUFFIXES = (".ps1", ".psm1", ".psd1")


def for_powershell(path: str | os.PathLike, text: str) -> str:
    """``text`` as a UTF-8 file at ``path`` has to hold it for Windows PowerShell 5.1 to read it.

    On Windows a PowerShell script with characters outside ASCII gets a byte
    order mark. A script that already holds such characters in UTF-8 without
    a mark stays without one, and so does one without a mark whose text has a
    ``#!`` line, which other systems find only at the very start of a file.
    """
    if (sys.platform != "win32" or text.isascii() or text.startswith("\ufeff")
            or not os.fspath(path).lower().endswith(_POWERSHELL_SUFFIXES)):
        return text
    try:
        before = Path(filesystem_path(path)).read_bytes()
    except OSError:
        before = b""
    if before.startswith(codecs.BOM_UTF8):
        return "\ufeff" + text
    unmarked = text.startswith("#!") or not before.isascii() and _utf8_or_none(before) is not None
    return text if unmarked else "\ufeff" + text


#: Unreadable files already logged, so one that is read every turn is named once.
_reported: set[tuple[str, str]] = set()


def text_or_none(path: str | os.PathLike, *, read: Callable[[str | os.PathLike], str] = read_text) -> str | None:
    """:func:`read_text` (or ``read``) for one file among several: ``None`` for a file to leave out.

    The log names a file that is there but cannot be read, once.
    """
    try:
        return read(path)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        problem = (os.fspath(path), str(exc))
        if problem not in _reported:
            _reported.add(problem)
            _log.warning("%s is left out: %s", *problem)
        return None
