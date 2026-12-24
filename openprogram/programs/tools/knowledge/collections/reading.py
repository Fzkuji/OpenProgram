"""A document as passages, each with the place it stands at.

The readers are those of the ``read`` tool (``programs/tools/files``) and of
``web_fetch``, so a passage's ``page``, ``slide``, ``sheet`` and ``line`` are
what ``read`` takes as ``offset`` and ``cells`` for the same file.

A passage ends at a heading, at an empty line once it is long enough, and at
the latest at :data:`_MOST`. The rows of a sheet are led by its header row.
"""
from __future__ import annotations

import json
import os
import re
import zipfile
from collections.abc import Callable, Iterable, Iterator
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from openprogram.host._platform.filesystem import filesystem_path
from openprogram.state.knowledge.index import EMPTY, PARTIAL, READY, Passage
from openprogram.state.store.catalog.words import CJK

#: A passage's length, where a Chinese, Japanese or Korean character counts twice: about 350 tokens.
_ENOUGH, _MOST = 900, 1400
MOST_PASSAGES = 5000
#: Larger files are not read. A text is held in memory whole; the others are read in parts.
MOST_TEXT, MOST_BYTES = 16 * 1024 * 1024, 200 * 1024 * 1024
_MOST_ROWS = 100_000
#: Pages or pictures of a document whose text is recognized, and the letters that make a page one with text of its own.
_MOST_SCANNED, _OWN_TEXT = 1000, 20
#: A picture with fewer letters says nothing: they were seen in a drawing or a photo.
_LEAST_LETTERS = 3

#: Pictures whose text is recognized when a person adds one by itself; a folder's are left out.
_PICTURES = frozenset((".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif"))

_MEDIA = frozenset("""
.png .jpg .jpeg .gif .webp .bmp .ico .tif .tiff .heic .avif .psd .ai .mp3 .wav .m4a .flac .ogg .opus .aac .mp4 .mov .mkv
.avi .webm .m4v .zip .gz .tgz .bz2 .xz .7z .rar .zst .tar .jar .whl .dmg .iso .exe .dll .so .dylib .msi .pyc .class .o .a
.lib .woff .woff2 .ttf .otf .eot .db .sqlite .sqlite3 .parquet .npy .npz .pt .onnx .safetensors .bin .dat .pkl .map .lock
.glb .stl .step .svgz
""".split())
#: Files that hold keys and passwords; a folder's search never brings them up.
_SECRET_NAME = re.compile(r"\.env(\.(?!example|sample|template).*)?|id_(rsa|dsa|ecdsa|ed25519)|.*\.(pem|key|p12|pfx|keystore|jks|kdbx)"
                          r"|\.netrc|_netrc|\.npmrc|\.pypirc|credentials", re.IGNORECASE)
_GENERATED = re.compile(r".*\.min\.(js|css)|package-lock\.json|pnpm-lock\.yaml|\.ds_store|thumbs\.db|desktop\.ini", re.IGNORECASE)
_CJK_CHARACTER = re.compile(f"[{CJK}]")
_WORD = re.compile(r"\w")
_HEADING = re.compile(r"(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"\s*(```|~~~)")
_MARKDOWN = frozenset({".md", ".markdown", ".mdx", ".qmd", ".rmd"})


class CannotRead(Exception):
    """Why a document gives no passages. ``code`` is one of ``state.knowledge.index.FAILED``."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code


class Reading(NamedTuple):
    title: str
    state: str
    reason: str
    passages: tuple[Passage, ...]


def is_left_out(name: str) -> bool:
    """Whether a folder's file is not read: a picture, an archive, a program, a generated file or one with keys."""
    return os.path.splitext(name)[1].lower() in _MEDIA or bool(_SECRET_NAME.fullmatch(name) or _GENERATED.fullmatch(name))


# -- dividing --------------------------------------------------------------


def _length(text: str) -> int:
    return len(text) + len(_CJK_CHARACTER.findall(text))


def _cut(text: str, most: int = _MOST) -> Iterator[str]:
    """``text`` in pieces of at most ``most``, cut behind a sentence or at a space where there is one."""
    at = 0
    # Only the next part is looked at: a file can be one line of many megabytes.
    while len(part := text[at:at + most + 1]) > most or _length(part) > most:
        part = part[:most]
        size = most if part.isascii() else max(1, most * len(part) // _length(part))
        end = max(part.rfind(mark, size // 2, size) + len(mark) if part.rfind(mark, size // 2, size) >= 0 else 0
                  for mark in ("。", "！", "？", "；", ". ", "! ", "? ", "; ")) or part.rfind(" ", size // 2, size) + 1 or size
        yield part[:end]
        at += end
    yield part


def divided(lines: Iterable[tuple[int, str]], *, markdown: bool = False, place: dict[str, Any] | None = None,
            heading: str = "") -> Iterator[Passage]:
    """Numbered lines as passages. With ``place`` it stands for all of them, instead of the numbers of the lines."""
    held: list[str] = []
    first = last = size = 0
    path: list[tuple[int, str]] = []
    fenced = False

    def ended() -> Iterator[Passage]:
        nonlocal held, size
        text = "\n".join(held).strip("\n").rstrip()
        held, size = [], 0
        if _WORD.search(text):
            yield Passage(text, dict(place) if place is not None else {"line": first, "end_line": last},
                          " › ".join(title for _level, title in path) or heading)

    for number, line in lines:
        line = line.rstrip()
        if markdown and _FENCE.match(line):
            fenced = not fenced
        title = _HEADING.match(line) if markdown and not fenced else None
        if title:
            yield from ended()
            level = len(title[1])
            path = [one for one in path if one[0] < level] + ([(level, title[2][:120])] if title[2] else [])
        elif not line:
            if size >= _ENOUGH:
                yield from ended()
            elif held:
                held.append("")
            continue
        for piece in _cut(line):
            length = _length(piece) + 1
            if held and size + length > _MOST:
                yield from ended()
            if not held:
                first = number
            held.append(piece)
            size, last = size + length, number
    yield from ended()


# -- files -----------------------------------------------------------------


def _quiet(**_facts: Any) -> None:
    pass


def read_file(path: str, size: int, alive: Callable[..., None] = _quiet) -> Reading:
    """The passages of the file at ``path``. Raises :class:`CannotRead`.

    ``alive`` is called after each part of a long document, so that whoever waits knows that it goes on; for a
    PDF it is given the ``page`` of ``pages``.
    """
    from openprogram.programs.tools.files import _office

    name = os.path.basename(path)
    suffix = os.path.splitext(name)[1].lower()
    if size > MOST_BYTES:
        raise CannotRead("too_large", f"it is larger than {MOST_BYTES // 1024 // 1024} MB")
    native = filesystem_path(path)
    lacking: list[str] = []
    try:
        with open(native, "rb") as stream:
            head = stream.read(8192)
        if suffix == ".pdf" or head.startswith(b"%PDF-"):
            title, passages = _pdf(native, alive, lacking)
        elif suffix in _PICTURES:
            title, passages = "", _picture(native, alive)
        elif suffix == ".epub":
            title, passages = _epub(native, alive)
        elif _office.is_office(path, native):
            title, passages = "", _office_passages(native, path, alive, lacking)
        else:
            title, passages = _text(native, suffix, size, head)
        kept, more = _first(passages, alive)
    except CannotRead:
        raise
    except _office.Unreadable as exc:
        raise CannotRead(exc.code if exc.code in ("password", "too_large", "needs_program") else "damaged", str(exc)) from exc
    except PermissionError as exc:
        raise CannotRead("denied", "the system refuses to open it") from exc
    except _office.DAMAGED as exc:
        raise CannotRead("damaged", str(exc)[:300] or type(exc).__name__) from exc
    return _reading(title or name, kept, more, "; ".join(lacking))


def _first(passages: Iterator[Passage], alive: Callable[..., None]) -> tuple[list[Passage], bool]:
    kept: list[Passage] = []
    for passage in passages:
        if len(kept) >= MOST_PASSAGES:
            return kept, True
        kept.append(passage)
        if not len(kept) % 200:
            alive()
    return kept, False


def _reading(title: str, kept: list[Passage], more: bool, lacking: str = "") -> Reading:
    if not kept and lacking:
        raise CannotRead("needs_program", lacking)
    if not kept:
        return Reading(title, EMPTY, "it holds no text", ())
    if more:
        return Reading(title, PARTIAL, f"only its first {MOST_PASSAGES} passages are searched", tuple(kept))
    if lacking:
        return Reading(title, PARTIAL, lacking, tuple(kept))
    return Reading(title, READY, "", tuple(kept))


def _text(native: str, suffix: str, size: int, head: bytes) -> tuple[str, Iterator[Passage]]:
    from openprogram.state.files.text_encoding import UndecodableText, decoded, file_text, wide_encoding

    if b"\0" in head and wide_encoding(head) is None:
        raise CannotRead("damaged", "it is not a kind of file whose text can be read")
    if size > MOST_TEXT:
        raise CannotRead("too_large", f"it is a text larger than {MOST_TEXT // 1024 // 1024} MB")
    with open(native, "rb") as stream:
        data = stream.read()
    try:
        text = file_text(data).text
    except UndecodableText:
        text = decoded(data)
    if suffix in (".html", ".htm", ".xhtml"):
        title, body = html_text(text)
        return title, divided(enumerate(body.split("\n"), 1), markdown=True, place={})
    if suffix == ".ipynb":
        try:
            return "", _notebook(json.loads(text))
        except (ValueError, TypeError, AttributeError):
            pass    # damaged: its text as it stands
    lines = text.splitlines()
    heading = lines[0][:200] if suffix in (".csv", ".tsv") and lines else ""
    return "", divided(enumerate(lines, 1), markdown=suffix in _MARKDOWN, heading=heading)


def _notebook(book: dict[str, Any]) -> Iterator[Passage]:
    for number, cell in enumerate(book.get("cells") or (), 1):
        source = cell.get("source") or ""
        text = source if isinstance(source, str) else "".join(source)
        yield from divided(enumerate(text.splitlines(), 1), markdown=cell.get("cell_type") == "markdown",
                           place={"cell": number})


#: Line ends between Chinese characters are the page's, not the text's, and so are single spaces between them.
_JOINED = re.compile(f"(?<=[{CJK}，。、；：])[ \\t]*\\n[ \\t]*(?=[{CJK}])|(?<=[{CJK}]) (?=[{CJK}])")
_HYPHEN = re.compile(r"(?<=[a-z])-\n(?=[a-z])")


def page_text(text: str) -> str:
    """The text of a PDF page with the words joined that its lines cut."""
    text = text.encode("utf-8", "replace").decode("utf-8")
    return _HYPHEN.sub("", _JOINED.sub("", text)).strip()


def _picture(native: str, alive: Callable[..., None]) -> Iterator[Passage]:
    """The text recognized in a picture file."""
    from PIL import UnidentifiedImageError

    from . import pictures

    try:
        read = pictures.of_file(native, alive)
    except pictures.NoRecognizer as exc:
        raise CannotRead("needs_program", f"it is a picture: {pictures.MISSING}") from exc
    except UnidentifiedImageError as exc:
        raise CannotRead("damaged", "it is no picture, or it is damaged") from exc
    for text in read:
        yield from divided(enumerate(page_text(text).splitlines(), 1), place={})


def _pdf(source: Any, alive: Callable[..., None], lacking: list[str] | None = None) -> tuple[str, Iterator[Passage]]:
    """The title of a PDF and its passages. The pages without text whose picture could not be read are said in
    ``lacking`` when the last passage was taken."""
    import logging

    from pypdf import PdfReader
    from pypdf.errors import FileNotDecryptedError, PyPdfError

    from openprogram.programs.tools.files._office import PASSWORD

    # What it repairs by itself is no news; what it cannot read raises.
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)
    try:
        reader = PdfReader(source)
        count = len(reader.pages)
        title = " ".join(str((reader.metadata or {}).get("/Title") or "").split())
    except FileNotDecryptedError as exc:
        raise CannotRead("password", PASSWORD) from exc
    except (PyPdfError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise CannotRead("damaged", f"it is not a PDF file, or it is damaged ({exc})"[:300]) from exc

    def pages() -> Iterator[Passage]:
        from . import pictures

        left = _MOST_SCANNED
        unread = 0
        missing = False
        for start in range(0, count, pictures.AT_ONCE):
            read: dict[int, str] = {}
            scanned: dict[int, Any] = {}
            for index in range(start, min(count, start + pictures.AT_ONCE)):
                alive(page=index + 1, pages=count)
                try:
                    page = reader.pages[index]
                    read[index] = page_text(page.extract_text() or "")
                except Exception:  # noqa: BLE001 - one damaged page; the others are read
                    continue
                if len(_WORD.findall(read[index])) >= _OWN_TEXT:
                    continue
                try:
                    picture = pictures.of_page(page)
                except Exception:  # noqa: BLE001 - a picture in a form that cannot be decoded here
                    unread += 1
                    continue
                if picture is None:
                    continue
                if missing or left <= 0:
                    unread += 1
                else:
                    left -= 1
                    scanned[index] = picture
            if scanned:
                try:
                    found = pictures.texts(list(scanned.values()), alive)
                except pictures.NoRecognizer:
                    missing, found = True, []
                    unread += len(scanned)
                for index, text in zip(scanned, found, strict=not missing):
                    read[index] = page_text(f"{read[index]}\n{text}")
            for index, text in read.items():
                yield from divided(enumerate(text.splitlines(), 1), place={"page": index + 1})
        if unread and lacking is not None:
            why = pictures.MISSING if missing else (
                f"the text of {_MOST_SCANNED} pages is recognized at most" if left <= 0 else "they are stored in a form that cannot be decoded")
            lacking.append(f"{unread} of its {count} pages are pictures without text: {why}")

    # Programs leave the name of the file they made it from as the title.
    return "" if re.search(r"\.\w{2,5}$|^untitled|^microsoft word", title, re.IGNORECASE) or len(title) > 200 else title, pages()


class _Recognizer:
    """The text in the pictures of an Office file, recognized several at a time. A picture that is there more than
    once, such as a logo, is read where it is first."""

    def __init__(self, member: Callable[[str], bytes] | None, alive: Callable[..., None]) -> None:
        self._member = member
        self._alive = alive
        self._seen: set[Any] = set()
        self._batch: list[tuple[int, Any]] = []
        self._texts: dict[int, list[str]] = {}
        self._count = self._unread = 0
        self._missing = False

    def beside(self, items: Iterable[tuple[Any, Iterable[Any]]]) -> Iterator[tuple[Any, list[str]]]:
        """Each of ``items``, given with its pictures, with the lines recognized in them."""
        from . import pictures

        held: list[tuple[Any, list[int]]] = []
        for item, shown in items:
            asked = [number for picture in shown if (number := self._ask(picture)) is not None]
            held.append((item, asked))
            if not self._batch or len(self._batch) >= pictures.AT_ONCE:
                self._recognize()
                yield from self._answered(held)
                held = []
        self._recognize()
        yield from self._answered(held)

    def _answered(self, held: list[tuple[Any, list[int]]]) -> Iterator[tuple[Any, list[str]]]:
        for item, asked in held:
            yield item, [line for number in asked for line in self._texts.pop(number, ())]

    def _ask(self, picture: Any) -> int | None:
        from . import pictures

        if self._member is None or picture in self._seen:
            return None
        self._seen.add(picture)
        try:
            shown = pictures.of_member(self._member(picture.part), picture.crop, picture.turns)
        except Exception:  # noqa: BLE001 - a picture in a form that cannot be decoded here
            self._count += 1
            self._unread += 1
            return None
        if shown is None:
            return None
        self._count += 1
        if self._missing or self._count > _MOST_SCANNED:
            self._unread += 1
            return None
        if len(self._batch) >= pictures.AT_ONCE:
            self._recognize()
        self._batch.append((self._count, shown))
        return self._count

    def _recognize(self) -> None:
        from . import pictures

        batch, self._batch = self._batch, []
        if not batch:
            return
        self._alive()
        try:
            found = pictures.texts([shown for _number, shown in batch], self._alive)
        except pictures.NoRecognizer:
            self._missing = True
            self._unread += len(batch)
            return
        for (number, _shown), text in zip(batch, found, strict=True):
            text = page_text(text)
            if len(_WORD.findall(text)) >= _LEAST_LETTERS:
                # A line that begins like a heading or a fence of Markdown is neither.
                self._texts[number] = [line.lstrip("#`~ ") for line in text.splitlines()]

    def lacking(self) -> str:
        """What to say of the pictures that were not read; empty when there are none."""
        from . import pictures

        if not self._unread:
            return ""
        why = pictures.MISSING if self._missing else (
            f"the text of {_MOST_SCANNED} pictures is recognized at most" if self._count > _MOST_SCANNED
            else "they are stored in a form that cannot be decoded")
        return f"the text in {self._unread} of its {self._count} pictures is not searched: {why}"


def _office_passages(native: str, path: str, alive: Callable[..., None], lacking: list[str]) -> Iterator[Passage]:
    from openprogram.programs.tools.files import _office

    with _office.opened(native, path) as reader:
        recognizer = _Recognizer(getattr(reader, "member", None), alive)
        if isinstance(reader, _office.Document):
            lines = (((number, line), shown) for number, (line, shown) in enumerate(_office.lines_and_pictures(reader), 1))
            # What a picture says stands at the line that names it.
            yield from divided(((number, line) for (number, own), said in recognizer.beside(lines) for line in (own, *said)),
                               markdown=True)
        elif hasattr(reader, "count"):
            for (number, slide), said in recognizer.beside(_slides(reader, alive)):
                lines = [line for line in _office.block_lines(slide.blocks) if line]
                heading = lines[0].strip()[:120] if lines else ""
                lines += said
                if slide.notes:
                    lines.append(slide.notes)
                yield from divided(enumerate(lines, 1), place={"slide": number}, heading=heading)
        else:
            for sheet in reader.sheets:
                alive()
                if not sheet.hidden:
                    yield from _sheet(reader, sheet, recognizer)
        if why := recognizer.lacking():
            lacking.append(why)


def _slides(deck: Any, alive: Callable[..., None]) -> Iterator[tuple[tuple[int, Any], Iterable[Any]]]:
    for number in range(1, deck.count + 1):
        slide = deck.slide(number)
        # How far it is, where pictures make it take longer.
        alive(**({"page": number, "pages": deck.count} if slide.pictures else {}))
        yield (number, slide), slide.pictures


def _sheet(book: Any, sheet: Any, recognizer: _Recognizer) -> Iterator[Passage]:
    """The rows of a sheet, those of a passage led by the sheet's header row."""
    header = ""
    held: list[str] = []
    first = last = size = 0

    def passage() -> Passage:
        lead = [] if not header or first <= 1 or held[0] == header else [header]
        return Passage("\n".join([*lead, *held]), {"sheet": sheet.name, "row": first, "end_row": last}, sheet.name)

    for at, (number, cells) in enumerate(book.rows(sheet.key)):
        if at >= _MOST_ROWS:
            break
        values = [str(cells[column]) for column in sorted(cells)]
        line = "\t".join(value for value in values if value)
        if not line:
            continue
        if not header and len(values) > 1:
            header = line[:400]
        line = line[:_MOST * 2]
        if held and size + _length(line) > _MOST:
            yield passage()
            held, size = [], 0
        if not held:
            first = number
        held.append(line)
        size, last = size + _length(line) + 1, number
    if held:
        yield passage()
    extras = book.extras(sheet.key)
    for row, _column, text in extras.charts:
        if text and _WORD.search(text):
            yield from divided([(1, " ".join(str(text).split()))], place={"sheet": sheet.name, "row": max(row, 1)}, heading=sheet.name)
    for row, said in recognizer.beside((row, (picture,)) for row, picture in extras.pictures):
        yield from divided(enumerate(said, 1), place={"sheet": sheet.name, "row": max(row, 1)}, heading=sheet.name)


def _epub(native: str, alive: Callable[..., None]) -> tuple[str, Iterator[Passage]]:
    """The chapters of an EPUB book, in its reading order."""
    import posixpath
    import xml.etree.ElementTree as ET
    from urllib.parse import unquote

    def local(element: Any) -> str:
        return element.tag.rpartition("}")[2]

    archive = zipfile.ZipFile(native)
    try:
        container = ET.fromstring(archive.read("META-INF/container.xml"))
        package = next(node.get("full-path") for node in container.iter() if local(node) == "rootfile")
        book = ET.fromstring(archive.read(package))
    except (StopIteration, ET.ParseError, KeyError, zipfile.BadZipFile) as exc:
        archive.close()
        raise CannotRead("damaged", "it is not an EPUB book, or it is damaged") from exc
    title = next((node.text or "" for node in book.iter() if local(node) == "title"), "").strip()
    files = {node.get("id"): node.get("href") or "" for node in book.iter() if local(node) == "item"}
    order = [files.get(node.get("idref"), "") for node in book.iter() if local(node) == "itemref"]

    def chapters() -> Iterator[Passage]:
        with archive:
            for number, href in enumerate(filter(None, order), 1):
                alive()
                try:
                    info = archive.getinfo(posixpath.normpath(posixpath.join(posixpath.dirname(package), unquote(href))))
                except KeyError:
                    continue
                if info.file_size > MOST_TEXT:
                    continue
                name, text = html_text(archive.read(info).decode("utf-8", "replace"))
                yield from divided(enumerate(text.split("\n"), 1), markdown=True, place={"chapter": number}, heading=name)
    return title, chapters()


# -- web pages -------------------------------------------------------------


def html_text(source: str) -> tuple[str, str]:
    """``(title, text)`` of an HTML page: its headings as Markdown, without scripts and navigation."""
    import html

    from openprogram.programs.tools.web.web_fetch import _strip_with_trafilatura

    found = re.search(r"<title[^>]*>(.*?)</title>", source[:200_000], re.IGNORECASE | re.DOTALL)
    title = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", found[1])).split()) if found else ""
    text = _strip_with_trafilatura(source, "markdown") if len(source) < 2_000_000 else None
    return title[:200], text or _page_as_markdown(source)


def _page_as_markdown(source: str) -> str:
    from openprogram.programs.tools.web.web_fetch import _StripTagsParser

    class Parser(_StripTagsParser):
        _DROP = _StripTagsParser._DROP | {"nav", "footer", "template", "svg", "button", "select"}

        def handle_starttag(self, tag: str, attrs: list) -> None:
            super().handle_starttag(tag, attrs)
            if not self._drop_depth:
                if len(tag) == 2 and tag[0] == "h" and tag[1] in "123456":
                    self._out.append("#" * int(tag[1]) + " ")
                elif tag == "li":
                    self._out.append("- ")
                elif tag in ("td", "th"):
                    self._out.append("\t")

    parser = Parser(keep_links=False)
    try:
        parser.feed(source)
        parser.close()
    except (ValueError, AssertionError):    # it keeps what it parsed before
        pass
    return parser.result()


def _host(address: str) -> str | None:
    from openprogram.host.security.url_policy import URLPolicyError, normalize_url

    try:
        return urlsplit(normalize_url(address).safe_url).hostname
    except URLPolicyError:
        return None


def fetch_page(address: str) -> tuple[str, str]:
    """``(title, text)`` of the page at ``address``, a web page, a text or a PDF. Raises :class:`CannotRead`."""
    import io

    import httpx

    from openprogram.host.security.url_policy import URLPolicyError
    from openprogram.programs.tools.web import web_fetch
    from openprogram.state.user.config import read_config

    # The owner names the address, so it may be one of the own network unless the setting keeps fetches out of it.
    limits = (read_config().get("security") or {}).get("outbound_url") or {}
    try:
        try:
            final, kind, body, cut = web_fetch._fetch_with_cf_fallback(address, web_fetch.DEFAULT_TIMEOUT, owner=False)
        except URLPolicyError as exc:
            # A page of the web may not lead the fetch into the own network: only the address itself may be there.
            if limits.get("model_tools", "open") != "open" or urlsplit(exc.safe_url).hostname != _host(address):
                raise
            final, kind, body, cut = web_fetch._fetch_with_cf_fallback(address, web_fetch.DEFAULT_TIMEOUT, owner=True)
    except httpx.HTTPStatusError as exc:
        raise CannotRead("unreachable", f"the server answers {exc.response.status_code} {exc.response.reason_phrase}".strip()) from exc
    except httpx.TimeoutException as exc:
        raise CannotRead("unreachable", "the server does not answer in time") from exc
    except URLPolicyError as exc:
        raise CannotRead("denied", f"the address may not be fetched ({exc.reason})") from exc
    except (httpx.HTTPError, OSError, RuntimeError) as exc:
        raise CannotRead("unreachable", f"the server cannot be reached ({type(exc).__name__})") from exc
    if "pdf" in kind or body.startswith(b"%PDF-"):
        if cut:
            raise CannotRead("too_large", "it is a PDF larger than 5 MB; download it and add the file")
        title, passages = _pdf(io.BytesIO(body), _quiet)
        pages: dict[int, list[str]] = {}
        for passage in passages:
            pages.setdefault(passage.place["page"], []).append(passage.content)
        text = "\n\n".join(f"## Page {number}\n\n" + "\n\n".join(parts) for number, parts in pages.items())
    elif not kind or kind.startswith("text/") or "html" in kind or "xml" in kind or "json" in kind:
        text = _decoded_page(body, kind)
        title = ""
        if "html" in kind or "<html" in text[:512].lower():
            title, text = html_text(text)
    else:
        raise CannotRead("damaged", f"it is no page with text ({kind.split(';')[0]})")
    if not _WORD.search(text):
        raise CannotRead("damaged", "the page holds no text; it may be made by a program in the browser")
    return title or final, text


def _decoded_page(body: bytes, kind: str) -> str:
    """The page in the encoding the server names, else the one it declares itself."""
    from openprogram.programs.tools.web.web_fetch import _decode_body
    from openprogram.state.files.text_encoding import UndecodableText, file_text

    if "charset=" not in kind:
        try:
            return file_text(body).text
        except UndecodableText:
            pass
    return _decode_body(body, kind)


def page_passages(title: str, text: str) -> Reading:
    """The passages of a web page or note whose text is kept in the collection."""
    kept, more = _first(divided(enumerate(text.splitlines(), 1), markdown=True), _quiet)
    return _reading(title, kept, more)


__all__ = ["CannotRead", "MOST_BYTES", "MOST_PASSAGES", "Reading", "divided", "fetch_page", "html_text", "is_left_out",
           "page_passages", "page_text", "read_file"]
