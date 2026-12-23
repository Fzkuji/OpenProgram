"""Overwriting what SQLite leaves behind in its pages.

``secure_delete`` overwrites a row that is deleted. It does not overwrite the
copies made earlier: when a page is split or joined, the rows that moved away
stay readable in the unused part of the page. So a text that is purged may
still stand there, in any page that once held it.

The unused part of a page means nothing to SQLite, which writes zeros there
itself when it tidies a page. It lies where the head of the page says, in the
format SQLite documents and keeps stable (sqlite.org/fileformat2.html).
"""
from __future__ import annotations

import os
import struct

from openprogram.host._platform.filesystem import O_BINARY

from .database import flush_file

#: What the map of pages says of a page of a table or an index: it is a root, or below one.
_ROOT, _BELOW = 1, 5
_PENDING = 0x40000000       # SQLite never uses the page with this byte: it takes its locks there


def scrub(path: str, size: int, first: int, count: int) -> int | None:
    """Overwrite the unused parts of ``count`` pages from page ``first`` on; the page to go on with, if any is left.

    For a file with ``auto_vacuum`` and an empty journal, inside its lock.
    Every connection must read the pages again before it writes one, so the
    caller drops its own and commits a transaction before it leaves the lock.
    """
    descriptor = os.open(path, os.O_RDWR | O_BINARY)
    try:
        changed = False
        kinds: bytes = b""
        have = -1
        pages = os.fstat(descriptor).st_size // size
        end = min(pages + 1, first + count)
        os.lseek(descriptor, (first - 1) * size, os.SEEK_SET)
        block = os.read(descriptor, (end - first) * size)
        for number in range(max(first, 2), end):
            map_page = _map_of(number, size)
            if number == map_page:
                continue
            if map_page != have:
                os.lseek(descriptor, (map_page - 1) * size, os.SEEK_SET)
                kinds, have = os.read(descriptor, size), map_page
            if kinds[5 * (number - map_page - 1)] not in (_ROOT, _BELOW):
                continue
            at = (number - first) * size
            for begin, stop in _unused(block, at, size):
                if block.count(0, begin, stop) != stop - begin:
                    os.lseek(descriptor, (first - 1) * size + begin, os.SEEK_SET)
                    os.write(descriptor, bytes(stop - begin))
                    changed = True
        if changed:
            flush_file(descriptor)
        return end if end <= pages else None
    finally:
        os.close(descriptor)


def _map_of(number: int, size: int) -> int:
    """The page that says what page ``number`` is: every ``size / 5 + 1`` pages there is one."""
    each = size // 5 + 1
    map_page = (number - 2) // each * each + 2
    return map_page + 1 if map_page == _PENDING // size + 1 else map_page


def _unused(block: bytes, at: int, size: int) -> list[tuple[int, int]]:
    """Between the list of the rows and the first row, and what follows the head of each free piece between rows."""
    kind, free, cells, content = struct.unpack_from(">BHHH", block, at)
    head = 12 if kind in (2, 5) else 8
    found = [(at + head + 2 * cells, at + (content or 65536))]
    while free:
        following, length = struct.unpack_from(">HH", block, at + free)
        found.append((at + free + 4, at + free + length))
        free = following
    if any(not at <= begin <= stop <= at + size for begin, stop in found):
        raise ValueError("a page with a wrong head")
    return found


__all__ = ["scrub"]
