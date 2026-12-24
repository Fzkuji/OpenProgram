"""Finds in a Word, PowerPoint or Excel file the place that is selected in the ONLYOFFICE editor.

The editor names nothing that the file has: its document model numbers paragraphs
its own way. So the editor tells what the selection says and what stands around it
(``office_editor/selection/selection.js``), and this module looks that up in the file.
A place is certain only when it alone fits. Otherwise the places that say the same are
given for the user to choose from.
"""
from __future__ import annotations

import re
import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from typing import Any, NamedTuple

from ._office import (
    _LAST_COLUMN, _LAST_ROW, _Package, _Slides, _Word, _Workbook, _all, _attr, _box, _child, _letters, _name,
    _numbered, _place, _range,
)

#: More places than these are not offered: the content is easier to choose from.
MOST_PLACES = 8
#: A longer selection is not looked up.
MOST_PARAGRAPHS = 2000
MOST_CELLS = 200
_NEIGHBOUR_CHARS = 80
_IGNORED = re.compile("[\\s\\x00-\\x1f\\u00ad\\u200b-\\u200f\\u2060\\ufeff\\ufffc\\ue000-\\uf8ff]+")
_NOT_TEXT = frozenset({"drawing", "pict", "object", "AlternateContent", "oMath", "oMathPara"})


class Entry(NamedTuple):
    """A paragraph with words."""

    prefix: str
    number: int
    text: str
    #: What it says for a comparison; a paragraph with tracked deletions says two things.
    keys: frozenset[str]


#: The paragraphs that follow each other: the text of a part, a text box, a shape or a table's cell of a slide.
Stream = list[Entry]


def key(text: str) -> str:
    """The text without what the editor and the file may write differently: spaces, line breaks and invisible characters."""
    return _IGNORED.sub("", unicodedata.normalize("NFKC", text).replace("\u2010", "-").replace("\u2011", "-"))


# ---- the paragraphs of a file ---------------------------------------------


def _said(node: ET.Element, deleted: bool = False) -> str:
    """The words of a Word paragraph without its pictures, formulas and text boxes; ``deleted`` adds tracked deletions."""
    out = []
    for child in node:
        name = _name(child)
        if name == "t" or name == "delText" and deleted:
            out.append(child.text or "")
        elif name in ("tab", "ptab", "br", "cr"):
            out.append(" ")
        elif name == "noBreakHyphen":
            out.append("-")
        elif name not in _NOT_TEXT and name not in _Word._SKIPPED and (deleted or name not in ("del", "moveFrom")):
            out.append(_said(child, deleted))
    return "".join(out)


def _word_part(package: _Package, part: str, prefix: str) -> list[Stream]:
    root = package.tree(part)
    numbers = _numbered(root)
    streams: list[Stream] = [[]]

    def walk(node: ET.Element, stream: Stream) -> None:
        for child in node:
            name = _name(child)
            if name in _Word._SKIPPED:
                continue
            if name == "AlternateContent":
                # The same text box twice, for newer and for older versions of Word.
                chosen = _child(child, "Choice")
                chosen = _child(child, "Fallback") if chosen is None else chosen
                if chosen is not None:
                    walk(chosen, stream)
                continue
            if name == "txbxContent":
                streams.append(inside := [])
                walk(child, inside)
                continue
            if name == "p" and id(child) in numbers:
                text = _said(child)
                if key(text):
                    stream.append(Entry(prefix, numbers[id(child)], text.strip(), frozenset({key(text), key(_said(child, True))})))
            walk(child, stream)

    if root is not None:
        walk(root, streams[0])
    return streams


def _word(package: _Package) -> list[Stream]:
    main = package.main("word/document.xml")
    streams = _word_part(package, main, "")
    for kind in ("footnotes", "endnotes", "header", "footer"):
        for part in package.of_kind(main, kind):
            streams += _word_part(package, part, part.rpartition("/")[2].removesuffix(".xml") + ":")
    return [stream for stream in streams if stream]


def _shapes(root: ET.Element | None, holder: ET.Element | None, prefix: str) -> Iterator[Stream]:
    """The paragraphs of each shape and table cell in ``holder``, which is ``root`` or stands in it."""
    numbers = _numbered(root)
    older = {id(node) for fallback in _all(holder, "Fallback") for node in fallback.iter()}
    for body in _all(holder, "txBody"):
        stream = []
        for paragraph in _all(body, "p"):
            text = "".join(" " if _name(node) == "br" else node.text or "" for node in paragraph.iter() if _name(node) in ("t", "br"))
            if id(paragraph) in numbers and id(paragraph) not in older and key(text):
                stream.append(Entry(prefix, numbers[id(paragraph)], text.strip(), frozenset({key(text)})))
        if stream:
            yield stream


def _slide(deck: _Slides, number: int) -> tuple[list[Stream], list[Stream]]:
    """The paragraphs of a slide, and those of its speaker notes."""
    part, notes = deck.parts[number - 1], []
    root = deck.package.tree(part)
    for sheet in deck.package.of_kind(part, "notesSlide"):
        held = deck.package.tree(sheet)
        for shape in _all(held, "sp"):
            if _attr(_child(shape, "nvSpPr", "nvPr", "ph"), "type") == "body":
                notes += _shapes(held, shape, f"notes{number}:")
    return list(_shapes(root, root, f"slide{number}:")), notes


# ---- looking up -----------------------------------------------------------


class Run(NamedTuple):
    """Entries ``first`` to ``last`` of a stream."""

    stream: Stream
    first: int
    last: int


def _whole(streams: list[Stream], keys: list[str]) -> list[Run]:
    """Where these paragraphs stand one after the other."""
    many = len(keys)
    return [Run(stream, at, at + many - 1) for stream in streams for at in range(len(stream) - many + 1)
            if all(wanted in stream[at + step].keys for step, wanted in enumerate(keys))]


def _containing(streams: list[Stream], keys: list[str]) -> list[Run]:
    """Where these lines stand when the first and the last may be parts of a paragraph."""
    many = len(keys)

    def fits(entry: Entry, step: int) -> bool:
        wanted = keys[step]
        if many == 1:
            return any(wanted in held for held in entry.keys)
        if step == 0:
            return any(held.endswith(wanted) for held in entry.keys)
        if step == many - 1:
            return any(held.startswith(wanted) for held in entry.keys)
        return wanted in entry.keys

    return [Run(stream, at, at + many - 1) for stream in streams for at in range(len(stream) - many + 1)
            if all(fits(stream[at + step], step) for step in range(many))]


def _agrees(entries: Stream, wanted: list[str]) -> bool:
    """The entries say ``wanted`` in order, and nothing follows where the editor has nothing either."""
    return len(entries) >= len(wanted) and all(word in entry.keys for entry, word in zip(entries, wanted))


def _surrounded(run: Run, before: list[str], after: list[str], most: int) -> bool:
    """Whether up to ``most`` paragraphs on both sides are those of the editor; the nearest ones come first."""
    ahead, behind = run.stream[:run.first][::-1], run.stream[run.last + 1:]
    return (_agrees(ahead, before[:most]) and _agrees(behind, after[:most])
            and bool(ahead) == bool(before) and bool(behind) == bool(after))


def _named(run: Run, words: str = "") -> dict[str, str]:
    held = run.stream[run.first:run.last + 1]
    out = {"place": _place(held[0].prefix, [held[0].number, held[-1].number]), "words": "\n".join(entry.text for entry in held)}
    # With and without tracked deletions.
    all_of_it = {"".join(pick(entry.keys, key=len) for entry in held) for pick in (min, max)}
    if key(words) and key(words) not in all_of_it:
        out["selection"] = words.strip()
    if run.first:
        out["before"] = run.stream[run.first - 1].text[-_NEIGHBOUR_CHARS:]
    if run.last + 1 < len(run.stream):
        out["after"] = run.stream[run.last + 1].text[:_NEIGHBOUR_CHARS]
    return out


def _found(runs: list[Run], certain: bool, words: str = "", near: str = "") -> dict[str, Any]:
    named = [_named(run, words) for run in runs[:MOST_PLACES]] if len(runs) <= MOST_PLACES else []
    return {"places": named, "certain": certain and len(runs) == 1, "near": near or (_named(runs[0])["place"] if runs else "")}


def _texts(value: Any) -> list[str]:
    """The texts of a list from the editor; those without words are left out."""
    return [found for item in value if isinstance(item, str) and (found := key(item))] if isinstance(value, list) else []


def _words(selection: dict[str, Any]) -> str:
    return text if isinstance(text := selection.get("text"), str) else ""


def _in_word(package: _Package, selection: dict[str, Any]) -> dict[str, Any]:
    streams, words = _word(package), _words(selection)
    keys = _texts(selection.get("paragraphs"))
    before, after = _texts(selection.get("before")), _texts(selection.get("after"))
    known = isinstance(selection.get("before"), list) and isinstance(selection.get("after"), list)
    if len(keys) > MOST_PARAGRAPHS:
        return _found([], False)
    if keys:
        runs = _whole(streams, keys)
        fitting = [run for run in runs if _surrounded(run, before, after, 1)] if known else []
        if len(runs) > 1:
            # Several say the same, so everything the editor told about the surroundings has to agree.
            fitting = [run for run in fitting if _surrounded(run, before, after, max(len(before), len(after)))]
        if len(fitting) == 1:
            return _found(fitting, selection.get("kind") != "drawing", words)
        if runs:
            return _found(runs, False, words)
    elif lines := _texts(words.split("\n")):
        return _found(_containing(streams, lines), False, words)
    # Nothing fits: the content opens where a neighbour stands.
    beside = next((runs for neighbour in [*before, *after] if len(runs := _whole(streams, [neighbour])) == 1), [])
    return _found([], False, near=_named(beside[0])["place"] if beside else "")


def _in_slides(package: _Package, selection: dict[str, Any]) -> dict[str, Any]:
    deck = _Slides(package)
    given = selection.get("slides")
    numbers = [number for number in given if type(number) is int and 1 <= number <= deck.count] if isinstance(given, list) else []
    if not numbers:
        return _found([], False)
    kind, words = selection.get("kind"), _words(selection)

    def slides(certain: bool) -> dict[str, Any]:
        """The slides themselves."""
        places = [{"place": f"slide{number}", "words": "\n".join(entry.text for stream in _slide(deck, number)[0] for entry in stream)}
                  for number in numbers[:MOST_PLACES]]
        return {"places": places, "certain": certain and len(numbers) == 1, "near": f"slide{numbers[0]}"}

    if kind == "slides" or len(numbers) > 1:
        return slides(kind == "slides")
    body, notes = _slide(deck, numbers[0])
    streams = body + notes
    paragraph = selection.get("paragraph")
    within = _texts(selection.get("within"))
    # The shape the cursor is in, by all it says.
    shape = [stream for stream in streams if within and len(stream) == len(within) and _agrees(stream, within)]
    streams = shape or streams
    if lines := _texts(words.split("\n")):
        runs = _containing(streams, lines) if kind != "shapes" else _whole(streams, lines)
    elif isinstance(paragraph, str) and key(paragraph):
        runs = _whole(streams, [key(paragraph)])
    else:
        # A picture, or nothing: only the slide has a name.
        return slides(False)
    if not runs:
        return {**slides(False), "places": []} if kind == "text" else slides(False)
    return _found(runs, bool(shape) or not within, words, f"slide{numbers[0]}")


def _same_cell(shown: str, value: str) -> bool:
    """Whether both can be one cell. Numbers and dates are written differently and say nothing."""
    ours, theirs = key(value).casefold(), key(shown).casefold()
    if ours in ("true", "false") or not theirs.strip("#") or re.search(r"\d", ours + theirs):
        return True
    return ours == theirs


def _in_cells(package: _Package, selection: dict[str, Any]) -> dict[str, Any]:
    book = _Workbook(package)
    sheet = next((sheet for sheet in book.sheets if sheet.name == selection.get("sheet") and not sheet.chart), None)
    given = selection.get("areas")
    areas = [_box(area.replace("$", "")) for area in given[:MOST_PLACES + 1] if isinstance(area, str)] if isinstance(given, list) else []
    if sheet is None or not areas or len(areas) > MOST_PLACES or None in areas or selection.get("kind") == "drawing":
        return _found([], False)
    boxes = [(min(box[0], box[2]), min(box[1], box[3]), max(box[0], box[2]), max(box[1], box[3])) for box in areas if box]
    #: Whole rows and columns end where the sheet does.
    open_ended = any(box[2] == _LAST_ROW or box[3] == _LAST_COLUMN for box in boxes)
    last_row = last_column = 0
    held: list[dict[tuple[int, int], Any]] = [{} for _box_ in boxes]
    for number, cells in book.rows(sheet.key):
        if not open_ended and number > max(box[2] for box in boxes):
            break
        last_row, last_column = number, max(last_column, *cells)
        for (top, left, bottom, right), inside in zip(boxes, held):
            if top <= number <= bottom:
                inside.update({(number, column): cell for column, cell in cells.items()
                               if left <= column <= right and len(inside) <= MOST_CELLS})
    places = []
    for (top, left, bottom, right), inside in zip(boxes, held):
        bottom = max(top, last_row) if bottom == _LAST_ROW else bottom
        right = max(left, last_column) if right == _LAST_COLUMN else right
        one = (top, left) == (bottom, right)
        lines = [str(cell) if one else f"{_letters(column)}{row}: {cell}" for (row, column), cell in list(inside.items())[:MOST_CELLS]]
        places.append({"sheet": sheet.name, "range": _range((top, left, bottom, right)),
                       "words": "\n".join([*lines, *(["[…]"] if len(inside) > MOST_CELLS else [])])})
    first = held[0].get(boxes[0][:2])
    said = selection.get("first")
    fits = not isinstance(said, str) or bool(first and first.formula) or _same_cell(said, first.value if first else "")
    return {"places": places, "certain": len(places) == 1 and fits, "near": ""}


def find(package: _Package, kind: str, selection: dict[str, Any]) -> dict[str, Any]:
    """``places`` that the selection may be, whether the only one is ``certain``, and what is ``near`` when none fits.

    ``kind`` is ``word``, ``slide`` or ``cell``.
    """
    return {"word": _in_word, "slide": _in_slides, "cell": _in_cells}[kind](package, selection)
