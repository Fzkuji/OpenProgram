"""Local checks before a draft or an edit goes to a reader."""

import csv
import re
from collections import Counter
from fractions import Fraction

PARAGRAPH = re.compile(r"(\r?\n[ \t]*\r?\n(?:[ \t]*\r?\n)*)")
NUMBER = re.compile(r"\d+(?:[,.]\d+)*")
PROTECTED = re.compile(
    r"\\(?:[a-zA-Z]*cite[a-zA-Z]*|[a-zA-Z]*ref|label)\*?(?:\[[^\]]*\])*\{[^}]+\}"
    r"|\$\$.*?\$\$|\$[^$\n]+\$|\\\(.*?\\\)|\\\[.*?\\\]"
    r"|\b[A-Z]{2,}[A-Z0-9-]*\b|[+\-−]?\d+(?:[,.]\d+)*(?:\\?%|％)?", re.S
)


def _phrases(text: str) -> set[tuple[str, ...]]:
    tokens = re.findall(r"[^\W_]+", re.sub(r"[\u4e00-\u9fff]", r" \g<0> ", text.casefold()))
    return {tuple(tokens[i:i + 12]) for i in range(len(tokens) - 11)}


def _table(text: str) -> list[list[str]]:
    """Distinguish a rectangular numeric export from prose containing commas."""
    try:
        rows = list(csv.reader(text.splitlines(), skipinitialspace=True, strict=True))
    except csv.Error:
        return []
    if len(rows) < 2 or len(rows[0]) < 2:
        return []
    if any(len(row) != len(rows[0]) or not any(re.match(r"[+-]?\d", cell) for cell in row)
           for row in rows[1:]):
        return []
    return rows


def _differences(draft: str, metric: str, values: dict[str, str], limits: dict[str, str],
                 missing: set[str]) -> dict[str, str]:
    """Match reported differences to a measured value and a separately stated limit."""
    unit = re.search(r"\(([a-zA-Zµμ/]+)\)\s*$", metric)
    if not unit:
        return {}
    pattern = re.compile(r"(?<![\w.,])(\d+(?:\.\d+)?)\s*" + re.escape(unit[1]) + r"(?![A-Za-z/])")
    reported = set(pattern.findall(draft))
    targets = {Fraction(v): v for v in reported & missing}
    proofs = {}
    for other, text in limits.items():
        for limit in reported.intersection(pattern.findall(text)):
            for name, value in values.items():
                if value not in reported:
                    continue
                delta = Fraction(value) - Fraction(limit)
                if abs(delta) in targets:
                    proofs[targets[abs(delta)]] = f"{name}: {value} - {limit} ({other}) = {delta} {unit[1]}"
    return proofs


def _numbers(draft: str, notes: dict[str, str], analysis: bool) -> tuple[set[str], list[str]]:
    """Prove exact changes only. The reviewer still checks attribution, units and direction."""
    tables = {key: rows for key, text in notes.items() if (rows := _table(text))}
    missing = set(NUMBER.findall(draft))
    for key, text in notes.items():
        if key in tables:
            text = " ".join(cell for row in tables[key] for cell in row)
        missing.difference_update(NUMBER.findall(text))
    proofs = []
    if not missing:
        return missing, proofs
    limits = {key: text for key, text in notes.items() if key not in tables}
    percentages = missing.intersection(re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)\s*\\?[%％]", draft))
    for key, (header, *rows) in tables.items():
        if not all(row[0] for row in rows) or len({row[0] for row in rows}) != len(rows):
            continue
        for index, metric in enumerate(header[1:], 1):
            values = {row[0]: row[index].strip() for row in rows}
            differences = _differences(draft, metric, values, limits, missing)
            missing.difference_update(differences)
            proofs.extend(f"{key}, {metric}, {proof}" for proof in differences.values())
            if not (analysis and percentages and len(rows) == 2):
                continue
            if not all(re.fullmatch(r"\d+(?:\.\d+)?", x) for x in values.values()):
                continue
            first, second = map(Fraction, values.values())
            for value in percentages:
                if first and abs(second - first) * 100 == Fraction(value) * first:
                    missing.discard(value)
                    proofs.append(f"{key}, {metric}, {rows[0][0]} to {rows[1][0]}: "
                                  f"{first} to {second} ({'-' if second < first else '+'}{value}%)")
    return missing, proofs


def inspect_draft(draft: str, notes: dict[str, str], reference: str, output: str,
                  role: str) -> tuple[list[str], list[str]]:
    """Return blocking issues and the calculations the reviewer needs to check."""
    issues = []
    if not draft.strip():
        issues.append("The passage is empty.")
    if reference and _phrases(reference) & _phrases(draft):
        issues.append("Rephrase the passage copied from the style example.")
    if output == "LaTeX" and re.search(r"(?m)^\s*(?:```|#{1,6} )|\\(?:documentclass|(?:begin|end)\{document\})", draft):
        issues.append("Return a LaTeX fragment, without fences, Markdown headings or a document wrapper.")
    # A proposed experiment may introduce new settings, but never measured results.
    if role == "design":
        return issues, []
    missing, proofs = _numbers(draft, notes, role == "analysis")
    if missing:
        issues.append(f"Numbers without evidence: {sorted(missing)}")
    return issues, proofs


def apply_edits(draft: str, edits: list[dict], notes: dict[str, str], phase: str, role: str) -> str:
    """Apply a single non-overlapping patch; an invalid proposal preserves the whole draft."""
    parts = PARAGRAPH.split(draft)
    boundary = len(parts)
    for edit in sorted(edits, key=lambda item: item["at"], reverse=True):
        if type(edit["at"]) is not int or type(edit["count"]) is not int:
            return draft
        start = 2 * (edit["at"] - 1)
        end = start + 2 * edit["count"] - 1
        new = edit["text"].strip()
        if not (0 <= start < end <= boundary and new and edit["reason"].strip()):
            return draft
        if not edit["facts"] or not set(edit["facts"]) <= notes.keys():
            return draft
        sources = {key: notes[key] for key in edit["facts"]}
        if role != "design" and _numbers(new, sources, role == "analysis")[0]:
            return draft
        if phase == "language":
            if start + 1 != end or PARAGRAPH.search(new):
                return draft
            if Counter(PROTECTED.findall(parts[start])) != Counter(PROTECTED.findall(new)):
                return draft
        parts[start:end] = [new]
        boundary = start
    candidate = "".join(parts)
    headings = re.compile(r"^#{1,6} .+$", re.M)
    return candidate if headings.findall(candidate) == headings.findall(draft) else draft
