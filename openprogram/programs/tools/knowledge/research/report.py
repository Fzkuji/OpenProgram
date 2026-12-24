"""The check of a report against what was read, and its numbered sources.

The agent cites a source by its number in the research (``[S3]``) or by a link
to its address. ``analyse`` turns the text into one marked Markdown text from
which every output is made (``export``):

* a citation of a source that was read becomes the source's number in the
  report, counted in the order of the first citations;
* a statement that cites nothing that was read is marked, and one the agent
  declares its own conclusion (``[own]``) is marked as that;
* a figure that stands in none of the sources a statement cites is marked.

A statement is one sentence of a paragraph, a list entry or a quotation, or one
row of a table. Headings, questions, code and sentences of a few words are none.
The marks are characters of Unicode's private use area, which no text contains;
the renderers replace them.
"""
from __future__ import annotations

import bisect
import re
from collections.abc import Callable
from typing import Any

from . import ledger

CITE_OPEN, CITE_CLOSE = "\ue020", "\ue021"
NO_SOURCE, OWN, FIGURE = "\ue010", "\ue011", "\ue012"
MARKS = re.compile(f"{CITE_OPEN}(\\d+){CITE_CLOSE}|[{NO_SOURCE}{OWN}{FIGURE}]")
_PRIVATE = re.compile("[\ue000-\uf8ff]")

#: ``[S3]``, ``[S3, S5]``, ``[S3](address)``; ``[own]``.
_CITATION = re.compile(r"(?P<gap>[ \t]*)\[\s*S\d+(?:\s*[,;，、]\s*S?\d+)*\s*\](?:\([^()\s]*\))?")
_OWN = re.compile(r"[ \t]*\[\s*own\s*\]", re.IGNORECASE)
_LINK = re.compile(r"\[(?:[^\[\]]|\[[^\[\]]*\])*\]\((?P<url>https?://(?:[^()\s]|\([^()\s]*\))+)(?:\s+\"[^\"]*\")?\)|<(?P<auto>https?://[^>\s]+)>"
                   r"|(?<![(\[<])(?P<bare>https?://[^\s<>\"'`|()\[\]]+)")
_CODE = re.compile(r"(`+)(?!`).+?(?<!`)\1(?!`)", re.DOTALL)
_SOURCES_HEADING = re.compile(
    r"\W*(?:\d+[.、)]?\s*)?(sources?|references?|bibliography|works cited|参考(?:文献|资料|来源)?|资料来源|信息来源|来源|引用(?:来源|资料)?)\W*",
    re.IGNORECASE)
_END = re.compile(r"(?P<cjk>[。！？]+[”’」』）\"']*)|(?P<latin>[.!?…]+[\"'”’)\]*_]*)(?=\s|$|[\ue000-\uf8ff])")
_SHORT = frozenset("e.g i.e etc vs cf dr mr mrs ms prof fig no st approx al inc ltd co corp jan feb mar apr jun jul aug sep sept oct nov dec u.s u.k vol pp p ca est".split())
_NUMBER = re.compile(r"(?<![\w.])\d{1,3}(?:[,\u00a0\u202f' ]\d{3})+(?:\.\d+)?|(?<![\w.])\d+(?:\.\d+)?")
_UNITS = {"thousand": 1e3, "k": 1e3, "million": 1e6, "mn": 1e6, "m": 1e6, "billion": 1e9, "bn": 1e9, "b": 1e9,
          "trillion": 1e12, "tn": 1e12, "千": 1e3, "万": 1e4, "百万": 1e6, "千万": 1e7, "亿": 1e8, "万亿": 1e12}
_UNIT = re.compile(r"\s?(thousand|million|billion|trillion|万亿|百万|千万|千|万|亿|mn|bn|tn|[kmb](?![a-z]))", re.IGNORECASE)
_CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_WORD = re.compile(r"[^\W\d_]{2,}")

#: What is listed one by one; the counts go on.
MAX_LISTED = 200


class Numbers:
    """The figures of a source's text, to look one up."""

    def __init__(self, text: str) -> None:
        self.values = sorted({value * scale for value, _step, scale in figures(text)}
                             | {value for value, _step, _scale in figures(text)})

    def holds(self, value: float, step: float, scale: float) -> bool:
        wanted, room = value * scale, 0.5 * step * scale * 1.0001
        at = bisect.bisect_left(self.values, wanted - room)
        return at < len(self.values) and self.values[at] <= wanted + room


def figures(text: str) -> list[tuple[float, float, float]]:
    """The numbers of a text as ``(value, step of its last digit, scale of its unit)``."""
    found = []
    for match in _NUMBER.finditer(text):
        digits = re.sub(r"[,\u00a0\u202f' ]", "", match.group())
        if len(digits) > 18:
            continue
        unit = _UNIT.match(text, match.end())
        decimals = len(digits.partition(".")[2])
        found.append((float(digits), 10.0 ** -decimals, _UNITS[unit.group(1).lower()] if unit else 1.0))
    return found


def _telling(value: float, step: float) -> bool:
    """Whether a number says something: a single digit stands in every text."""
    return value >= 10 or step < 1


def _sentences(text: str) -> list[tuple[int, int]]:
    """The spans of the sentences; citations behind the full stop belong to the sentence before it."""
    spans, start = [], 0
    for match in _END.finditer(text):
        if match.start() < start:
            continue
        if match["latin"]:
            before = text[start:match.start()].rsplit(None, 1)[-1:] or [""]
            word = before[0].lstrip("([\"'“‘*_").lower()
            rest = text[match.end():].lstrip()
            if match["latin"][0] == "." and (word in _SHORT or len(word) == 1 and word.isalpha() or rest[:1].islower()):
                continue
        end = match.end()
        follow = re.match(f"(?:\\s*(?:{CITE_OPEN}\\d+{CITE_CLOSE}|{OWN}))+", text[end:])
        end += follow.end() if follow else 0
        spans.append((start, end))
        start = end
    if text[start:].strip():
        spans.append((start, len(text)))
    return spans


def _is_statement(text: str) -> bool:
    plain = re.sub(r"[*_~#>]", "", MARKS.sub("", text)).strip()
    if not plain or plain[-1] in ":：?？":
        return False
    return len(_CJK.findall(plain)) >= 8 or len(_WORD.findall(plain)) >= 5


class _Check:
    """One report being checked."""

    def __init__(self, sources: list[dict], text_of: Callable[[int], str]) -> None:
        self.by_number = {int(source["n"]): source for source in sources}
        self.by_key = {ledger.key_of(source["address"]): int(source["n"]) for source in sources}
        for source in sources:
            for other in source.get("also") or []:
                self.by_key.setdefault(ledger.key_of(other), int(source["n"]))
        self.text_of = text_of
        self.order: list[int] = []
        self.unknown: list[str] = []
        self.unread: list[str] = []
        self.unsourced: list[str] = []
        self.own: list[str] = []
        self.figures: list[dict] = []
        self.statements = 0
        self._numbers: dict[int, Numbers | None] = {}

    def number(self, n: int) -> str:
        if n not in self.order:
            self.order.append(n)
        return f"{CITE_OPEN}{self.order.index(n) + 1}{CITE_CLOSE}"

    def _citation(self, match: re.Match) -> str:
        marks = []
        for n in re.findall(r"\d+", match.group().partition("]")[0]):
            if int(n) in self.by_number:
                marks.append(self.number(int(n)))
            elif f"S{n}" not in self.unknown:
                self.unknown.append(f"S{n}")
        return match["gap"] + "".join(marks) if marks else ""

    def _link(self, match: re.Match) -> str:
        address = match["url"] or match["auto"] or match["bare"]
        tail = ""
        if match["bare"]:
            address = ledger.addresses(address)[0]
            tail = match["bare"][len(address):]
        n = self.by_key.get(ledger.key_of(address))
        if n is None:
            if address not in self.unread:
                self.unread.append(address)
            return match.group()
        kept = match.group()[:len(match.group()) - len(tail)] if tail else match.group()
        return f"{kept}{self.number(n)}{tail}"

    def marked(self, raw: str) -> str:
        """``raw`` with its citations as marks; code stays as it is."""
        out, at = [], 0
        for code in _CODE.finditer(raw):
            out += [self._cites(raw[at:code.start()]), code.group()]
            at = code.end()
        return "".join([*out, self._cites(raw[at:])])

    def _cites(self, text: str) -> str:
        return _OWN.sub(OWN, _LINK.sub(self._link, _CITATION.sub(self._citation, text)))

    def _held(self, n: int) -> Numbers | None:
        if n not in self._numbers:
            text = self.text_of(n) if self.by_number[n].get("kind") in ("page", "file") else ""
            self._numbers[n] = Numbers(text) if text else None
        return self._numbers[n]

    def _missing(self, text: str, cited: list[int]) -> list[str]:
        """The figures of a statement none of its sources holds; none when a source's text is not known."""
        held = [self._held(self.order[k - 1]) for k in cited]
        if not held or any(one is None for one in held):
            return []
        plain = ledger._ADDRESS.sub(" ", MARKS.sub(" ", _CODE.sub(" ", text)))
        missing = []
        for match in _NUMBER.finditer(plain):
            (value, step, _), = figures(match.group())[:1] or [(0.0, 1.0, 1.0)]
            unit = _UNIT.match(plain, match.end())
            scale = _UNITS[unit.group(1).lower()] if unit else 1.0
            if _telling(value, step) and not any(
                    one.holds(value, step, scale) or one.holds(value, step, 1.0) for one in held if one is not None):
                missing.append(match.group() + (unit.group() if unit else ""))
        return missing

    def judge(self, text: str) -> str:
        """The mark a statement gets, or ``""``."""
        if OWN not in text and not _is_statement(text):
            return ""
        self.statements += 1
        shown = shown_text(text)
        if OWN in text:
            self.own.append(shown)  # counted as often as its mark stands in the report
        cited = [int(k) for k in re.findall(f"{CITE_OPEN}(\\d+){CITE_CLOSE}", text)]
        if not cited:
            if OWN in text:
                return ""
            self.unsourced.append(shown)
            return NO_SOURCE
        missing = self._missing(text, cited)
        if missing:
            self.figures.append({"text": shown, "figures": missing, "sources": sorted(set(cited))})
            return FIGURE
        return ""

    def block(self, raw: str) -> str:
        text = self.marked(raw)
        hidden = _CODE.sub(lambda code: "\ue001" * len(code.group()), text)
        out = []
        for start, end in _sentences(hidden):
            piece = text[start:end]
            body = piece.rstrip()
            out.append(body + self.judge(body) + piece[len(body):])
        return "".join(out)

    def row(self, cells: list[str], exempt: bool) -> list[str]:
        texts = [self.marked(cell) for cell in cells]
        if exempt or not texts:
            return texts
        whole = "  ".join(texts)
        self.statements += 1
        if OWN in whole:
            self.own.append(" | ".join(shown_text(text) for text in texts))
        if CITE_OPEN not in whole and OWN not in whole:
            self.unsourced.append(" | ".join(shown_text(text) for text in texts))
            texts[-1] += NO_SOURCE
        elif CITE_OPEN in whole:
            cited = [int(k) for k in re.findall(f"{CITE_OPEN}(\\d+){CITE_CLOSE}", whole)]
            missing = self._missing(whole, cited)
            if missing:
                self.figures.append({"text": " | ".join(shown_text(text) for text in texts), "figures": missing,
                                     "sources": sorted(set(cited))})
                texts[-1] += FIGURE
        return texts


def shown_text(text: str) -> str:
    """A statement as a list shows it: without marks and Markdown."""
    text = re.sub(r"\[([^\[\]]*)\]\([^()\s]*\)", r"\1", MARKS.sub("", text))
    return " ".join(re.sub(r"(\*\*|__|`)", "", text).split())[:400]


def parser():
    from markdown_it import MarkdownIt

    return MarkdownIt("commonmark", {"html": False, "breaks": True}).enable(["table", "strikethrough"])


def _without_sources(lines: list[str], tokens: list) -> tuple[list[str], str]:
    """The text without its first title and without a list of sources written by the agent, and the title."""
    drop: list[tuple[int, int]] = []
    title = ""
    headings = [(int(token.tag[1]), token.map, tokens[at + 1].content) for at, token in enumerate(tokens)
                if token.type == "heading_open" and token.level == 0]
    if headings and headings[0][0] == 1 and not any(line.strip() for line in lines[:headings[0][1][0]]):
        title = shown_text(headings[0][2])
        drop.append(tuple(headings[0][1]))
    for at, (level, span, text) in enumerate(headings):
        if _SOURCES_HEADING.fullmatch(text.strip()):
            end = next((other[1][0] for other in headings[at + 1:] if other[0] <= level), len(lines))
            drop.append((span[0], end))
    kept = [line for number, line in enumerate(lines) if not any(start <= number < end for start, end in drop)]
    return kept, title


def analyse(markdown: str, sources: list[dict], text_of: Callable[[int], str]) -> dict[str, Any]:
    """The marked text of a report with what the check found.

    ``sources`` are those of the research (``n``, ``address``, ``kind``);
    ``text_of(n)`` is the text that was read, ``""`` when it is not known."""
    text = _PRIVATE.sub("", str(markdown or "").replace("\r\n", "\n").replace("\r", "\n")).strip()
    md = parser()
    lines, title = _without_sources(text.split("\n"), md.parse(text))
    tokens = md.parse("\n".join(lines))
    check = _Check(sources, text_of)
    edits: list[tuple[int, int, int, str]] = []  # line, start, end, text
    outline: list[dict] = []
    row: list[tuple[Any, str]] = []
    head = head_cited = False

    def replace(token, new: str, after: dict[int, int]) -> None:
        """Put ``new`` where the block's text stands in the source, line by line."""
        old_lines, new_lines = token.content.split("\n"), new.split("\n")
        if len(old_lines) != len(new_lines):
            return
        for offset, (old, changed) in enumerate(zip(old_lines, new_lines, strict=True)):
            if old == changed:
                continue
            number = token.map[0] + offset
            at = lines[number].find(old, after.get(number, 0)) if number < len(lines) else -1
            if at >= 0:
                edits.append((number, at, at + len(old), changed))
                after[number] = at + len(old)

    after: dict[int, int] = {}
    for at, token in enumerate(tokens):
        if token.type == "thead_open":
            head, head_cited = True, False
        elif token.type == "thead_close":
            head = False
        elif token.type == "tr_open":
            row = []
        elif token.type == "tr_close":
            cells = [cell.content for cell, _ in row]
            texts = check.row(cells, head or head_cited)
            if head:
                head_cited = CITE_OPEN in "".join(texts)
            for (cell, _), new in zip(row, texts, strict=True):
                replace(cell, new, after)
        elif token.type == "inline":
            opener = tokens[at - 1].type
            if opener in ("th_open", "td_open"):
                row.append((_Cell(token, tokens, at), ""))
            elif opener == "heading_open":
                shown = shown_text(check.marked(token.content))
                outline.append({"level": int(tokens[at - 1].tag[1]), "text": shown, "id": f"part-{len(outline) + 1}"})
                replace(token, check.marked(token.content), after)
            else:
                replace(token, check.block(token.content), after)
    for number, start, end, new in sorted(edits, reverse=True):
        lines[number] = lines[number][:start] + new + lines[number][end:]
    return {
        "title": title, "text": "\n".join(lines).strip() + "\n", "headings": outline, "cited": check.order,
        "statements": check.statements,
        "unsourced": check.unsourced[:MAX_LISTED], "unsourced_count": len(check.unsourced),
        "own": check.own[:MAX_LISTED], "own_count": len(check.own),
        "figures": check.figures[:MAX_LISTED], "figures_count": len(check.figures),
        "unread": check.unread[:MAX_LISTED], "unknown": check.unknown[:MAX_LISTED],
    }


class _Cell:
    """A table cell's text with the line of its row, which the parser leaves to the row."""

    def __init__(self, token: Any, tokens: list, at: int) -> None:
        self.content = token.content
        self.map = token.map or next(tokens[back].map for back in range(at, -1, -1)
                                     if tokens[back].type == "tr_open" and tokens[back].map)


def looks_like_report(text: str, sources: list[dict]) -> bool:
    """Whether a reply is the report itself: an agent without the report tool writes it as its reply."""
    if len(text.strip()) < 400:
        return False
    keys = {ledger.key_of(source["address"]) for source in sources}
    cites = bool(_CITATION.search(text)) or any(ledger.key_of(address) in keys for address in ledger.addresses(text))
    return cites or len(re.findall(r"^#{1,3}\s+\S", text, re.MULTILINE)) >= 2


_CHANGED_PLAN = re.compile(r"^(?:Plan|计划)\s*[:：]\s*(?=\S)", re.IGNORECASE)


def plan_in(text: str, *, changed: bool = False) -> dict | None:
    """The plan of a reply that gives it as a title and a list: an agent without the plan tool writes it so.
    A list without a title is what the agent asks back. ``changed``: a plan is there already, and only a title
    that begins with ``Plan:`` replaces it, for the reply can be about anything."""
    title, questions = "", []
    for line in text.splitlines():
        heading = re.match(r"^#{1,4}\s+(.+?)\s*#*$", line)
        entry = re.match(r"^\s{0,3}(?:\d+(?:[.)](?:\s+|(?=[\u4e00-\u9fff]))|[、．]\s*)|[-*+]\s+)(.+)$", line)
        if heading and not title:
            title = shown_text(heading[1])
            if changed and not _CHANGED_PLAN.match(title):
                return None
            title = _CHANGED_PLAN.sub("", title)
        elif entry:
            questions.append(shown_text(entry[1]))
    questions = [question for question in questions if question][:20]
    return {"title": title, "questions": questions, "approach": ""} if title and len(questions) >= 2 else None


__all__ = ["CITE_CLOSE", "CITE_OPEN", "FIGURE", "MARKS", "NO_SOURCE", "OWN", "analyse", "looks_like_report", "parser", "plan_in",
           "shown_text"]
