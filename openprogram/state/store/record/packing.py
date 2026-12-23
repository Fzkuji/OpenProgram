"""How a value becomes a cell of the file, and back.

One rule for text: a cell of type TEXT is the text itself, a BLOB is one zstd
frame of the text, with its checksum. A long text is packed when that saves a
tenth. A text with half a surrogate pair cannot be a TEXT cell and is always
packed. JSON is a text like any other.
"""
from __future__ import annotations

import re
import threading
from typing import Any

import zstandard

from openprogram.host._platform.json_codec import dumps_text as dumps, loads

# Shorter texts stay readable in the file and gain nothing.
PACK_FROM = 512
BRIEF = 160

# A compressor may not be used by two threads at the same time.
_local = threading.local()
_SURROGATE = re.compile("[\ud800-\udfff]").search
_BRIEF_KEYS = ("command", "file_path", "path", "pattern", "url", "query")


def whole_pairs(text: str) -> str:
    """``text`` with each surrogate pair as its one character: two pieces of a stream may each end with half of one."""
    if text.isascii() or not _SURROGATE(text):
        return text
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")


def frame(text: str) -> bytes:
    """One zstd frame of ``text``, with its checksum."""
    compressor = getattr(_local, "compressor", None)
    if compressor is None:
        compressor = _local.compressor = zstandard.ZstdCompressor(level=3, write_checksum=True)
    return compressor.compress(text.encode("utf-8", "surrogatepass"))


def pack(text: str) -> str | bytes:
    """The cell that holds ``text``."""
    half = not text.isascii() and _SURROGATE(text) is not None
    if len(text) < PACK_FROM and not half:
        return text
    packed = frame(text)
    return packed if half or len(packed) < _bytes_of(text) * 0.9 else text


def _bytes_of(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8"))


def unpack(cell: str | bytes | None) -> Any:
    """The text of a cell; ``None`` for an empty one."""
    if not isinstance(cell, bytes):
        return cell
    decompressor = getattr(_local, "decompressor", None)
    if decompressor is None:
        decompressor = _local.decompressor = zstandard.ZstdDecompressor()
    try:
        return decompressor.decompress(cell).decode("utf-8", "surrogatepass")
    except MemoryError as error:    # a damaged head may name any length
        raise zstandard.ZstdError("the length of a frame is wrong") from error


def plain(text: str | None) -> str | None:
    """For the columns SQL reads (``name``, ``brief``): half a surrogate pair becomes U+FFFD."""
    if text is None or text.isascii() or not _SURROGATE(text):
        return text
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def brief_of(value: Any) -> str:
    """One line for the closed card of a call: its command, path or query, else the start of its input."""
    if isinstance(value, dict):
        for key in _BRIEF_KEYS:
            if isinstance(value.get(key), str):
                return plain(value[key][:BRIEF]) or ""
    return plain((value if isinstance(value, str) else dumps(value))[:BRIEF]) or ""


__all__ = ["BRIEF", "PACK_FROM", "brief_of", "dumps", "frame", "loads", "pack", "plain", "unpack", "whole_pairs"]
