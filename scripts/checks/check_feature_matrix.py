#!/usr/bin/env python3
"""Validate feature-matrix values derived from its canonical table.

The canonical table is the ``#matrix`` section of the page: one folded heat grid
per category, each row holding the OpenProgram mark and the marks of the 18
FrontierHarness Eval v1.1 harnesses, one cell per column. Every published
number, bar, list and version elsewhere on the page must be what that table
computes.
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
import re
import statistics
import subprocess
from typing import Sequence


ROOT = Path(__file__).resolve().parents[2]
SYMBOL_SCORES = {"●": 1.0, "◐": 0.5, "○": 0.5, "·": 0.0}
MARK_ORDER = ("●", "◐", "○")
# The class a grid cell carries for its mark; the square is drawn from it.
CELL_CLASSES = {"●": "full", "◐": "part", "○": "gated", "·": "none"}
# Words a list of harnesses uses for a mark, English and Chinese.
MARK_LABELS = {
    "Full": "●", "Partial": "◐", "Off by default": "○",
    "完整": "●", "部分": "◐", "默认关闭": "○",
}
# Harness names in leaderboard order, as the page lists them.
HARNESS_NAMES = (
    "Codex CLI",
    "Pi",
    "OpenCode",
    "Oh My Pi",
    "ZCode",
    "KimiCode",
    "Maka",
    "MiniMax Code",
    "DeepSeek Harness",
    "Hermes Agent",
    "Cline CLI",
    "Grok Build",
    "Alma",
    "mini-SWE-agent",
    "Exo",
    "GitHub Copilot CLI",
    "Claude Code",
    "Antigravity CLI",
)
# Longest first, so "Oh My Pi" is not read as "Pi".
_SUBJECTS = sorted(("OpenProgram", *HARNESS_NAMES), key=len, reverse=True)
FEATURE_COUNT = 160
HEADERS = ("功能", "OpenProgram", *HARNESS_NAMES)
HEADERS_EN = ("Feature", "OpenProgram", *HARNESS_NAMES)
NO_MARKS = {"none", "无"}
JSON_SCHEMA_ROWS = {"按 JSON schema 约束输出", "JSON-schema-constrained output"}
JSON_SCHEMA_EVIDENCE = ("models/providers/structured_output.py",)
SSRF_ROWS = {"私网访问与 SSRF 防护", "Private-network access and SSRF protection"}
SSRF_EVIDENCE = ("host/security/url_policy.py", "host/security/safe_http.py")
EXPECTED_RECHECK = "Version 1.6.2"
EXPECTED_INTEGRATION_SNAPSHOT = "d91c3e66"
# Summary tiles and the segments of the summary bar, in order.
TILES = ("full", "partial", "evaluate", "other")
SUMMARY_SEGMENTS = ("s-full", "s-part", "s-eval", "s-out", "s-nobody")


class MatrixError(ValueError):
    pass


@dataclass(frozen=True)
class FeatureRow:
    name: str
    evidence: str
    category: str
    cells: tuple[str, ...]
    codes: tuple[str, ...]


@dataclass(frozen=True)
class Harness:
    name: str
    versions: tuple[str, ...]
    ranks: tuple[int, ...]


@dataclass(frozen=True)
class MatrixResult:
    feature_count: int
    harness_count: int
    openprogram_score: float
    openprogram_full: int
    openprogram_partial: int
    openprogram_gaps: int
    openprogram_evaluate: int
    openprogram_only: int
    openprogram_only_full: int
    json_schema_status: str
    ssrf_status: str
    harnesses: tuple[Harness, ...]


def _plain(fragment: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", "", fragment)).split())


def _is_hidden(attributes: dict[str, str | None]) -> bool:
    style = (attributes.get("style") or "").replace(" ", "").lower()
    return (
        "hidden" in attributes
        or attributes.get("aria-hidden") == "true"
        or "display:none" in style
        or "visibility:hidden" in style
    )


def _hidden_attrs(attrs: str) -> bool:
    return bool(
        re.search(r"(?:^|\s)(?:hidden|aria-hidden\s*=)", attrs, re.IGNORECASE)
        or re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", attrs, re.IGNORECASE)
    )


def _harness_cells(name: str, text: str) -> tuple[str, ...]:
    """Expand "Full: Codex CLI, Pi\\nPartial: Alma" into one status per harness column."""
    cells = ["·"] * len(HARNESS_NAMES)
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    if not lines:
        raise MatrixError(f"{name!r} has invalid status ''")
    if len(lines) == 1 and lines[0] in NO_MARKS:
        return tuple(cells)
    seen: set[int] = set()
    order: list[int] = []
    for line in lines:
        match = re.fullmatch(r"(.+?)\s*[:：]\s*(.*)", line)
        label, members = (match.group(1), match.group(2)) if match else (line, "")
        status = MARK_LABELS.get(label)
        if status is None or not members.strip():
            raise MatrixError(f"{name!r} has invalid status {line!r}")
        rank = MARK_ORDER.index(status)
        if order and rank <= order[-1]:
            raise MatrixError(f"{name!r} lists status groups out of order")
        order.append(rank)
        previous = -1
        for member in re.split(r"\s*[,、]\s*", members.strip()):
            if member not in HARNESS_NAMES:
                raise MatrixError(f"{name!r} has invalid status {member!r}")
            index = HARNESS_NAMES.index(member)
            if index in seen:
                raise MatrixError(f"{name!r} lists {member!r} twice")
            if index < previous:
                raise MatrixError(f"{name!r} lists harnesses out of order")
            previous = index
            seen.add(index)
            cells[index] = status
    return tuple(cells)


def _evidence_marks(name: str, evidence: str) -> tuple[str | None, dict[str, str]]:
    """Subjects and marks named in a row's evidence: (OpenProgram, {harness: mark})."""
    openprogram: str | None = None
    marks: dict[str, str] = {}
    for line in evidence.split("\n"):
        line = line.strip()
        if not line:
            continue
        subject = next((item for item in _SUBJECTS if line.startswith(item + " ")), None)
        if subject is None:
            raise MatrixError(f"evidence for {name!r} names unknown subject {line.split(' ', 1)[0]!r}")
        mark = line[len(subject) + 1 :][:1]
        if mark not in SYMBOL_SCORES:
            raise MatrixError(f"evidence for {name!r} has no mark for {subject!r}")
        if subject == "OpenProgram":
            if openprogram is not None:
                raise MatrixError(f"evidence for {name!r} lists OpenProgram twice")
            openprogram = mark
        else:
            if subject in marks:
                raise MatrixError(f"evidence for {name!r} lists {subject!r} twice")
            marks[subject] = mark
    return openprogram, marks


class _MatrixParser(HTMLParser):
    """Read the feature rows: one folded heat grid per category under ``#matrix``."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.section_count = 0
        self.matrix_position: tuple[int, int] | None = None
        self.in_section = False
        self.in_group = False
        self.in_group_summary = False
        self.group_summary: list[str] = []
        self.category = ""
        self.declared_count = 0
        self.group_rows = 0
        self.in_table = False
        self.in_row = False
        self.in_cell = False
        self.cell_scope: str | None = None
        self.cell_class = ""
        self.cell_title = ""
        self.in_evidence = False
        self.in_evidence_summary = False
        self.in_code = False
        self.cell_name: list[str] = []
        self.cell_evidence: list[str] = []
        self.cell_codes: list[str] = []
        self.codes: list[str] = []
        self.cells: list[tuple[str, str, str, tuple[str, ...], str, str]] = []
        self.outside_row_header = False
        self.headers: list[tuple[str, ...]] = []
        self.rows: list[FeatureRow] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "h2":
            if attributes.get("id") == "matrix":
                self.matrix_position = self.getpos()
                self.section_count += 1
                if self.section_count > 1:
                    raise MatrixError("duplicate canonical matrix table")
                self.in_section = True
                return
            if self.in_section:
                self.in_section = False
        if not self.in_section:
            if tag == "th" and attributes.get("scope") == "row":
                self.outside_row_header = True
            elif tag == "details" and self.outside_row_header:
                raise MatrixError("feature row exists outside the canonical matrix table")
            return
        if tag in {"details", "div", "table", "thead", "tbody", "tr", "td", "th"} and _is_hidden(attributes):
            raise MatrixError("canonical matrix table must be visible")
        if tag == "details":
            if self.in_cell:
                self.in_evidence = True
            elif self.in_group or self.in_table:
                raise MatrixError("category tables must not nest")
            else:
                self.in_group = True
                self.category = ""
                self.declared_count = 0
                self.group_rows = 0
        elif tag == "summary":
            if self.in_evidence:
                self.in_evidence_summary = True
            elif self.in_group:
                self.in_group_summary = True
                self.group_summary = []
        elif tag == "table" and self.in_group:
            if not self.category:
                raise MatrixError("feature row appears before a category")
            if "heat" not in (attributes.get("class") or "").split():
                raise MatrixError("category table is not a heat grid")
            self.in_table = True
        elif tag == "tr" and self.in_table:
            self.in_row = True
            self.cells = []
        elif self.in_row and tag in {"td", "th"}:
            self.in_cell = True
            self.cell_scope = attributes.get("scope")
            self.cell_class = (attributes.get("class") or "").strip()
            self.cell_title = (attributes.get("title") or "").strip()
            self.cell_name = []
            self.cell_evidence = []
            self.cell_codes = []
        elif self.in_cell and tag == "br":
            (self.cell_evidence if self.in_evidence else self.cell_name).append("\n")
        elif self.in_cell and tag == "code":
            self.in_code = True
            self.codes = []

    def handle_data(self, data: str) -> None:
        if self.in_group_summary:
            self.group_summary.append(data)
        elif self.in_evidence_summary or not self.in_cell:
            return
        elif self.in_evidence:
            self.cell_evidence.append(data)
            if self.in_code:
                self.codes.append(data)
        else:
            self.cell_name.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "th":
            self.outside_row_header = False
        if not self.in_section:
            return
        if tag == "code" and self.in_code:
            self.in_code = False
            if self.in_evidence:
                self.cell_codes.append("".join(self.codes))
        elif tag == "summary":
            if self.in_group_summary:
                self.in_group_summary = False
                heading = " ".join("".join(self.group_summary).split())
                match = re.fullmatch(r"\d+\s+(.+?)\s+(\d+)\s*(?:项|features)", heading)
                if not match:
                    raise MatrixError("category heading is malformed")
                self.category = match.group(1)
                self.declared_count = int(match.group(2))
            self.in_evidence_summary = False
        elif tag == "details":
            if self.in_evidence:
                self.in_evidence = False
            elif self.in_group:
                self.in_group = False
                if self.group_rows != self.declared_count:
                    raise MatrixError(
                        f"category heading count for {self.category} does not match its rows"
                    )
        elif tag in {"td", "th"} and self.in_cell:
            name = "\n".join(
                " ".join(line.split()) for line in "".join(self.cell_name).split("\n")
            ).strip()
            evidence = "\n".join(
                " ".join(line.split()) for line in "".join(self.cell_evidence).split("\n")
            ).strip()
            self.cells.append(
                (self.cell_scope or "", name, evidence, tuple(self.cell_codes), self.cell_class, self.cell_title)
            )
            self.in_cell = False
        elif tag == "tr" and self.in_row:
            self.in_row = False
            if all(cell[0] == "col" for cell in self.cells):
                self.headers.append(tuple(cell[1] for cell in self.cells))
                return
            columns = 1 + len(HARNESS_NAMES)
            if len(self.cells) != 1 + columns or self.cells[0][0] != "row":
                raise MatrixError(f"feature row does not have {columns} framework cells")
            name = self.cells[0][1]
            titles = ("OpenProgram", *HARNESS_NAMES)
            marks: list[str] = []
            for (scope, text, _evidence, _codes, classes, title), subject in zip(self.cells[1:], titles):
                if scope or text not in SYMBOL_SCORES:
                    raise MatrixError(f"{name!r} has invalid status {text!r}")
                if classes != CELL_CLASSES[text]:
                    raise MatrixError(f"{name!r} cell for {subject} is drawn as {classes!r}, not its mark {text}")
                if title != subject:
                    raise MatrixError(f"{name!r} cell for {subject} is titled {title!r}")
                marks.append(text)
            self.rows.append(
                FeatureRow(name=name, evidence=self.cells[0][2], category=self.category, cells=tuple(marks),
                           codes=self.cells[0][3])
            )
            self.group_rows += 1
        elif tag == "table":
            self.in_table = False


def _section(source: str, start_marker: str, end_marker: str) -> str:
    start = source.find(start_marker)
    end = source.find(end_marker, start + 1) if start >= 0 else -1
    if start < 0 or end < 0:
        raise MatrixError(f"missing published section {start_marker}")
    return source[start:end]


def _raw_rows(section: str, cells: int, label: str) -> list[tuple[str, ...]]:
    """The body rows of a published table as cell HTML."""
    rows: list[tuple[str, ...]] = []
    for attrs, body in re.findall(r"<tr([^>]*)>(.*?)</tr>", section, re.DOTALL):
        if 'scope="col"' in body:
            continue
        if _hidden_attrs(attrs):
            raise MatrixError(f"hidden {label} row")
        values = tuple(re.findall(r"<t[hd](?:\s[^>]*)?>(.*?)</t[hd]>", body, re.DOTALL))
        if len(values) != cells:
            raise MatrixError(f"published row in {label} is malformed")
        rows.append(values)
    return rows


def _text(cell: str) -> str:
    """Cell text with line breaks kept as newlines."""
    return "\n".join(_plain(part) for part in re.split(r"<br\s*/?>", cell)).strip()


def _published_rows(section: str, cells: int, label: str) -> list[tuple[str, ...]]:
    """The body rows of a published summary table; cell line breaks become newlines."""
    return [tuple(_text(value) for value in row) for row in _raw_rows(section, cells, label)]


def _bar(fragment: str, label: str) -> tuple[float, tuple[tuple[str, float], ...]]:
    """The one share bar in ``fragment``: its total and its filled (class, width) segments.

    Segments sit end to end from zero; a track behind them spans the total.
    """
    bars = re.findall(r'<svg class="bar[^"]*" viewBox="0 0 ([0-9.]+) 1"[^>]*>(.*?)</svg>', fragment, re.DOTALL)
    if len(bars) != 1:
        raise MatrixError(f"{label} bar is missing")
    total, body = float(bars[0][0]), bars[0][1]
    segments: list[tuple[str, float]] = []
    position = 0.0
    for attrs in re.findall(r"<rect([^>]*)/>", body):
        classes = re.search(r'class="([^"]+)"', attrs)
        width = re.search(r'width="([0-9.]+)"', attrs)
        start = re.search(r'\bx="([0-9.]+)"', attrs)
        if not classes or not width:
            raise MatrixError(f"{label} bar is malformed")
        if classes.group(1) == "s-track":
            if float(width.group(1)) != total or start:
                raise MatrixError(f"{label} bar track is stale")
            continue
        if float(start.group(1) if start else 0) != position:
            raise MatrixError(f"{label} bar segments do not join")
        position += float(width.group(1))
        segments.append((classes.group(1), float(width.group(1))))
    if position > total:
        raise MatrixError(f"{label} bar overflows its total")
    return total, tuple(segments)


def _expect_bar(fragment: str, label: str, total: float, segments: Sequence[tuple[str, float]]) -> None:
    published = _bar(fragment, label)
    if published != (float(total), tuple((name, float(width)) for name, width in segments if width)):
        raise MatrixError(f"{label} bar is stale")


def _published_integers(source: str, pattern: str, label: str) -> list[int]:
    values = [
        int(next(value for value in item if value)) if isinstance(item, tuple) else int(item)
        for item in re.findall(pattern, source)
    ]
    if not values:
        raise MatrixError(f"missing published {label}")
    return values


def _published_integer(source: str, pattern: str, label: str) -> int:
    values = _published_integers(source, pattern, label)
    if len(set(values)) != 1:
        raise MatrixError(f"published {label} values disagree: {values}")
    return values[0]


def _identity(value: str) -> str:
    return "".join(value.split())


def _percent(value: float) -> str:
    return f"{round(value * 100)}%"


def _harness_table(source: str) -> tuple[Harness, ...]:
    section = _section(source, '<h3 id="current-evidence"', '<h3 id="implementation-status"')
    harnesses: list[Harness] = []
    for name, version, rank, _source, _notes in _published_rows(section, 5, "versions examined"):
        if not re.fullmatch(r"[0-9][0-9A-Za-z.+-]*(?:, [0-9][0-9A-Za-z.+-]*)*", version):
            raise MatrixError(f"harness version for {name} is malformed")
        ranks = tuple(int(value) for value in re.findall(r"(?<![v\d])\d+", rank))
        if not ranks:
            raise MatrixError(f"harness rank for {name} is malformed")
        harnesses.append(Harness(name=name, versions=tuple(version.split(", ")), ranks=ranks))
    if tuple(item.name for item in harnesses) != HARNESS_NAMES:
        raise MatrixError("versions examined do not match the reference set")
    return tuple(harnesses)


def _code_path_exists(code: str) -> bool | None:
    """Whether a code span naming a repository path exists; None when it names no path."""
    path = code.split("::", 1)[0].strip()
    if "/" not in path or path.startswith("/") or " " in path or "{" in path:
        return None
    path = path.rstrip("/")
    candidates = (f"openprogram/{path}", path)
    if any((ROOT / candidate).exists() for candidate in candidates):
        return True
    # Build output (git-ignored) exists only after a build; a source checkout cannot confirm it.
    if any(_git_ignored(candidate) for candidate in candidates):
        return None
    return False


def _git_ignored(path: str) -> bool:
    try:
        completed = subprocess.run(
            ["git", "check-ignore", "-q", "--no-index", path], cwd=ROOT, capture_output=True, check=False
        )
    except OSError:
        return False
    return completed.returncode == 0


def _single_row(rows: Sequence[FeatureRow], names: set[str], label: str) -> FeatureRow:
    found = [row for row in rows if row.name in names]
    if len(found) != 1:
        raise MatrixError(f"{label} row is missing or duplicated")
    return found[0]


def _who_count(name: str, cells: tuple[str, ...], count: str, label: str) -> None:
    """A "harnesses with it" cell: its bar and its "N / 18" text."""
    have = sum(cell != "·" for cell in cells)
    full = sum(cell == "●" for cell in cells)
    if _plain(count) != f"{have} / {len(HARNESS_NAMES)}":
        raise MatrixError(f"published {label} count for {name!r} is stale")
    _expect_bar(count, f"{label} {name!r}", len(HARNESS_NAMES), (("s-full", full), ("s-part", have - full)))


@lru_cache(maxsize=2)
def _parse_rows(html: str) -> tuple[FeatureRow, ...] | str:
    """Parse the grid and everything after it, including any duplicate or misplaced rows."""
    parser = _MatrixParser()
    try:
        parser.feed(html)
    except MatrixError as error:
        # A malformed grid has the same diagnostic on a second read. Never retain its traceback.
        return str(error)
    if parser.section_count != 1:
        raise MatrixError(f"expected one canonical matrix table, found {parser.section_count}")
    if not parser.headers or len(set(parser.headers)) != 1 or parser.headers[0] not in (HEADERS, HEADERS_EN):
        raise MatrixError("framework headers are stale")
    return tuple(parser.rows)


def _grid_html(source: str) -> str:
    """Validate the summary before reusing the rows of an unchanged table.

    Split only if the HTML parser sees the actual heading at this line. A marker in
    a comment, attribute or script must never be promoted to a table.
    """
    marker = '\n<h2 id="matrix">'
    end = source.find(marker)
    if end >= 0:
        prefix = _MatrixParser()
        before = source[:end + len(marker)]
        prefix.feed(before)
        if prefix.matrix_position == (before.count("\n") + 1, 0) and not prefix.outside_row_header:
            return source[end + 1:]
    return source


@lru_cache(maxsize=1)
def _read_grid(source: str) -> tuple[tuple[FeatureRow, ...], tuple[Harness, ...], tuple[float, ...]]:
    """Reuse only the immutable grid from identical HTML. Evidence paths can change independently."""
    grid = _parse_rows(_grid_html(source))
    if isinstance(grid, str):
        raise MatrixError(grid)
    harnesses = _harness_table(source)
    if len({row.name for row in grid}) != len(grid):
        raise MatrixError("feature row is duplicated")
    if len(grid) != FEATURE_COUNT:
        raise MatrixError(f"feature row count is stale: {len(grid)}")

    columns = 1 + len(HARNESS_NAMES)
    scores = [0.0] * columns
    for row in grid:
        for index, cell in enumerate(row.cells):
            scores[index] += SYMBOL_SCORES[cell]
        openprogram, marks = _evidence_marks(row.name, row.evidence)
        expected = {
            harness: cell for harness, cell in zip(HARNESS_NAMES, row.cells[1:]) if cell != "·"
        }
        if marks != expected:
            raise MatrixError(f"evidence for {row.name!r} disagrees with its marks")
        if openprogram is not None and openprogram != row.cells[0]:
            raise MatrixError(f"evidence for {row.name!r} disagrees with the OpenProgram mark")

    return grid, harnesses, tuple(scores)


def check_matrix(path: Path) -> MatrixResult:
    source = path.read_text(encoding="utf-8")
    grid, harnesses, scores = _read_grid(source)

    def is_gap(row: FeatureRow) -> bool:
        return row.cells[0] == "·" and any(cell != "·" for cell in row.cells[1:])

    def is_only(row: FeatureRow) -> bool:
        return row.cells[0] != "·" and all(cell == "·" for cell in row.cells[1:])

    def is_only_full(row: FeatureRow) -> bool:
        return row.cells[0] == "●" and all(cell != "●" for cell in row.cells[1:])

    gaps = sum(map(is_gap, grid))
    only = sum(map(is_only, grid))
    only_full = sum(map(is_only_full, grid))
    full = sum(row.cells[0] == "●" for row in grid)
    partial = sum(row.cells[0] in "◐○" for row in grid)
    missing = sum(row.cells[0] == "·" for row in grid)

    # Rows whose evidence the page pins to specific code.
    json_row = _single_row(grid, JSON_SCHEMA_ROWS, "JSON Schema")
    if json_row.cells[0] != "●":
        raise MatrixError("JSON Schema status must remain at the user-approved matrix value")
    if not all(item in json_row.codes for item in JSON_SCHEMA_EVIDENCE):
        raise MatrixError("JSON Schema evidence is stale")
    if (
        "runtime llm(response_format=…) 的 JSON schema 结构化输出" in source
        or "runtime llm(response_format=…) JSON schema structured output" in source
    ):
        raise MatrixError("old snapshot still claims complete JSON Schema support")
    ssrf_row = _single_row(grid, SSRF_ROWS, "SSRF")
    if ssrf_row.cells[0] != "◐":
        raise MatrixError("SSRF status must match the Runtime-owned HTTP scope")
    if not all(item in ssrf_row.codes for item in SSRF_EVIDENCE):
        raise MatrixError("SSRF evidence is stale")
    for row in grid:
        for code in row.codes:
            if _code_path_exists(code) is False:
                raise MatrixError(f"evidence for {row.name!r} cites a missing path {code!r}")

    status = _section(source, '<h3 id="implementation-status"', "</table>")
    if EXPECTED_RECHECK not in status:
        raise MatrixError("recheck baseline in implementation status is stale")
    if re.findall(r"integrated candidate@([0-9a-f]{8})", source) != [EXPECTED_INTEGRATION_SNAPSHOT]:
        raise MatrixError("integration snapshot evidence is stale")

    # Counts in prose.
    feature_counts = _published_integers(
        source,
        r"(\d+) user-callable|(\d+) 个用户可调用|all (\d+) features|全部 (\d+) 项",
        "feature count",
    )
    if any(value != len(grid) for value in feature_counts):
        raise MatrixError("published feature count does not match the canonical table")
    harness_counts = _published_integers(source, r"(\d+) harnesses|(\d+) 个框架", "harness count")
    if any(value != len(HARNESS_NAMES) for value in harness_counts):
        raise MatrixError("published harness count does not match the reference set")

    # Coverage score.
    score_rows = _raw_rows(_section(source, '<h3 id="cover"', '<h2 id="ours"'), 2, "coverage score")
    names = ("OpenProgram", *HARNESS_NAMES)
    published_scores: dict[str, float] = {}
    for raw_name, raw_label in score_rows:
        name, label = _text(raw_name), _text(raw_label)
        if not re.fullmatch(r"\d+\.\d", label):
            raise MatrixError(f"published score for {name} is not numeric")
        published_scores[name] = float(label)
        _expect_bar(raw_label, f"score {name}", len(grid), (("s-full", float(label)),))
    if len(score_rows) != len(names) or set(published_scores) != set(names):
        raise MatrixError("published framework score rows are stale")
    for name, expected in zip(names, scores):
        if published_scores[name] != expected:
            raise MatrixError(f"published score for {name} does not match the canonical table")
    ordered = [float(_text(label)) for _name, label in score_rows]
    if ordered != sorted(ordered, reverse=True):
        raise MatrixError("published score rows are not ranked")

    # Confirmed share by category.
    categories = list(dict.fromkeys(row.category for row in grid))
    category_rows = _raw_rows(
        _section(source, '<h2 id="bycat"', '<h3 id="cover"'), 4, "category share"
    )
    if [_text(row[0]) for row in category_rows] != categories:
        raise MatrixError("published category rows are stale")
    for raw_category, raw_ours, raw_spread, raw_highest in category_rows:
        category, ours, spread, highest = map(_text, (raw_category, raw_ours, raw_spread, raw_highest))
        rows = [row for row in grid if row.category == category]
        shares = [
            sum(SYMBOL_SCORES[row.cells[index]] for row in rows) / len(rows)
            for index in range(len(scores))
        ]
        references = shares[1:]
        best = max(references)
        leaders = ", ".join(
            harness for harness, share in zip(HARNESS_NAMES, references) if share == best
        )
        expected_spread = (
            f"{_percent(min(references))}–{_percent(best)}[,，] ?"
            f"{re.escape(_percent(statistics.median(references)))}"
        )
        if (
            ours != _percent(shares[0])
            or not re.fullmatch(expected_spread, spread)
            or highest != f"{leaders} {_percent(best)}"
        ):
            raise MatrixError(f"published category point for {category} is stale")
        _expect_bar(
            raw_ours,
            f"category {category}",
            len(rows),
            (
                ("s-full", sum(row.cells[0] == "●" for row in rows)),
                ("s-part", sum(row.cells[0] in "◐○" for row in rows)),
            ),
        )

    # Features unconfirmed in OpenProgram.
    gaps_section = _section(source, '<h2 id="gaps"', '<h2 id="bycat"')
    published_gaps = _published_integer(
        gaps_section,
        r'<h2 id="gaps">(?:(\d+) features unconfirmed in OpenProgram|OpenProgram 未确认的 (\d+) 项)</h2>',
        "gaps",
    )
    if published_gaps != gaps:
        raise MatrixError("published gaps do not match the canonical table")
    by_identity = {_identity(row.name): row for row in grid}
    published_gap_rows: Counter[tuple[str, str]] = Counter()
    declared: dict[str, int] = {}
    actual: Counter[str] = Counter()
    group: str | None = None
    evaluate_group: str | None = None
    order: dict[str, list[tuple[int, int]]] = {}
    token = re.compile(
        r"(?:<h3([^>]*)>|<summary>)([^<]*?)[,，]\s*(\d+)(?:</h3>|</summary>)"
        r"|<tr([^>]*)>(.*?)</tr>",
        re.DOTALL,
    )
    for match in token.finditer(gaps_section):
        if match.group(2) is not None:
            group = match.group(2).strip()
            if group in declared:
                raise MatrixError("duplicate published gap detail group")
            declared[group] = int(match.group(3))
            if 'id="gaps-assess"' in (match.group(1) or ""):
                evaluate_group = group
            continue
        attrs, body = match.group(4), match.group(5)
        if 'scope="col"' in body:
            continue
        if _hidden_attrs(attrs):
            raise MatrixError("hidden gap detail row")
        (name, category, count, marks), = _raw_rows(f"<tr>{body}</tr>", 4, "gap detail")
        name, category, marks = _text(name), _text(category), _text(marks)
        if group is None:
            raise MatrixError("published gap detail row appears before a group")
        actual[group] += 1
        row = by_identity.get(_identity(name))
        if row is None or _harness_cells(name, marks) != row.cells[1:]:
            raise MatrixError("published gap detail rows do not match the canonical table")
        _who_count(name, row.cells[1:], count, "gap detail")
        order.setdefault(group, []).append(
            (sum(cell != "·" for cell in row.cells[1:]), sum(cell == "●" for cell in row.cells[1:]))
        )
        published_gap_rows[(_identity(name), category)] += 1
    expected_gap_rows = Counter(
        (_identity(row.name), row.category) for row in grid if is_gap(row)
    )
    if published_gap_rows != expected_gap_rows:
        raise MatrixError("published gap detail rows do not match the canonical table")
    if set(declared) != set(actual) or any(actual[key] != value for key, value in declared.items()):
        raise MatrixError("published gap detail group count does not match its rows")
    if any(keys != sorted(keys, reverse=True) for keys in order.values()):
        raise MatrixError("published gap detail rows are not sorted by how many harnesses have them")
    if evaluate_group is None:
        raise MatrixError("missing published gap group worth evaluating")
    evaluate = declared[evaluate_group]

    # Summary: tiles, the bar and its legend.
    summary = _section(source, '<h2 id="summary"', '<h2 id="gaps"')
    tiles = dict(re.findall(r'<li data-count="([a-z]+)"><b>(\d+)</b>', summary))
    expected_tiles = {
        "full": full, "partial": partial, "evaluate": evaluate, "other": missing - evaluate,
    }
    if tuple(tiles) != TILES or any(int(tiles[key]) != value for key, value in expected_tiles.items()):
        raise MatrixError("published summary tiles do not match the canonical table")
    out_of_scope = gaps - evaluate
    nobody = missing - gaps
    segments = tuple(zip(SUMMARY_SEGMENTS, (full, partial, evaluate, out_of_scope, nobody)))
    _expect_bar(summary, "summary", len(grid), segments)
    legend = re.findall(r'<li><span class="sw ([a-z-]+)"></span>[^<]*?(\d+)</li>', summary)
    if [(name, int(value)) for name, value in legend] != list(segments):
        raise MatrixError("published summary legend does not match the canonical table")

    # Features confirmed only in OpenProgram.
    ours_section = _section(source, '<h2 id="ours"', '<h2 id="matrix"')
    published_only = _published_integer(
        ours_section,
        r"(\d+) features confirmed only in OpenProgram|只在 OpenProgram 确认的 (\d+) 项",
        "OpenProgram-only count",
    )
    if published_only != only:
        raise MatrixError("published OpenProgram-only count does not match the canonical table")
    published_only_full = _published_integer(
        ours_section,
        r"(\d+) are fully confirmed \(●\) only in OpenProgram|只有 OpenProgram 完整确认（●）的有 (\d+) 项",
        "OpenProgram-only (●) count",
    )
    if published_only_full != only_full:
        raise MatrixError("published OpenProgram-only (●) count does not match the canonical table")
    published_only_rows: Counter[str] = Counter()
    for name, _evidence, marks in _published_rows(ours_section, 3, "OpenProgram-only detail"):
        row = by_identity.get(_identity(name))
        if row is None or _harness_cells(name, marks) != row.cells[1:]:
            raise MatrixError("published OpenProgram-only detail rows do not match the canonical table")
        published_only_rows[_identity(name)] += 1
    if published_only_rows != Counter(_identity(row.name) for row in grid if is_only_full(row)):
        raise MatrixError("published OpenProgram-only detail rows do not match the canonical table")

    return MatrixResult(
        feature_count=len(grid),
        harness_count=len(harnesses),
        openprogram_score=scores[0],
        openprogram_full=full,
        openprogram_partial=partial,
        openprogram_gaps=gaps,
        openprogram_evaluate=evaluate,
        openprogram_only=only,
        openprogram_only_full=only_full,
        json_schema_status=json_row.cells[0],
        ssrf_status=ssrf_row.cells[0],
        harnesses=harnesses,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "path",
        nargs="?",
        type=Path,
        default=Path("docs/reference/design/framework-comparison/feature-matrix.html"),
    )
    args = parser.parse_args(argv)
    try:
        result = check_matrix(args.path)
    except (OSError, MatrixError) as exc:
        parser.exit(1, f"feature-matrix: {exc}\n")
    print(
        "feature-matrix: "
        f"features={result.feature_count} "
        f"harnesses={result.harness_count} "
        f"openprogram_score={result.openprogram_score:g} "
        f"openprogram_full={result.openprogram_full} "
        f"openprogram_partial={result.openprogram_partial} "
        f"openprogram_gaps={result.openprogram_gaps} "
        f"openprogram_evaluate={result.openprogram_evaluate} "
        f"openprogram_only={result.openprogram_only} "
        f"openprogram_only_full={result.openprogram_only_full}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
