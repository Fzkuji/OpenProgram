"""Map a position in the Web bundle's minified JavaScript back to its source.

A long animation frame names its scripts by URL and character position in
the minified chunk. The Web build writes a source map beside each chunk
without the ``sourceMappingURL`` comment ("hidden" maps: the browser never
fetches them) and moves the maps, with a copy of each chunk, out of the
served export into ``apps/web/out-maps/``; the development deploy copies
that folder into the runtime as ``source-maps/``. A release package carries
no maps, so a frame from the official App is reported by its minified
position.

Positions in a source map count UTF-16 code units, as a script's character
position does; both are converted the same way here.
"""
from __future__ import annotations

import bisect
import json
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

_B64 = {c: i for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")}
_SOURCE_PREFIXES = ("webpack://_N_E/", "webpack://", "./")


def decode_vlq(segment: str) -> list[int]:
    """The numbers in one base64 VLQ segment of ``mappings``."""
    values, shift, value = [], 0, 0
    for char in segment:
        digit = _B64[char]
        value += (digit & 31) << shift
        if digit & 32:
            shift += 5
            continue
        values.append(-(value >> 1) if value & 1 else value >> 1)
        shift = value = 0
    return values


@dataclass(frozen=True)
class Original:
    source: str
    line: int  # 1-based
    column: int  # 0-based
    name: str

    def label(self) -> str:
        where = f"{self.source}:{self.line}"
        return f"{self.name} ({where})" if self.name else where


def _clean_source(source: str) -> str:
    for prefix in _SOURCE_PREFIXES:
        while source.startswith(prefix):
            source = source[len(prefix):]
    return source


class SourceMap:
    """One decoded map: per generated line, segments sorted by column."""

    def __init__(self, raw: dict) -> None:
        self.sources = [_clean_source(str(source)) for source in raw.get("sources") or []]
        self.names = [str(name) for name in raw.get("names") or []]
        self._lines: list[list[tuple[int, int, int, int, int]]] = []
        source = line = column = name = 0
        for text in str(raw.get("mappings") or "").split(";"):
            generated = 0
            segments = []
            for piece in text.split(","):
                if not piece:
                    continue
                values = decode_vlq(piece)
                generated += values[0]
                if len(values) >= 4:
                    source += values[1]
                    line += values[2]
                    column += values[3]
                    if len(values) >= 5:
                        name += values[4]
                        segments.append((generated, source, line, column, name))
                    else:
                        segments.append((generated, source, line, column, -1))
            self._lines.append(segments)
        self._columns = [[segment[0] for segment in segments] for segments in self._lines]

    @classmethod
    def load(cls, path: Path) -> SourceMap:
        return cls(json.loads(path.read_text(encoding="utf-8")))

    def lookup(self, line: int, column: int) -> Original | None:
        """The source of a generated position (0-based line and column)."""
        if not 0 <= line < len(self._lines):
            return None
        at = bisect.bisect_right(self._columns[line], column) - 1
        if at < 0:
            return None
        _, source, original_line, original_column, name = self._lines[line][at]
        return Original(
            self.sources[source] if 0 <= source < len(self.sources) else "?",
            original_line + 1, original_column,
            self.names[name] if 0 <= name < len(self.names) else "",
        )


def line_starts(text: str) -> list[int]:
    """Where each line starts, in UTF-16 code units."""
    starts = [0]
    if text.isascii():
        at = text.find("\n")
        while at >= 0:
            starts.append(at + 1)
            at = text.find("\n", at + 1)
        return starts
    units = 0
    for char in text:
        units += 2 if ord(char) > 0xFFFF else 1
        if char == "\n":
            starts.append(units)
    return starts


def script_path(url: str) -> str:
    """The path of a script URL inside the export: ``_next/static/chunks/…``."""
    path = unquote(urlsplit(url).path if "://" in url else url)
    return path.lstrip("/")


class SourceMaps:
    """Every map found under some folders, loaded the first time it is asked for."""

    def __init__(self, roots: list[Path]) -> None:
        self.roots = [root for root in roots if root.is_dir()]
        self._maps: dict[str, SourceMap | None] = {}
        self._starts: dict[str, list[int] | None] = {}

    def _find(self, relative: str) -> Path | None:
        for root in self.roots:
            candidate = root / relative
            if candidate.is_file():
                return candidate
        return None

    def _map(self, relative: str) -> SourceMap | None:
        if relative not in self._maps:
            path = self._find(relative + ".map")
            try:
                self._maps[relative] = SourceMap.load(path) if path else None
            except (OSError, ValueError, KeyError):
                self._maps[relative] = None
        return self._maps[relative]

    def _line_starts(self, relative: str) -> list[int] | None:
        if relative not in self._starts:
            path = self._find(relative)
            try:
                self._starts[relative] = line_starts(path.read_text(encoding="utf-8")) if path else None
            except (OSError, UnicodeDecodeError):
                self._starts[relative] = None
        return self._starts[relative]

    def resolve(self, url: str, position: float | int | None) -> Original | None:
        """The source of a character position in the script at ``url``."""
        if not url or position is None or position < 0:
            return None
        relative = script_path(url)
        source_map = self._map(relative)
        if source_map is None:
            return None
        position = int(position)
        starts = self._line_starts(relative) or [0]
        line = bisect.bisect_right(starts, position) - 1
        return source_map.lookup(line, position - starts[line])
