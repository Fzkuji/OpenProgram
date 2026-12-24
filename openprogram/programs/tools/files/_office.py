"""The text of documents, workbooks and presentations, for the ``read`` tool and the file viewer.

This module reads Word, Excel and PowerPoint files that are ZIP archives of
XML parts (Office Open XML) with the standard library. A part's elements are
told apart by their local names: a file saved as "Strict Open XML" has other
namespaces and the same names. ``_opendocument`` reads OpenDocument files,
``_office_binary`` the formats of Office 97 to 2003 and ``_rtf`` Rich Text
Format; :func:`opened` picks the reader by the file's content.

* A document: Markdown lines (headings, lists, tables, footnotes, comments,
  text of headers and footers), paged by ``offset`` and ``limit`` like a text
  file.
* A presentation: one block per slide in presentation order, with its speaker
  notes. ``offset`` and ``limit`` count slides.
* A workbook: tab-separated rows with their row numbers and column letters. A
  cell shows its saved value and its formula; merged ranges, comments and
  charts follow the rows. ``cells`` names a sheet, a range or both; ``offset``
  and ``limit`` count rows from the start of that range.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterator
import contextlib
from dataclasses import dataclass, field
import datetime
import hashlib
import io
import itertools
import mimetypes
import os
from pathlib import Path
import posixpath
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, NamedTuple, Protocol
import xml.etree.ElementTree as ET
import zipfile
import zlib

WORD = frozenset({".docx", ".docm", ".dotx", ".dotm"})
EXCEL = frozenset({".xlsx", ".xlsm", ".xltx", ".xltm"})
POWERPOINT = frozenset({".pptx", ".pptm", ".potx", ".potm", ".ppsx", ".ppsm"})
#: OpenDocument, Office 97 to 2003, WPS Office (the same binary formats) and Rich Text Format.
DOCUMENTS = WORD | {".odt", ".ott", ".doc", ".dot", ".wps", ".rtf"}
WORKBOOKS = EXCEL | {".ods", ".ots", ".xls", ".xlt", ".et", ".xlsb"}
PRESENTATIONS = POWERPOINT | {".odp", ".otp", ".ppt", ".pot", ".pps", ".dps"}
#: Suffixes other kinds of file have too (a Graphviz ``.dot``, a gettext ``.pot``, a web page saved as ``.xls``).
_BY_CONTENT = frozenset({".doc", ".dot", ".wps", ".rtf", ".xls", ".xlt", ".et", ".ppt", ".pot", ".pps", ".dps"})
_COMPOUND, _ZIP, _RTF = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"PK\x03\x04", b"{\\rtf"

#: A part that is parsed whole; its tree takes about ten times this in memory.
MAX_PART_BYTES = 32 * 1024 * 1024
#: A part that is read as a stream: a sheet's cells and the shared strings.
MAX_STREAM_BYTES = 512 * 1024 * 1024
#: A longer paragraph continues on the next line, within ``read``'s line length.
LINE_CHARS = 1500
CELL_CHARS = 1000
CHART_POINTS = 40
#: A chart saved without its values shows those of the cells down to this row.
MAX_CHART_ROWS = 5000

NO_CELLS = "Error: cells names a part of a workbook (.xlsx, .xls, .ods), and {} is not one"


#: What a reader of a damaged file raises.
DAMAGED = (OSError, RuntimeError, ValueError, EOFError, LookupError, ArithmeticError, struct.error, zlib.error)

PASSWORD = "it is protected by a password; ask for a copy without one"
_NO_PROGRAM = ("{}. LibreOffice (free, libreoffice.org) or Microsoft Office can convert it, and neither was found on this "
               "computer: install one of them, or save the file as {} where it was made")


class Unreadable(Exception):
    """Why a file gives no text, worded to follow "its text cannot be read:".

    ``code`` tells the file viewer which of its own sentences to show:
    ``damaged``, ``password``, ``too_large`` or ``needs_program``.
    """

    def __init__(self, reason: str, code: str = "damaged"):
        super().__init__(reason)
        self.code = code


class OlderFormat(Unreadable):
    """A format only another program reads; ``reason`` names it and ``suffix`` is the one it has."""

    def __init__(self, reason: str, suffix: str):
        super().__init__(reason, "needs_program")
        self.suffix = suffix


# ---- what every reader gives ----------------------------------------------


class Picture(NamedTuple):
    """A picture in a file, as it is shown there. ``read`` names it only; the knowledge collections recognize its text."""

    #: Its part of the archive.
    part: str
    #: What is cut off at the left, the top, the right and the bottom, as shares of its size.
    crop: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    #: Quarter turns, clockwise.
    turns: int = 0


@dataclass
class Block:
    """A paragraph, or a table when ``rows`` is there."""

    text: str = ""
    heading: int = 0
    indent: int = 0
    label: str = ""
    rows: list[list[str]] | None = None
    #: Where it stands in the file, as the ``office-files`` skill's ``places`` names it (``p12``, ``slide3:p4``), or "".
    place: str = ""
    #: The same for each cell of a table.
    places: list[list[str]] | None = None
    pictures: tuple[Picture, ...] = ()


@dataclass
class Document:
    """``notes`` are the lines after the text: footnotes, comments, headers and footers."""

    form: str
    blocks: list[Block]
    notes: list[str] = field(default_factory=list)
    #: The place of each line of ``notes``.
    note_places: list[str] = field(default_factory=list)
    #: The bytes of a :class:`Picture`'s part, as long as the file is open.
    member: Callable[[str], bytes] | None = None


@dataclass
class Slide:
    blocks: list[Block]
    notes: str = ""
    hidden: bool = False
    #: The place of the speaker notes.
    notes_place: str = ""
    pictures: tuple[Picture, ...] = ()


class Deck(Protocol):
    form: str
    count: int

    def slide(self, number: int) -> Slide: ...


class Cell(NamedTuple):
    value: str
    formula: str = ""
    #: Whether the file holds a result; a formula that was never calculated has none.
    saved: bool = True

    def __str__(self) -> str:
        text = f"{self.value} (={self.formula})" if self.formula and self.value else self.value or f"={self.formula}"
        text = one_line(text)
        return text if len(text) <= CELL_CHARS else text[:CELL_CHARS] + "…[truncated]"


class Sheet(NamedTuple):
    name: str
    #: What the reader finds the sheet by.
    key: Any
    hidden: bool = False
    #: The sheet is one chart and has no cells.
    chart: bool = False


@dataclass
class Extras:
    """What a sheet holds beside its cells; ranges are ``(first row, first column, last row, last column)``."""

    merged: list[tuple[int, int, int, int]] = field(default_factory=list)
    comments: list[tuple[int, int, str]] = field(default_factory=list)
    #: Charts, text boxes and pictures: ``(row, column, what it shows)``.
    charts: list[tuple[int, int, str]] = field(default_factory=list)
    #: The row each picture begins at.
    pictures: list[tuple[int, Picture]] = field(default_factory=list)


class Book(Protocol):
    form: str
    sheets: list[Sheet]
    #: What a reader of this format should know, or "".
    remark: str

    def dimension(self, key: Any) -> str: ...

    def rows(self, key: Any) -> Iterator[tuple[int, dict[int, Cell]]]: ...

    def extras(self, key: Any) -> Extras: ...


def one_line(text: str) -> str:
    return re.sub(r"\s*[\r\n]+\s*", " / ", text).replace("\t", " ").strip()


def block_lines(blocks: list[Block]) -> list[str]:
    """Markdown lines; an empty line stands before a heading and around a table."""
    out: list[str] = []
    for block in blocks:
        if block.rows is not None:
            out += ["", *_table_lines(block.rows), ""]
            continue
        texts = block.text.split("\n")
        indent = "  " * block.indent
        if block.heading:
            out += ["", "#" * min(block.heading, 6) + " " + " ".join([block.label, *texts]).strip()]
        elif block.label:
            out += [f"{indent}{block.label} {texts[0]}", *(f"{indent}  {text}" for text in texts[1:])]
        else:
            out += [indent + text for text in texts]
    return out


def flat(blocks: list[Block]) -> str:
    """The blocks in one line: a table's cell, a note, a header."""
    return " / ".join(line for line in block_lines(blocks) if line)


# ---- opening ---------------------------------------------------------------


def is_office(path: str, source: str | bytes | None = None) -> bool:
    """Whether :func:`read_office` takes the file. A suffix that other kinds of file have too needs ``source``."""
    suffix = os.path.splitext(path)[1].lower()
    if suffix in _BY_CONTENT:
        return source is not None and _head(source).startswith((_COMPOUND, _ZIP, _RTF))
    if not suffix and source is not None:  # a file whose name was lost on its way, as from a chat app
        return _head(source).startswith((_COMPOUND, _RTF)) or _head(source).startswith(_ZIP) and _is_office_archive(source)
    return suffix in DOCUMENTS | WORKBOOKS | PRESENTATIONS


def _is_office_archive(source: str | bytes) -> bool:
    try:
        with zipfile.ZipFile(io.BytesIO(source) if isinstance(source, bytes) else source) as archive:
            names = set(archive.namelist())
            return bool(names & {"word/document.xml", "xl/workbook.xml", "ppt/presentation.xml", "encrypted-package"}) or (
                "content.xml" in names and archive.read("mimetype").startswith(b"application/vnd.oasis.opendocument."))
    except (OSError, KeyError, RuntimeError, ValueError, zipfile.BadZipFile, zlib.error):
        return False


def _head(source: str | bytes) -> bytes:
    if isinstance(source, bytes):
        return source[:8]
    try:
        with open(source, "rb") as stream:
            return stream.read(8)
    except OSError:
        return b""


@contextlib.contextmanager
def opened(source: str | bytes, path: str) -> Iterator[Document | Deck | Book]:
    """The reader of a file (a path of this system, or its bytes). Raises :class:`Unreadable`."""
    suffix = os.path.splitext(path)[1].lower()
    head = _head(source)
    try:
        if head.startswith(_ZIP) or not head.startswith((_COMPOUND, _RTF)):
            with zipfile.ZipFile(io.BytesIO(source) if isinstance(source, bytes) else source) as archive:
                yield _from_archive(archive, suffix)
                return
        if head.startswith(_RTF):
            from ._rtf import rtf_document
            yield rtf_document(_bytes(source))
            return
        from ._office_binary import from_compound
        reader = from_compound(_bytes(source))
    except OlderFormat as exc:
        with opened(*_converted(source, exc.suffix, str(exc))) as reader:
            yield reader
        return
    except zipfile.BadZipFile as exc:
        raise Unreadable("it is not an Office file, or it is damaged") from exc
    except ET.ParseError as exc:
        raise Unreadable(f"its XML is damaged ({exc})") from exc
    except RuntimeError as exc:  # an encrypted archive member
        raise Unreadable(PASSWORD if "password" in str(exc) else str(exc),
                         "password" if "password" in str(exc) else "damaged") from exc
    except DAMAGED as exc:
        raise Unreadable(str(exc) or type(exc).__name__) from exc
    yield reader


def _bytes(source: str | bytes) -> bytes:
    if isinstance(source, bytes):
        return source
    if os.path.getsize(source) > MAX_STREAM_BYTES:
        raise Unreadable(f"it is larger than {MAX_STREAM_BYTES // 1024 // 1024} MiB", "too_large")
    return Path(source).read_bytes()


def _from_archive(archive: zipfile.ZipFile, suffix: str) -> Document | Deck | Book:
    names = set(archive.namelist())
    if "encrypted-package" in names:  # LibreOffice 24.2 and later keep every other part inside it
        raise Unreadable(PASSWORD, "password")
    if "content.xml" in names:
        from ._opendocument import from_opendocument
        return from_opendocument(archive)
    package = _Package(archive)
    if any(name.startswith("xl/") and name.endswith(".bin") and "/worksheets/" in name for name in names):
        raise OlderFormat("it is a binary workbook (.xlsb)", ".xlsb")
    # A file with the suffix of another format is read as what it holds.
    if suffix in WORD or suffix not in EXCEL | POWERPOINT and "word/document.xml" in names:
        return _Word(package).document()
    if suffix in EXCEL or suffix not in POWERPOINT and "xl/workbook.xml" in names:
        return _Workbook(package)
    if suffix in POWERPOINT or "ppt/presentation.xml" in names:
        return _Slides(package)
    raise Unreadable("it is a ZIP archive without a document, workbook or presentation")


#: The converter the ``office-files`` skill has; it runs without this package.
_CONVERTER = Path(__file__).resolve().parents[3] / "extensions" / "skills" / "builtin" / "office-files" / "scripts" / "convert.py"
#: Longer than Office and then LibreOffice may take in ``convert.py``.
_CONVERT_TIMEOUT_S = 380
#: The last files converted, by the digest of the old one: a file is read in several pages.
_CONVERTED: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
_CONVERTED_BYTES = 64 * 1024 * 1024
#: Conversions that run, with the suffix of each file. PowerPoint works on one file at a time.
_CONVERTING: dict[str, str] = {}
_MOST_CONVERSIONS = 2
_CONVERTING_CHANGED = threading.Condition()
#: Why a conversion failed that took longer than ``_SLOW_FAILURE_S``, and when: it is not tried again for
#: ``_FAILED_FOR_S``. One that fails at once is, since a program may have been installed since.
_FAILED: OrderedDict[str, tuple[float, str, str]] = OrderedDict()
_SLOW_FAILURE_S, _FAILED_FOR_S = 20, 600


def _converted(source: str | bytes, suffix: str, reason: str) -> tuple[bytes, str]:
    """The file in the present format, made by LibreOffice or Microsoft Office. No window opens."""
    from openprogram.host.cancellation import check_cancelled

    data = _bytes(source)
    key = hashlib.sha256(suffix.encode() + b"\0" + data).hexdigest()
    def waits() -> bool:
        # The viewer and the agent often ask for the same file at once.
        return key in _CONVERTING or len(_CONVERTING) >= _MOST_CONVERSIONS or (
            suffix in PRESENTATIONS and any(other in PRESENTATIONS for other in _CONVERTING.values()))

    with _CONVERTING_CHANGED:
        while key not in _CONVERTED and waits():
            check_cancelled()
            _CONVERTING_CHANGED.wait(0.2)
        if key in _CONVERTED:
            _CONVERTED.move_to_end(key)
            return _CONVERTED[key]
        when, why, code = _FAILED.get(key, (0.0, "", ""))
        if why and time.monotonic() - when < _FAILED_FOR_S:
            raise Unreadable(why, code)
        _CONVERTING[key] = suffix
    begun, made, failed = time.monotonic(), None, None
    try:
        made = _convert(data, suffix, reason)
        return made
    except Unreadable as exc:
        failed = exc
        raise
    finally:
        with _CONVERTING_CHANGED:
            del _CONVERTING[key]
            _FAILED.pop(key, None)
            if made is not None:
                _CONVERTED[key] = made
                while len(_CONVERTED) > 1 and sum(len(held) for held, _path in _CONVERTED.values()) > _CONVERTED_BYTES:
                    _CONVERTED.popitem(last=False)
            elif failed is not None and time.monotonic() - begun > _SLOW_FAILURE_S:
                _FAILED[key] = time.monotonic(), str(failed), failed.code
                while len(_FAILED) > 100:
                    _FAILED.popitem(last=False)
            _CONVERTING_CHANGED.notify_all()


def _convert(data: bytes, suffix: str, reason: str) -> tuple[bytes, str]:
    from openprogram.host._platform.process_ownership import ProcessTreeOwner
    from openprogram.host.backend.process import run_command
    from openprogram.host.cancellation import check_cancelled

    new = ".xlsx" if suffix in WORKBOOKS else ".pptx" if suffix in PRESENTATIONS else ".docx"
    with tempfile.TemporaryDirectory(prefix="openprogram-office-", ignore_cleanup_errors=True) as folder:
        old_path, new_path = os.path.join(folder, "old" + suffix), os.path.join(folder, "new" + new)
        Path(old_path).write_bytes(data)
        try:
            done = run_command([sys.executable, "-B", str(_CONVERTER), "modern", old_path, new_path],
                               tree=ProcessTreeOwner(), shell=False, timeout=_CONVERT_TIMEOUT_S)
            check_cancelled()  # a stop of the turn ends the program, and nothing is to be said of the file
        except BaseException as exc:
            _end_office()
            if isinstance(exc, subprocess.TimeoutExpired):
                raise Unreadable(f"{reason}, and its conversion took more than {_CONVERT_TIMEOUT_S} seconds",
                                 "needs_program") from exc
            raise
        if done.returncode == _NOTHING_FOUND:
            raise Unreadable(_NO_PROGRAM.format(reason, new), "needs_program")
        if done.returncode or not os.path.isfile(new_path):
            said = one_line(done.stderr.strip())[:600]
            raise Unreadable(f"{reason}, and it could not be converted ({said or 'no file was written'})", "needs_program")
        return Path(new_path).read_bytes(), new_path


def _end_office() -> None:
    """End the Microsoft Office program of a conversion that was ended: it is not among the processes of ``convert.py``."""
    if sys.platform != "win32":
        return
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run([sys.executable, "-B", str(_CONVERTER), "leftovers"], stdin=subprocess.DEVNULL, capture_output=True,
                       timeout=30, creationflags=subprocess.CREATE_NO_WINDOW, check=False)


#: The exit code of ``convert.py modern`` when the computer has no program for it.
_NOTHING_FOUND = 3


def read_office(source: str | bytes, size: int, offset: int, limit: int, cells: str | None = None,
                *, shown: str, path: str, warning: str | None = None) -> str:
    """One read's page of the file ``source`` (a path of this system, or the bytes).

    ``shown`` is the name in the header and ``path`` what a further read takes.
    """
    lead = f"{warning}\n" if warning else ""
    try:
        with opened(source, path) as reader:
            if cells and not hasattr(reader, "sheets"):
                return NO_CELLS.format(shown)
            if isinstance(reader, Document):
                return _document_page(reader, offset, limit, shown, path, warning)
            if hasattr(reader, "count"):
                return lead + _slides_page(reader, offset, limit, shown)
            return lead + _workbook_page(reader, offset, limit, cells, shown)
    except Unreadable as exc:
        reason = str(exc)
    except ET.ParseError as exc:
        reason = f"its XML is damaged ({exc})"
    except DAMAGED as exc:
        reason = str(exc) or type(exc).__name__
    media = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return f"{lead}# {shown} (binary, {size} bytes, {media})\nIts text cannot be read: {reason}."


# ---- parts of the archive -------------------------------------------------


def _name(element: ET.Element) -> str:
    return element.tag.rpartition("}")[2] if isinstance(element.tag, str) else ""


def _attr(element: ET.Element | None, name: str, default: str = "") -> str:
    """An attribute by its local name; one without a namespace is preferred."""
    if element is None:
        return default
    if name in element.attrib:
        return element.attrib[name]
    return next((value for key, value in element.attrib.items() if key.endswith("}" + name)), default)


def _child(element: ET.Element | None, *path: str) -> ET.Element | None:
    for name in path:
        if element is None:
            return None
        element = next((child for child in element if _name(child) == name), None)
    return element


def _children(element: ET.Element | None) -> list[ET.Element]:
    return list(element) if element is not None else []


def _has(element: ET.Element, name: str) -> bool:
    return next(_all(element, name), None) is not None


def _all(element: ET.Element | None, name: str) -> Iterator[ET.Element]:
    return (node for node in element.iter() if _name(node) == name) if element is not None else iter(())


def _numbered(root: ET.Element | None) -> dict[int, int]:
    """The number of each paragraph of a part, by its element. The skill's ``places`` counts them the same way."""
    space = root.tag.rpartition("}")[0] if root is not None and isinstance(root.tag, str) else ""
    # The paragraphs of a Word part have the namespace of its root, those of a slide the one of drawings.
    word = _name(root) not in ("sld", "notes") if root is not None else False
    found = (node for node in _all(root, "p") if (node.tag.rpartition("}")[0] == space) == word)
    return {id(node): number for number, node in enumerate(found, 1)}


def _place(prefix: str, numbers: list[int]) -> str:
    if not numbers:
        return ""
    first, last = min(numbers), max(numbers)
    return f"{prefix}p{first}" + (f"-p{last}" if last > first else "")


def _number(text: str, default: int = 0) -> int:
    try:
        return int(text)
    except ValueError:
        return default


class _Package:
    """The archive, its parts and the relationships between them."""

    def __init__(self, archive: zipfile.ZipFile):
        self.archive = archive
        self._relations: dict[str, dict[str, tuple[str, str]]] = {}
        self._with_pictures: dict[str, bool] = {}

    def tree(self, part: str) -> ET.Element | None:
        """A part's XML, or None when the file has no such part."""
        try:
            info = self.archive.getinfo(part)
        except KeyError:
            return None
        with self.archive.open(info) as stream:
            data = stream.read(MAX_PART_BYTES + 1)
        if len(data) > MAX_PART_BYTES:
            raise Unreadable(f"its part {part} is larger than {MAX_PART_BYTES // 1024 // 1024} MiB", "too_large")
        return ET.fromstring(data)

    def events(self, part: str) -> Iterator[tuple[str, ET.Element]]:
        """The start and end of each element of a part, without its whole tree in memory."""
        try:
            info = self.archive.getinfo(part)
        except KeyError:
            return
        if info.file_size > MAX_STREAM_BYTES:
            raise Unreadable(f"its part {part} is larger than {MAX_STREAM_BYTES // 1024 // 1024} MiB", "too_large")
        with self.archive.open(info) as stream:
            yield from ET.iterparse(stream, events=("start", "end"))

    def member(self, part: str) -> bytes:
        """The bytes of a picture. A part may say it is smaller than it is."""
        with self.archive.open(part) as stream:
            data = stream.read(MAX_PART_BYTES + 1)
        if len(data) > MAX_PART_BYTES:
            raise ValueError(f"{part} is larger than {MAX_PART_BYTES // 1024 // 1024} MiB")
        return data

    def relations(self, part: str) -> dict[str, tuple[str, str]]:
        """``{id: (kind, target)}``; a target is a part's name, or the address of a link."""
        if part not in self._relations:
            folder, name = posixpath.split(part)
            found: dict[str, tuple[str, str]] = {}
            for link in _children(self.tree(f"{folder}/_rels/{name}.rels".lstrip("/"))):
                target = _attr(link, "Target")
                if _attr(link, "TargetMode") != "External":
                    target = posixpath.normpath(posixpath.join("/", folder, target)).lstrip("/")
                found[_attr(link, "Id")] = (_attr(link, "Type").rpartition("/")[2], target)
            self._relations[part] = found
        return self._relations[part]

    def target(self, part: str, relation: str) -> str:
        return self.relations(part).get(relation, ("", ""))[1]

    def of_kind(self, part: str, kind: str) -> list[str]:
        return [target for found, target in self.relations(part).values() if found == kind]

    def has_pictures(self, part: str) -> bool:
        if part not in self._with_pictures:
            self._with_pictures[part] = bool(self.of_kind(part, "image"))
        return self._with_pictures[part]

    def main(self, default: str) -> str:
        """The document, workbook or presentation part."""
        return next(iter(self.of_kind("", "officeDocument")), default)


# ---- shared content: tables, charts, diagrams -----------------------------


def _table_lines(rows: list[list[str]]) -> list[str]:
    width = max((len(row) for row in rows), default=0)
    lines = []
    for index, row in enumerate(rows):
        texts = [text.replace("|", "\\|") for text in row] + [""] * (width - len(row))
        lines.append("| " + " | ".join(texts) + " |")
        if index == 0:
            lines.append("|" + " --- |" * width)
    return lines


def _chart(package: _Package, part: str, cells: Callable[[str], dict[str, str]] | None = None) -> str:
    """A chart's title and the values it was saved with. ``cells`` looks up a range for a chart that was saved without them."""
    chart = _child(package.tree(part), "chart")
    title = "".join(node.text or "" for node in _all(_child(chart, "title"), "t")).strip()
    named: list[tuple[str, dict[str, str], dict[str, str]]] = []

    def points(element: ET.Element | None) -> dict[str, str]:
        level = next(_all(element, "lvl"), element)  # of labels in several levels, the one next to the axis
        found = {_attr(point, "idx"): (value.text or "" if (value := _child(point, "v")) is not None else "")
                 for point in _all(level, "pt")}
        ref = next(_all(element, "f"), None)
        return cells(ref.text or "") if cells and ref is not None and not any(found.values()) else found

    for series in _all(chart, "ser"):
        name = "".join(points(_child(series, "tx")).values())
        labels = points(_child(series, "cat")) or points(_child(series, "xVal"))
        named.append((name, labels, points(_child(series, "val")) or points(_child(series, "yVal"))))
    return chart_text(title, named)


class Chart(str):
    """A chart in one line, with the title and the series the file viewer makes a table of."""

    title: str
    series: list[tuple[str, dict[str, str], dict[str, str]]]


def chart_text(title: str, series: list[tuple[str, dict[str, str], dict[str, str]]]) -> Chart:
    """``[chart: title; name: label=value, …]``. A series is its name, its labels and its values, by point."""
    found = [f"chart: {title}" if title else "chart"]
    for name, labels, values in series:
        shown = [f"{labels.get(index, index)}={value}" for index, value in list(values.items())[:CHART_POINTS]]
        found.append(f"{name or 'series'}: {', '.join(shown)}{', …' if len(values) > CHART_POINTS else ''}")
    chart = Chart("[" + "; ".join(found) + "]")
    chart.title, chart.series = title, series
    return chart


def _graphic(package: _Package, part: str, element: ET.Element, cells: Callable[[str], dict[str, str]] | None = None) -> list[str]:
    """What a drawing holds besides pictures and text: charts and SmartArt diagrams."""
    found = []
    for data in _all(element, "graphicData"):
        for node in data:
            if _name(node) == "chart" and (target := package.target(part, _attr(node, "id"))):
                found.append(_chart(package, target, cells))
            elif _name(node) == "relIds" and (target := package.target(part, _attr(node, "dm"))):
                texts = ["".join(t.text or "" for t in _all(point, "t")) for point in _all(package.tree(target), "pt")]
                found.append("[diagram: " + "; ".join(text for text in texts if text.strip()) + "]")
    return found


def _pictures(package: _Package, part: str, element: ET.Element | None) -> tuple[Picture, ...]:
    """The pictures the file holds itself in ``element``, in their order, each once. Deleted ones are left out."""
    found: dict[Picture, None] = {}

    def add(relation: str, fill: ET.Element | None, turns: int) -> None:
        target = package.target(part, relation) if relation else ""
        if target in package.archive.NameToInfo:
            cut = _child(fill, "srcRect")
            crop = tuple(max(0, _number(_attr(cut, side))) / 100_000 for side in ("l", "t", "r", "b"))
            found[Picture(target, crop, turns)] = None      # type: ignore[arg-type]

    def look(node: ET.Element, turns: int) -> None:
        name = _name(node)
        if name in ("del", "moveFrom"):
            return
        if name == "AlternateContent":      # the same content twice, for newer and for older versions
            chosen = _child(node, "Choice")
            node = _child(node, "Fallback") if chosen is None else chosen
            if node is None:
                return
        elif name in ("pic", "sp", "wsp"):
            turns = round(_number(_attr(_child(node, "spPr", "xfrm"), "rot")) / 5_400_000) % 4
        elif name == "blipFill":
            add(_attr(_child(node, "blip"), "embed"), node, turns)
        elif name == "imagedata":
            add(_attr(node, "id"), None, 0)
        for child in node:
            look(child, turns)
    if element is not None and package.has_pictures(part):
        look(element, 0)
    return tuple(found)


# ---- Word -----------------------------------------------------------------


def _roman(number: int) -> str:
    out = ""
    for value, digits in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
                          (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while number >= value:
            out, number = out + digits, number - value
    return out


def _counted(number: int, form: str) -> str:
    """A list number in its format; one without a rule here is written in digits."""
    if form in ("lowerLetter", "upperLetter") and 0 < number < 4000:  # Each 26 add a letter.
        text = chr(97 + (number - 1) % 26) * ((number - 1) // 26 + 1)
    elif form in ("lowerRoman", "upperRoman") and 0 < number < 4000:
        text = _roman(number)
    else:
        return f"{number:02d}" if form == "decimalZero" else str(number)
    return text.upper() if form.startswith("upper") else text


#: A table of Word has at most this many columns. The file may name any number.
_WORD_COLUMNS = 63


class _Word:
    """A document's lines. Changes that are tracked read as if accepted."""

    _SKIPPED = frozenset({"pPr", "rPr", "sdtPr", "sdtEndPr", "delText", "instrText", "delInstrText", "rt",
                          "fldData", "tblPr", "tblGrid", "trPr", "tcPr", "sectPr"})

    def __init__(self, package: _Package):
        self.package = package
        self.part = package.main("word/document.xml")
        self.tracked = False
        self.styles: dict[str, ET.Element] = {}
        for part in package.of_kind(self.part, "styles"):
            self.styles = {_attr(style, "styleId"): style for style in _all(package.tree(part), "style")}
        self.levels: dict[str, tuple[str, dict[int, ET.Element]]] = {}
        self.counts: dict[str, dict[int, int]] = {}
        #: Per ``numId``, the levels it starts anew at its first paragraph there, with the number.
        self.restarts: dict[str, dict[int, int]] = {}
        for part in package.of_kind(self.part, "numbering"):
            self._read_numbering(package.tree(part))
        #: The numbers of the paragraphs of the part that is read, and what stands before them in a place.
        self.numbers: dict[int, int] = {}
        self.prefix = ""

    def _tree(self, part: str) -> ET.Element | None:
        """A part whose paragraphs are read next."""
        root = self.package.tree(part)
        self.numbers = _numbered(root)
        self.prefix = "" if part == self.part else posixpath.basename(part).removesuffix(".xml") + ":"
        return root

    def _place(self, node: ET.Element) -> str:
        """The place of a paragraph, with those of the text boxes in it, or of a table's cell."""
        return _place(self.prefix, [self.numbers[id(held)] for held in _all(node, "p") if id(held) in self.numbers])

    def _read_numbering(self, root: ET.Element | None) -> None:
        lists = {_attr(item, "abstractNumId"): {_number(_attr(level, "ilvl")): level for level in _all(item, "lvl")}
                 for item in _all(root, "abstractNum")}
        for number in _all(root, "num"):
            abstract = _attr(_child(number, "abstractNumId"), "val")
            self.levels[_attr(number, "numId")] = (abstract, lists.get(abstract, {}))
            self.restarts[_attr(number, "numId")] = {
                _number(_attr(item, "ilvl")): _number(_attr(anew, "val", "1"), 1)
                for item in _all(number, "lvlOverride") if (anew := _child(item, "startOverride")) is not None}

    def _properties(self, paragraph: ET.Element) -> list[ET.Element]:
        """The paragraph's properties, then those of its style and the styles that one is based on."""
        own = _child(paragraph, "pPr")
        found = [own] if own is not None else []
        style = self.styles.get(_attr(_child(own, "pStyle"), "val"))
        for _ in range(12):
            if style is None:
                break
            if (properties := _child(style, "pPr")) is not None:
                found.append(properties)
            style = self.styles.get(_attr(_child(style, "basedOn"), "val"))
        return found

    def _heading(self, paragraph: ET.Element, properties: list[ET.Element]) -> int:
        """The heading level, or 0. A style's id is translated in some languages; its name is not."""
        identifier = _attr(_child(paragraph, "pPr", "pStyle"), "val")
        for _ in range(12):
            style = self.styles.get(identifier)
            name = (_attr(_child(style, "name"), "val") or identifier).lower()
            if name == "title":
                return 1
            if match := re.fullmatch(r"heading ?([1-9])", name):
                return int(match[1])
            identifier = _attr(_child(style, "basedOn"), "val")
            if not identifier:
                break
        for item in properties:
            if (level := _child(item, "outlineLvl")) is not None:
                return (_number(_attr(level, "val"), 9) + 1) % 10
        return 0

    def _label(self, properties: list[ET.Element]) -> tuple[int, str]:
        """The list level and what stands before the paragraph ("-", "2.", "(a)"), or ``(0, "")``."""
        found = [item for item in (_child(p, "numPr") for p in properties) if item is not None]
        number = next((_attr(n, "val") for item in found if (n := _child(item, "numId")) is not None), "")
        level = next((_number(_attr(n, "val")) for item in found if (n := _child(item, "ilvl")) is not None), 0)
        abstract, levels = self.levels.get(number, ("", {}))
        if level not in levels:
            return 0, ""
        form = _attr(_child(levels[level], "numFmt"), "val", "decimal")
        if form == "none":
            return level, ""
        if form == "bullet":
            return level, "-"
        counts = self.counts.setdefault(abstract, {})

        def start(of: int) -> int:
            return _number(_attr(_child(levels.get(of), "start"), "val", "1"), 1)

        anew = self.restarts.get(number, {}).pop(level, None)
        counts[level] = anew if anew is not None else counts[level] + 1 if level in counts else start(level)
        for deeper in [key for key in counts if key > level]:
            del counts[deeper]

        def value(match: re.Match[str]) -> str:
            of = int(match[1]) - 1
            kind = _attr(_child(levels.get(of), "numFmt"), "val", "decimal")
            return _counted(counts.get(of, start(of)), kind)

        text = _attr(_child(levels[level], "lvlText"), "val")
        return level, re.sub(r"%([1-9])", value, text).strip() or f"{counts[level]}."

    def text(self, element: ET.Element, part: str) -> str:
        """The text inside ``element``; a line break in it is a newline."""
        out = []
        for node in element:
            name = _name(node)
            if name in self._SKIPPED:
                continue
            if name == "t":
                out.append(node.text or "")
            elif name in ("tab", "ptab"):
                out.append("\t")
            elif name in ("br", "cr"):
                out.append("\n" if _attr(node, "type") != "page" else "")
            elif name == "noBreakHyphen":
                out.append("-")
            elif name in ("del", "moveFrom"):
                self.tracked = True
            elif name == "footnoteReference":
                out.append(f"[^{_attr(node, 'id')}]")
            elif name == "endnoteReference":
                out.append(f"[^e{_attr(node, 'id')}]")
            elif name == "commentReference":
                out.append(f"[comment {_attr(node, 'id')}]")
            elif name == "hyperlink":
                text = self.text(node, part)
                link = self.package.target(part, _attr(node, "id")) if _attr(node, "id") else ""
                out.append(f"[{text}]({link})" if link and link != text else text)
            elif name == "AlternateContent":
                # The same content twice, for newer and for older versions of Word.
                chosen = _child(node, "Choice")
                chosen = _child(node, "Fallback") if chosen is None else chosen
                out.append(self.text(chosen, part) if chosen is not None else "")
            elif name in ("drawing", "pict", "object"):
                out.append(self._drawing(node, part))
            else:
                if name in ("ins", "moveTo"):
                    self.tracked = True
                out.append(self.text(node, part))
                if name == "p":
                    out.append("\n")
        return "".join(out)

    def _drawing(self, element: ET.Element, part: str) -> str:
        boxes = [flat(self.blocks(box, part)) for box in _all(element, "txbxContent")]
        found = [f"[text box: {text}]" for text in boxes if text.strip()] + _graphic(self.package, part, element)
        if not found and (_has(element, "pic") or _has(element, "imagedata")):
            label = next(_all(element, "docPr"), None)
            text = _attr(label, "descr") or _attr(label, "title") or _attr(label, "name")
            found.append(f"[image: {text}]" if text else "[image]")
        return " ".join(found)

    def blocks(self, element: ET.Element, part: str) -> list[Block]:
        """The paragraphs and tables in ``element``."""
        out: list[Block] = []
        for node in element:
            name = _name(node)
            if name == "p":
                out += self._paragraph(node, part)
            elif name == "tbl":
                rows, places = self._rows(node, part)
                out.append(Block(rows=rows, places=places, pictures=_pictures(self.package, part, node)))
            elif name not in self._SKIPPED and name not in ("del", "moveFrom"):
                out += self.blocks(node, part)
        return out

    def _paragraph(self, node: ET.Element, part: str) -> list[Block]:
        properties = self._properties(node)
        heading = self._heading(node, properties)
        level, label = self._label(properties)
        text = "\n".join(line.rstrip() for line in self.text(node, part).split("\n")).rstrip("\n")
        return [Block(text, heading, level if label else 0, label, place=self._place(node),
                      pictures=_pictures(self.package, part, node))] if text else []

    def _rows(self, table: ET.Element, part: str) -> tuple[list[list[str]], list[list[str]]]:
        rows, places = [], []
        for row in self._inside(table, "tr"):
            cells: list[str] = []
            named: list[str] = []
            for cell in self._inside(row, "tc"):
                merged = _child(cell, "tcPr", "vMerge")
                below = merged is not None and _attr(merged, "val", "continue") != "restart"
                cells.append("" if below else flat(self.blocks(cell, part)))
                wide = min(_number(_attr(_child(cell, "tcPr", "gridSpan"), "val"), 1), _WORD_COLUMNS)
                cells += [""] * (wide - 1)
                named += [self._place(cell)] + [""] * (wide - 1)
            rows.append(cells)
            places.append(named)
        return rows, places

    def _inside(self, element: ET.Element, name: str) -> Iterator[ET.Element]:
        """The rows of a table or the cells of a row, those in a content control too."""
        for node in element:
            if _name(node) == name:
                yield node
            elif _name(node) in ("sdt", "sdtContent", "customXml", "ins"):
                yield from self._inside(node, name)

    def _notes(self, kind: str, item: str) -> Iterator[tuple[ET.Element, str]]:
        for part in self.package.of_kind(self.part, kind):
            for node in _all(self._tree(part), item):
                if _attr(node, "type") in ("", "normal"):
                    yield node, flat(self.blocks(node, part))

    def document(self) -> Document:
        root = self._tree(self.part)
        body = _child(root, "body")
        if body is None:
            raise Unreadable("it has no document part")
        blocks = self.blocks(body, self.part)
        notes = [(f"[^{_attr(node, 'id')}]: {text}", self._place(node)) for node, text in self._notes("footnotes", "footnote")]
        notes += [(f"[^e{_attr(node, 'id')}]: {text}", self._place(node)) for node, text in self._notes("endnotes", "endnote")]
        notes += [(f"[comment {_attr(node, 'id')}] {_attr(node, 'author')}: {text}", self._place(node))
                  for node, text in self._notes("comments", "comment")]
        for kind in ("header", "footer"):
            texts: dict[str, str] = {}
            for part in self.package.of_kind(self.part, kind):
                tree = self._tree(part)
                if tree is not None and (text := flat(self.blocks(tree, part))):
                    texts.setdefault(text, self._place(tree))
            notes += [(f"[page {kind}] {text}", place) for text, place in texts.items()]
        if self.tracked:
            notes.append(("[the document has tracked changes; the text above reads as if all are accepted]", ""))
        return Document("Word document", blocks, [text for text, _place in notes], [place for _text, place in notes],
                        self.package.member)


def _wrapped(line: str) -> list[str]:
    out = []
    while len(line) > LINE_CHARS:
        cut = line.rfind(" ", LINE_CHARS // 2, LINE_CHARS) + 1 or LINE_CHARS
        out.append(line[:cut])
        line = line[cut:]
    return [*out, line]


def document_lines(document: Document) -> list[str]:
    """The document as Markdown lines, numbered from 1 as ``read`` shows them."""
    return [line for line, _pictures_there in lines_and_pictures(document)]


def lines_and_pictures(document: Document) -> Iterator[tuple[str, tuple[Picture, ...]]]:
    """:func:`document_lines`, each with the pictures of the paragraph or the table that ends with it."""
    before = ""
    notes = ["", *document.notes] if document.notes else []
    for lines, pictures in itertools.chain(((block_lines([block]), block.pictures) for block in document.blocks), [(notes, ())]):
        # The empty line behind a table may be left out, so its pictures are given with the last line that has text.
        last = max((at for at, line in enumerate(lines) if line), default=-1)
        for at, line in enumerate(lines):
            if not line and not before:  # one empty line at most between two blocks
                continue
            before = line
            *parts, end = _wrapped(line)
            yield from ((part, ()) for part in parts)
            yield end, pictures if at == last else ()


def _document_page(document: Document, offset: int, limit: int, shown: str, path: str, warning: str | None) -> str:
    from .read import numbered_page

    return numbered_page(document_lines(document), offset, limit, shown=f"{shown} ({document.form} as Markdown)", path=path,
                         warning=warning)


# ---- PowerPoint -----------------------------------------------------------


def _shape_blocks(shape: ET.Element, numbers: dict[int, int] | None = None, prefix: str = "") -> list[Block]:
    out = []
    for paragraph in _all(_child(shape, "txBody"), "p"):
        text = "".join(" " if _name(node) == "br" else node.text or "" for node in paragraph.iter()
                       if _name(node) in ("t", "br")).strip()
        if text:
            place = _place(prefix, [numbers[id(paragraph)]]) if numbers and id(paragraph) in numbers else ""
            out.append(Block(text, indent=_number(_attr(_child(paragraph, "pPr"), "lvl")), place=place))
    return out


def joined_place(blocks: list[Block]) -> str:
    """One place for paragraphs that follow each other."""
    held = [block.place for block in blocks if block.place]
    if not held:
        return ""
    prefix = held[0].rpartition("p")[0]
    return _place(prefix, [int(number) for place in held for number in re.findall(r"p(\d+)", place.removeprefix(prefix))])


class _Slides:
    """A presentation's slides, in their order."""

    form = "PowerPoint"

    def __init__(self, package: _Package):
        self.package = package
        main = package.main("ppt/presentation.xml")
        root = package.tree(main)
        if root is None:
            raise Unreadable("it has no presentation part")
        self.parts = [package.target(main, _relation(item)) for item in _all(_child(root, "sldIdLst"), "sldId")]
        self.count = len(self.parts)
        #: The numbers of the paragraphs of the slide that is read, and what stands before them in a place.
        self.numbers: dict[int, int] = {}
        self.prefix = ""

    def slide(self, number: int) -> Slide:
        part = self.parts[number - 1]
        root = self.package.tree(part)
        tree = _child(root, "cSld", "spTree")
        notes = []
        for sheet in self.package.of_kind(part, "notesSlide"):
            held = self.package.tree(sheet)
            numbers = _numbered(held)
            notes += [block for shape in _all(held, "sp") if _attr(_child(shape, "nvSpPr", "nvPr", "ph"), "type") == "body"
                      for block in _shape_blocks(shape, numbers, f"notes{number}:")]
        self.numbers, self.prefix = _numbered(root), f"slide{number}:"
        blocks = self._blocks(part, tree) if tree is not None else []
        for sheet in self.package.of_kind(part, "comments"):
            blocks += [Block(f"[comment] {one_line(text)}") for comment in _all(self.package.tree(sheet), "cm")
                       if (text := "".join(node.text or "" for node in comment.iter() if _name(node) in ("text", "t")))]
        return Slide(blocks, "\n".join(block_lines(notes)), _attr(root, "show") in ("0", "false"), joined_place(notes),
                     _pictures(self.package, part, tree))

    def member(self, part: str) -> bytes:
        return self.package.member(part)

    def _blocks(self, part: str, tree: ET.Element) -> list[Block]:
        out: list[Block] = []
        for node in tree:
            name = _name(node)
            if name == "sp":
                kind = _attr(_child(node, "nvSpPr", "nvPr", "ph"), "type")
                if kind in ("sldNum", "dt", "ftr"):
                    continue
                texts = _shape_blocks(node, self.numbers, self.prefix)
                if kind in ("title", "ctrTitle") and texts:
                    out.append(Block(" ".join(block.text for block in texts), heading=1, place=joined_place(texts)))
                else:
                    out += texts
            elif name == "pic":
                label = _child(node, "nvPicPr", "cNvPr")
                out.append(Block(f"[image: {_attr(label, 'descr') or _attr(label, 'name')}]"))
            elif name == "graphicFrame":
                for table in _all(node, "tbl"):
                    rows = [[_shape_blocks(cell, self.numbers, self.prefix) for cell in row if _name(cell) == "tc"]
                            for row in table if _name(row) == "tr"]
                    out.append(Block(rows=[[" / ".join(block.text for block in cell) for cell in row] for row in rows],
                                     places=[[joined_place(cell) for cell in row] for row in rows]))
                out += [Block(text) for text in _graphic(self.package, part, node)]
            elif name in ("grpSp", "AlternateContent", "Choice"):
                out += self._blocks(part, node)
        return out


def _slides_page(deck: Deck, offset: int, limit: int, shown: str) -> str:
    from .read import _page_quarters
    from openprogram.state.store.session.weight import quarters

    total, first = deck.count, max(1, offset)
    if first > total:
        return f"# {shown} ({deck.form}, {total} slides)\n(empty range: offset {offset} is past the last slide)"
    last = min(total, first - 1 + max(1, limit))

    def header(end: int) -> str:
        return f"# {shown} ({deck.form}, slides {first}-{end} of {total}; offset/limit are slides)"

    def note(end: int) -> str:
        return (f"\n\n…[stops after slide {end}: the rest does not fit one read's length — "
                f"use offset={end + 1} to continue]")

    budget = _page_quarters() - quarters(header(total) + "\n" + note(total))
    chunks: list[str] = []
    for index in range(first, last + 1):
        slide = deck.slide(index)
        lines = [line for line in block_lines(slide.blocks) if line]
        if slide.notes:
            lines.append(f"Speaker notes: {slide.notes}")
        chunk = "\n".join([f"[slide {index}{', hidden' if slide.hidden else ''}]", *(lines or ["(no text on this slide)"])])
        budget -= quarters(chunk) + 8
        if chunks and budget < 0:
            return header(index - 1) + "\n" + "\n\n".join(chunks) + note(index - 1)
        chunks.append(chunk)
    return header(last) + "\n" + "\n\n".join(chunks)


def _relation(element: ET.Element) -> str:
    """The relationship an element names. ``p:sldId`` and ``x:sheet`` have an ``id`` of their own beside it."""
    return next((value for key, value in element.attrib.items() if key.endswith("}id")), "")


# ---- Excel ----------------------------------------------------------------

_LAST_ROW, _LAST_COLUMN = 1_048_576, 16_384
#: Built-in number formats that show a date or a time, and those that show an elapsed time.
_DATE_FORMATS = frozenset({*range(14, 23), *range(27, 37), 45, 47, *range(50, 59)})
_ELAPSED_FORMATS = frozenset({46})
_RANGE = re.compile(r"\$?([A-Z]{1,3})?\$?([0-9]{1,7})?(?::\$?([A-Z]{1,3})?\$?([0-9]{1,7})?)?", re.IGNORECASE)


def _column(letters: str) -> int:
    number = 0
    for letter in letters.upper():
        number = number * 26 + ord(letter) - 64
    return number


def _letters(number: int) -> str:
    out = ""
    while number:
        number, rest = divmod(number - 1, 26)
        out = chr(65 + rest) + out
    return out


def _box(text: str) -> tuple[int, int, int, int] | None:
    """``(first row, first column, last row, last column)`` of ``B2:D9``, ``B:D``, ``2:9`` or ``B2``."""
    match = _RANGE.fullmatch(text.strip())
    if not match or not any(match.groups()):
        return None
    left, top, right, bottom = match.groups()
    if ":" not in text:
        right, bottom = left, top
    return (int(top or 1), _column(left) if left else 1,
            int(bottom or _LAST_ROW), _column(right) if right else _LAST_COLUMN)


class NumberFormats:
    """Which cell styles show a date or an elapsed time, and the text of such a number."""

    def __init__(self, base1904: bool = False):
        self.epoch = datetime.datetime(1904, 1, 1) if base1904 else datetime.datetime(1899, 12, 30)
        self._dated, self._elapsed = set(_DATE_FORMATS), set(_ELAPSED_FORMATS)
        #: The number format of each cell style.
        self.styles: list[int] = []

    def define(self, number: int, code: str) -> None:
        # Quoted text, escaped characters and [colours] are not part of the pattern.
        pattern = re.sub(r'"[^"]*"|\\.|_.|\*.', "", code)
        elapsed = re.search(r"\[(h+|m+|s+)\]", pattern, re.IGNORECASE)
        pattern = re.sub(r"\[[^\]]*\]", "", pattern)
        dated = re.search(r"[dmyhs]", pattern.replace("General", ""), re.IGNORECASE)
        for held, is_in in ((self._elapsed, elapsed), (self._dated, dated and not elapsed)):
            (held.add if is_in else held.discard)(number)

    def text(self, text: str, style: int) -> str:
        try:
            number = float(text)
        except ValueError:
            return text
        form = self.styles[style] if 0 <= style < len(self.styles) else 0
        if form in self._elapsed:
            return elapsed_text(number * 86400)
        if form in self._dated and 0 <= number < 2_958_466:
            if number < 1:
                moment = datetime.datetime(1900, 1, 1) + datetime.timedelta(seconds=round(number * 86400))
                return moment.time().isoformat()
            # Excel counts a 29 February 1900 that did not exist.
            early = 1 if number < 60 and self.epoch.year == 1899 else 0
            moment = self.epoch + datetime.timedelta(days=int(number) + early, seconds=round(number % 1 * 86400))
            return moment.date().isoformat() if moment.time() == datetime.time() else moment.isoformat(" ")
        return format(number, ".15g") if "." in text or "e" in text.lower() else text


def elapsed_text(seconds: float) -> str:
    """``36:15:00``: hours may pass 24."""
    whole = round(abs(seconds))
    return f"{'-' if seconds < 0 and whole else ''}{whole // 3600}:{whole // 60 % 60:02d}:{whole % 60:02d}"


def shifted(formula: str, rows: int, columns: int) -> str:
    """A formula as it reads that many rows further down and columns further right."""

    def moved(match: re.Match[str]) -> str:
        if match["text"]:
            return match[0]
        column = match["column"] if match["fixed"] else _letters(_column(match["column"]) + columns)
        row = match["row"] if match["held"] else str(int(match["row"]) + rows)
        return f"{match['fixed']}{column}{match['held']}{row}"

    return re.sub(r"""(?P<text>"(?:[^"]|"")*"|'(?:[^']|'')*'!?)"""
                  r"""|(?<![\w.$])(?P<fixed>\$?)(?P<column>[A-Za-z]{1,3})(?P<held>\$?)(?P<row>\d{1,7})(?![\w(!.])""", moved, formula)


class _Workbook:
    form = "Excel"
    remark = ""

    def __init__(self, package: _Package):
        self.package = package
        main = package.main("xl/workbook.xml")
        root = package.tree(main)
        if root is None:
            raise Unreadable("it has no workbook part")
        self.formats = NumberFormats(_attr(_child(root, "workbookPr"), "date1904") in ("1", "true"))
        #: Every sheet with cells and every sheet that is a chart; its key is its part.
        self.sheets: list[Sheet] = []
        for sheet in _all(_child(root, "sheets"), "sheet"):
            kind, part = package.relations(main).get(_relation(sheet), ("", ""))
            if kind in ("worksheet", "chartsheet"):
                self.sheets.append(Sheet(_attr(sheet, "name"), part, _attr(sheet, "state") in ("hidden", "veryHidden"),
                                         kind == "chartsheet"))
        self._strings: list[str] | None = None
        #: The first rows of the sheets whose values a chart shows.
        self._chart_rows: dict[str, dict[int, dict[int, Cell]]] = {}
        self._string_parts = package.of_kind(main, "sharedStrings")
        for part in package.of_kind(main, "styles"):
            styles = package.tree(part)
            for item in _all(_child(styles, "numFmts"), "numFmt"):
                self.formats.define(_number(_attr(item, "numFmtId"), -1), _attr(item, "formatCode"))
            self.formats.styles = [_number(_attr(item, "numFmtId")) for item in _children(_child(styles, "cellXfs"))]

    @staticmethod
    def _rich(element: ET.Element) -> str:
        """The text of a string item; its phonetic guides are left out."""
        texts = [node for node in element if _name(node) == "t"]
        texts += [t for run in element if _name(run) == "r" for t in run if _name(t) == "t"]
        return "".join(node.text or "" for node in texts)

    def string(self, index: int) -> str:
        if self._strings is None:
            self._strings = []
            for part in self._string_parts:
                for event, node in self.package.events(part):
                    if event == "end" and _name(node) == "si":
                        self._strings.append(self._rich(node))
                        node.clear()
        return self._strings[index] if 0 <= index < len(self._strings) else ""

    def cell(self, element: ET.Element, row: int, column: int, shared: dict[str, tuple[str, int, int]]) -> Cell:
        """``shared`` holds the sheet's formulas that several cells use, with the cell each was written for."""
        kind = _attr(element, "t", "n")
        held = _child(element, "is" if kind == "inlineStr" else "v")
        if kind == "inlineStr":
            text = self._rich(held) if held is not None else ""
        else:
            text = (held.text or "") if held is not None else ""
            if kind == "s" and text:
                text = self.string(_number(text, -1))
            elif kind == "b":
                text = {"1": "TRUE", "0": "FALSE"}.get(text, text)
            elif kind == "n" and text:
                text = self.formats.text(text, _number(_attr(element, "s")))
        node = _child(element, "f")
        formula = (node.text or "") if node is not None else ""
        if node is not None and _attr(node, "t") == "shared":
            if formula:
                shared[_attr(node, "si")] = (formula, row, column)
            elif _attr(node, "si") in shared:
                formula, first_row, first_column = shared[_attr(node, "si")]
                formula = shifted(formula, row - first_row, column - first_column)
        formula = re.sub(r"_xl(fn|ws|udf)\.", "", formula)  # marks of newer functions, which a program does not show
        return Cell(text, formula, not formula or held is not None and (bool(held.text) or kind == "str"))

    def dimension(self, part: str) -> str:
        """The range the sheet says it uses, or ""."""
        for event, node in self.package.events(part):
            if event == "start" and _name(node) == "dimension":
                return _attr(node, "ref")
            if event == "start" and _name(node) == "sheetData":
                break
        return ""

    def rows(self, part: str) -> Iterator[tuple[int, dict[int, Cell]]]:
        """``(row number, {column number: cell})`` for each row that has a value."""
        data = None
        row_number = 0
        shared: dict[str, tuple[str, int, int]] = {}
        for event, node in self.package.events(part):
            name = _name(node)
            if event == "start":
                data = node if name == "sheetData" else data
                continue
            if name == "sheetData":
                return
            if name != "row":
                continue
            row_number = _number(_attr(node, "r"), row_number + 1)
            cells: dict[int, Cell] = {}
            column = 0
            for element in node:
                if _name(element) != "c":
                    continue
                letters = re.match(r"[A-Za-z]+", _attr(element, "r"))
                column = _column(letters[0]) if letters else column + 1
                cell = self.cell(element, row_number, column, shared)
                if cell.value or cell.formula:
                    cells[column] = cell
            if data is not None:
                data.clear()
            if cells:
                yield row_number, cells

    def _shown_in_chart(self, ref: str) -> dict[str, str]:
        """The values of a range such as ``'Sales 2026'!$B$2:$B$5``, by point; several columns make one label."""
        name, _, area = ref.rpartition("!")
        name = name[1:-1].replace("''", "'") if name.startswith("'") else name
        part = next((sheet.key for sheet in self.sheets if sheet.name.casefold() == name.casefold()), None)
        box = _box(area)
        if part is None or box is None or box[2] > MAX_CHART_ROWS:
            return {}
        if part not in self._chart_rows:
            self._chart_rows[part] = dict(itertools.takewhile(lambda row: row[0] <= MAX_CHART_ROWS, self.rows(part)))
        rows, (top, left, bottom, right) = self._chart_rows[part], box
        columns = range(left, min(right, left + 100) + 1)
        if top == bottom:
            found = [cell.value if (cell := rows.get(top, {}).get(column)) else "" for column in columns]
        else:
            found = [" ".join(cell.value for column in columns if (cell := rows.get(row, {}).get(column))) for row in range(top, bottom + 1)]
        return {str(number): one_line(value) for number, value in enumerate(found) if value}

    def extras(self, part: str) -> Extras:
        found = Extras()
        # The merged ranges stand behind the cells, which are not parsed again for them.
        rest = b""
        with contextlib.suppress(KeyError), self.package.archive.open(part) as stream:
            while chunk := stream.read(1 << 20):
                chunk = rest + chunk
                refs = re.findall(rb"<(?:\w+:)?mergeCell\s[^<>]*?\bref\s*=\s*[\"']([A-Za-z0-9:$]+)[\"'][^<>]*>", chunk)
                found.merged += [box for ref in refs if (box := _box(ref.decode("ascii"))) is not None]
                rest = chunk[at:] if (at := chunk.rfind(b"<")) >= 0 and b">" not in chunk[at:] else b""
        people = {_attr(person, "id"): _attr(person, "displayName")
                  for held in self.package.of_kind(self.package.main("xl/workbook.xml"), "person")
                  for person in _all(self.package.tree(held), "person")}
        threads: dict[str, list[str]] = {}
        for held in self.package.of_kind(part, "threadedComment"):
            for comment in _all(self.package.tree(held), "threadedComment"):
                text = _child(comment, "text")
                who = people.get(_attr(comment, "personId"), "")
                threads.setdefault(_attr(comment, "ref"), []).append(
                    f"{who}: {text.text or ''}" if who and text is not None else (text.text or "") if text is not None else "")
        for held in self.package.of_kind(part, "comments"):
            root = self.package.tree(held)
            authors = [author.text or "" for author in _all(_child(root, "authors"), "author")]
            for comment in _all(root, "comment"):
                ref, text = _attr(comment, "ref"), _child(comment, "text")
                if ref in threads or text is None:
                    continue
                who = authors[number] if 0 <= (number := _number(_attr(comment, "authorId"), -1)) < len(authors) else ""
                said = self._rich(text)
                threads[ref] = [f"{who}: {said}" if who and not said.startswith(who) else said]
        for ref, texts in threads.items():
            if box := _box(ref):
                found.comments.append((box[0], box[1], one_line(" — ".join(texts))))
        found.comments.sort()
        for held in self.package.of_kind(part, "drawing"):
            for anchor in _children(self.package.tree(held)):
                start = _child(anchor, "from")
                row, column = (_number(node.text or "") + 1 if (node := _child(start, name)) is not None else 1
                               for name in ("row", "col"))
                found.charts += [(row, column, text) for text in _graphic(self.package, held, anchor, self._shown_in_chart)]
                for shape in _all(anchor, "sp"):
                    if said := " / ".join(block.text for block in _shape_blocks(shape)):
                        found.charts.append((row, column, f"[text box: {said}]"))
                for picture in _all(anchor, "pic"):
                    label = _child(picture, "nvPicPr", "cNvPr")
                    found.charts.append((row, column, f"[image: {_attr(label, 'descr') or _attr(label, 'name')}]"))
                found.pictures += [(row, picture) for picture in _pictures(self.package, held, anchor)]
        return found

    def member(self, part: str) -> bytes:
        return self.package.member(part)


def _sheet_and_box(workbook: Book, cells: str) -> tuple[int | None, tuple[int, int, int, int] | None]:
    """The sheet's index and the range that ``cells`` names; None for a part it leaves out."""
    names = {sheet.name.casefold(): index for index, sheet in enumerate(workbook.sheets)}

    def known(text: str) -> int | None:
        text = text.strip()
        if len(text) > 1 and text[0] == text[-1] == "'":
            text = text[1:-1].replace("''", "'")
        return names.get(text.casefold())

    if (index := known(cells)) is not None:
        return index, None
    sheet, separator, box = cells.rpartition("!")
    index = known(sheet) if separator else None
    area = _box(box)
    if area is None or (separator and index is None):
        listed = ", ".join(f'"{sheet.name}"' for sheet in workbook.sheets)
        raise _BadCells(f"Error: cells={cells!r} names no sheet or range; write \"Sheet1\", \"A1:F40\" or "
                        f"\"Sheet1!A1:F40\". The sheets are {listed}.")
    return index, area


class _BadCells(Exception):
    pass


def _workbook_page(workbook: Book, offset: int, limit: int, cells: str | None, shown: str) -> str:
    from .read import _page_quarters
    from openprogram.state.store.session.weight import quarters

    if not workbook.sheets:
        raise Unreadable("it has no sheet with cells")
    index, box = None, None
    if cells and cells.strip():
        try:
            index, box = _sheet_and_box(workbook, cells)
        except _BadCells as exc:
            return str(exc)
        if index is None:
            index = next((i for i, sheet in enumerate(workbook.sheets) if not sheet.hidden and not sheet.chart), 0)
    listed = []
    for name, part, hidden, chart in workbook.sheets:
        listed.append(" ".join(filter(None, [f'"{name}"', "(a chart)" if chart else workbook.dimension(part), "(hidden)" if hidden else ""])))
    count = len(listed)
    head = f"# {shown} ({workbook.form}, {count} sheet{'s' if count != 1 else ''}: {', '.join(listed)})"
    if workbook.remark:
        head += f"\n[{workbook.remark}]"
    top, left, bottom, right = box or (1, 1, _LAST_ROW, _LAST_COLUMN)
    first = top + max(1, offset) - 1
    last = min(bottom, first + max(1, limit) - 1)

    def note(sheet: str, row: int, column: int) -> str:
        quoted = "'" + sheet.replace("'", "''") + "'"
        area = f"{_letters(left)}{row}:{_letters(right if box else column)}{bottom if box else row + max(1, limit) - 1}"
        return f'…[stops before row {row}; use cells="{quoted}!{area}" to continue]'

    out = [head]
    # The longest note, twice: one for the rows and one for the sheets that follow.
    budget = _page_quarters() - quarters(head) - 2 * quarters(note(workbook.sheets[-1][0], _LAST_ROW, _LAST_COLUMN)) - 400
    chosen = range(count) if index is None else [index]
    uncalculated = False
    for position, sheet in enumerate(chosen):
        name, part, _hidden, is_chart = workbook.sheets[sheet]
        rows: list[tuple[int, str]] = []
        widest, stopped = left, 0
        for number, values in workbook.rows(part):
            if number < first:
                continue
            values = {column: text for column, text in values.items() if left <= column <= right}
            if number > bottom or not values:
                if number > bottom:
                    break
                continue
            line = f"{number}\t" + "\t".join(str(values.get(column, "")) for column in range(left, max(values) + 1))
            weight = quarters(line) + 1
            if number > last or (weight > budget and (rows or position)):
                stopped = number
                break
            if weight > budget:  # one row alone is longer than a read
                line = line[:max(200, budget // 4)] + "…[truncated]"
            budget -= weight
            widest = max(widest, max(values))
            uncalculated = uncalculated or any(not cell.saved for cell in values.values())
            rows.append((number, line))
        out.append(f'\n[sheet "{name}"]')
        if rows:
            letters = "\t".join(_letters(column) for column in range(left, widest + 1))
            budget -= quarters(letters) + 20
            out += [f"\t{letters}", *(line for _row, line in rows)]
        elif not stopped and not is_chart:
            out.append("(no values in this range)")
        # A sheet that is a chart has it whatever range is asked for.
        area = (1, 1, _LAST_ROW, _LAST_COLUMN) if is_chart else (first, left, stopped - 1 if stopped else bottom, right)
        lines, budget = _extra_lines(workbook.extras(part), area, budget)
        out += lines
        if stopped:
            out.append(note(name, stopped, widest))
            rest = [f'"{workbook.sheets[other][0]}"' for other in list(chosen)[position + 1:]]
            if budget < 4000 and rest:
                out.append(f"…[not shown: {', '.join(rest)}; name one in cells]")
                break
    if uncalculated:
        out.append("\n" + _UNCALCULATED)
    return "\n".join(out)


_UNCALCULATED = ("[a formula without a value was not calculated yet: its value is in the file after a program "
                 "such as Excel or LibreOffice opened and saved it]")


def _range(box: tuple[int, int, int, int]) -> str:
    top, left, bottom, right = box
    return f"{_letters(left)}{top}" + (f":{_letters(right)}{bottom}" if (top, left) != (bottom, right) else "")


def _extra_lines(extras: Extras, shown: tuple[int, int, int, int], budget: int) -> tuple[list[str], int]:
    """The merged ranges, comments and charts that touch the cells shown, and the budget left."""
    from openprogram.state.store.session.weight import quarters

    top, left, bottom, right = shown
    merged = [_range(box) for box in extras.merged
              if box[0] <= bottom and box[2] >= top and box[1] <= right and box[3] >= left]
    found = [f"[merged cells: {', '.join(merged[start:start + 50])}]" for start in range(0, len(merged), 50)]
    for kind, items in (("comment ", extras.comments), ("", extras.charts)):
        for row, column, text in items:
            if top <= row <= bottom and left <= column <= right:
                at = _range((row, column, row, column))
                found.append(f"[{kind}{at}] {text}" if kind else f"{text} at {at}")
    out: list[str] = []
    for number, line in enumerate(found):
        line = line if len(line) <= 2 * CELL_CHARS else line[:2 * CELL_CHARS] + "…[truncated]"
        budget -= quarters(line) + 1
        if budget < 400:
            out.append(f"…[{len(found) - number} more merged ranges, comments, charts and pictures are not shown; name a smaller range in cells]")
            break
        out.append(line)
    return out, budget


__all__: list[Any] = ["Block", "Cell", "Document", "Extras", "NO_CELLS", "Slide", "Unreadable", "block_lines", "is_office",
                       "opened", "read_office"]
