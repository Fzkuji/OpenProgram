"""The text of a web page: its encoding, and its HTML as Markdown.

``web_fetch`` and the knowledge collections read pages with it.
"""
from __future__ import annotations

import logging
import re
from html.parser import HTMLParser
from urllib.parse import urljoin

_log = logging.getLogger(__name__)

# -- encoding --------------------------------------------------------------


def _codec(name: str) -> str:
    """The codec a browser reads ``name`` with: a page labelled gb2312 or gbk holds GB18030 as well."""
    import codecs

    try:
        found = codecs.lookup(name).name
        # Not a transform such as hex, which decodes bytes to bytes.
        b"a".decode(found)
    except (LookupError, UnicodeError):
        return ""
    return {"gb2312": "gb18030", "gbk": "gb18030", "big5": "cp950", "euc_kr": "cp949", "shift_jis": "cp932",
            "iso8859-1": "cp1252", "ascii": "utf-8"}.get(found, found)


def _share(text: str, *ranges: tuple[str, str]) -> float:
    beyond = [char for char in text if char > "\x7f"]
    return sum(any(low <= char <= high for low, high in ranges) for char in beyond) / max(1, len(beyond))


def _guessed(body: bytes) -> str:
    """The codec of a page that names none and is not UTF-8, or "" when it cannot be told.

    Japanese is known by its kana and Korean by its syllables. Simplified Chinese is nearly all in the common
    characters of GB 2312, and traditional Chinese in those of Big5. Accented letters stand alone in a word.
    """
    def read(encoding: str) -> str:
        # A few damaged bytes, as where the page was cut, do not change what the rest is.
        text = body.decode(encoding, "replace")
        return text if text.count("\ufffd") * 50 <= sum(char > "\x7f" for char in text) + 49 else ""

    def common(encoding: str, first: tuple[int, int], second: int) -> bool:
        text = read(encoding)
        pairs = [char.encode(encoding) for char in set(text) if "\u4e00" <= char <= "\u9fff"]
        fitting = [pair for pair in pairs if first[0] <= pair[0] <= first[1] and pair[1] >= second]
        return (len(pairs) >= 4 and len(fitting) >= 0.85 * len(pairs)
                and _share(text, ("\u3000", "\u9fff"), ("\uff00", "\uffef")) >= 0.8)

    body = body[:200_000]
    for encoding in ("cp932", "euc_jp"):
        if _share(read(encoding), ("\u3041", "\u30ff")) >= 0.25:
            return encoding
    if _share(read("cp949"), ("\uac00", "\ud7a3")) >= 0.9:
        return "cp949"
    if common("gb18030", (0xB0, 0xD7), 0xA1):
        return "gb18030"
    if common("cp950", (0xA4, 0xC6), 0x40):
        return "cp950"
    runs = re.findall(rb"[\x80-\xff]+", body)
    return "cp1252" if sum(len(run) == 1 for run in runs) >= 0.8 * len(runs) else ""


def page_source(body: bytes, content_type: str) -> tuple[str, bool]:
    """A page as text, and whether its encoding is known.

    The encoding is the one the server names, when the page is text in it. Many servers name one for all their
    pages, and Latin-1 fits any bytes; the page is then read as UTF-8, as what it declares itself, or as guessed.
    """
    from openprogram.state.files.text_encoding import UndecodableText, declared_encoding, file_text

    found = re.search(r"charset=[\"']?([\w.:-]+)", content_type or "", re.IGNORECASE)
    named = _codec(found[1]) if found else ""
    if named and named != "cp1252":
        try:
            return body.decode(named).removeprefix("\ufeff"), True
        except UnicodeDecodeError:
            pass
    text = body.decode("utf-8", "replace")
    # UTF-8 with a damaged character here and there is still UTF-8.
    if sum(char > "\x7f" for char in text) >= 5 * text.count("\ufffd"):
        return text.removeprefix("\ufeff"), True
    # Not UTF-8, whatever it declares.
    if (codec := _codec(declared_encoding(body) or "")) and codec != "utf-8":
        return body.decode(codec, "replace"), True
    try:
        return file_text(body).text, True    # by its byte order mark
    except UndecodableText:
        codec = _guessed(body) or named
    return (body.decode(codec, "replace"), True) if codec else (text, False)


# -- HTML ------------------------------------------------------------------

_BLANK = re.compile(r"\s+")
#: The first line that says something, behind the mark it begins with.
_FIRST_LINE = re.compile(r"^(\s*(?:#+ |- |\d+\. |\| )?)(.*\S)", re.MULTILINE)
#: What a heading's link to itself shows.
_PERMALINKS = frozenset({"", "#", "¶", "§", "🔗", "\uf0c1"})


class _Page(HTMLParser):
    """HTML as Markdown, or as plain text without marks."""

    _NEVER = frozenset({"script", "style", "noscript", "iframe", "template", "svg", "title"})
    _FURNITURE = frozenset({"nav", "footer", "button", "select"})
    _APART = frozenset({"p", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote", "table", "figure", "dl", "hr"})
    _LINES = frozenset({"div", "section", "article", "main", "header", "aside", "form", "address", "ul", "ol", "li", "tr",
                        "dt", "dd", "caption", "figcaption", "summary", "details"})

    def __init__(self, *, base: str, links: bool, markdown: bool, furniture: bool) -> None:
        super().__init__(convert_charrefs=True)
        self._dropped = self._NEVER if furniture else self._NEVER | self._FURNITURE
        self._base, self._links, self._markdown = base, links and markdown, markdown
        self._out: list[str] = []
        self._breaks = 0            # Line ends to write before the next text.
        self._mark = ""             # What the next text begins with: "## ", "- " or " | ".
        self._dropping: list[str] = []
        self._lists: list[int] = []  # The number of the last item of each open list, -1 for one without numbers.
        self._open: dict[str, tuple[int, str]] = {}  # Where an open a, code, pre or main began, and its address.
        self._cells = self._row = 0  # The cells of the open table row so far, and where the row began.
        self.title = ""
        self.main = ""              # The text of the page's main part.

    def _write(self, text: str) -> None:
        if "pre" in self._open:
            self._out.append(text)
            return
        text = _BLANK.sub(" ", text)
        fresh = bool(self._breaks) or not self._out or self._out[-1][-1:] in ("", " ", "\n")
        text = text.lstrip() if fresh or self._mark else text
        if not text:
            return
        mark = self._mark.lstrip() if fresh else self._mark
        if self._breaks and self._out:
            self._out[-1] = self._out[-1].rstrip(" ")
            self._out.append("\n" * self._breaks)
            if self._lists and self._markdown:
                self._out.append("  " * min(20, len(self._lists) - bool(mark)))
        self._out.append(mark + text)
        self._breaks, self._mark = 0, ""

    def _break(self, lines: int) -> None:
        if "pre" in self._open:
            if self._out[-1:] and not self._out[-1].endswith("\n"):
                self._out.append("\n")
        elif not self._mark:    # The text of an item or a cell begins beside its mark.
            self._breaks = max(self._breaks, lines)

    def _begin(self, mark: str, lines: int) -> None:
        """Start a line that begins with ``mark``."""
        self._mark = ""
        self._break(lines)
        self._mark = mark if self._markdown and "pre" not in self._open else ""

    def _taken(self, tag: str) -> tuple[str, str]:
        """What was written since ``tag`` was opened, taken back out, and the address it has."""
        at, address = self._open.pop(tag)
        text = "".join(self._out[at:])
        del self._out[at:]
        return text, address

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "body":    # The end tags of what stands before it may be left out.
            self._dropping.clear()
        given = dict(attrs)
        if tag in self._dropped or tag in self._dropping or (
                given.get("role") == "navigation" and "nav" in self._dropped):
            self._dropping.append(tag)
        if self._dropping:
            return
        if tag in self._APART:
            self._break(2)
        elif tag in self._LINES:
            self._break(1)
        if tag == "br":
            if "pre" in self._open:
                self._out.append("\n")
            else:
                self._breaks = min(2, self._breaks + 1)
        elif tag == "base" and given.get("href"):
            self._base = urljoin(self._base, given["href"])
        elif tag in ("ul", "ol"):
            self._lists.append(0 if tag == "ol" else -1)
        elif tag == "li":
            if self._lists and self._lists[-1] >= 0:
                self._lists[-1] += 1
                self._begin(f"{self._lists[-1]}. ", 1)
            else:
                self._begin("- ", 1)
        elif re.fullmatch("h[1-6]", tag):
            self._begin("#" * int(tag[1]) + " ", 2)
        elif tag == "tr":
            self._begin("", 1)
            self._cells, self._row = 0, len(self._out)
        elif tag in ("td", "th"):
            if self._cells:
                self._mark = self._mark.rstrip() + " | "
                if len(self._out) > self._row:
                    self._breaks = 0
            self._cells += 1
        elif tag == "main" or given.get("role") == "main":
            self._open.setdefault("main", (len(self._out), ""))
        elif tag == "pre" and "pre" not in self._open:
            self._write_breaks()
            self._open["pre"] = (len(self._out), "")
        elif tag == "code" and "pre" not in self._open:
            self._open["code"] = (len(self._out), "")
        elif tag == "a" and self._links and not self._open.keys() & {"pre", "code"}:
            self._open["a"] = (len(self._out), given.get("href") or "")

    def _write_breaks(self) -> None:
        """Begin the line of a block of code, which stands under the mark of its list item."""
        if self._mark.strip():
            self._out.append("\n" * self._breaks + self._mark.strip())
            self._breaks = 1
        if self._breaks and self._out:
            self._out.append("\n" * self._breaks)
        self._breaks, self._mark = 0, ""

    def handle_endtag(self, tag: str) -> None:
        if self._dropping:
            if tag in self._dropping:
                while self._dropping.pop() != tag:
                    pass
            return
        if tag == "pre" and "pre" in self._open:
            text = re.sub(r"\A[ \t]*\n", "", self._taken("pre")[0]).rstrip()
            if text and self._markdown:
                fence = "````" if "```" in text else "```"
                text = f"{fence}\n{text}\n{fence}"
            if text:
                self._out.append(text)
        elif tag == "code" and "code" in self._open:
            text = self._taken("code")[0]
            found = _FIRST_LINE.search(text) if self._markdown else None
            whole = found is not None and found.end(2) == len(text.rstrip())
            self._out.append(f"{text[:found.start(2)]}`{found[2]}`{text[found.end(2):]}" if whole else text)
        elif tag == "a" and "a" in self._open:
            self._out.append(self._linked(*self._taken("a")))
        elif tag in ("ul", "ol") and self._lists:
            self._lists.pop()
            self._begin("", 1 if self._lists else 2)
        elif re.fullmatch("h[1-6]|li|tr", tag):
            self._mark = ""    # of one without text
        elif tag == "main":
            self._main_ended()
        if tag in self._APART:
            self._break(2)
        elif tag in self._LINES:
            self._break(1)

    def _main_ended(self) -> None:
        if "main" in self._open:
            self.main = max(self.main, "".join(self._out[self._open.pop("main")[0]:]), key=len)

    def _linked(self, text: str, address: str) -> str:
        """The text of a link with its address: of several lines the first that says something has it."""
        if address.startswith("#") and text.strip() in _PERMALINKS:
            return ""
        if not text.strip() or not address or address.startswith(("#", "javascript:", "data:")):
            return text
        try:
            address = urljoin(self._base, address.strip())
        except ValueError:    # no valid address: as it stands
            pass
        found = _FIRST_LINE.search(text)
        return f"{text[:found.start(2)]}[{found[2]}]({address}){text[found.end(2):]}" if found else text

    def handle_data(self, data: str) -> None:
        if not self._dropping:
            self._write(data)
        elif self._dropping == ["title"] and not self.title:
            self.title = " ".join(data.split())[:200]

    def text(self) -> str:
        for tag in ("code", "a", "pre"):    # left open by the page
            if tag in self._open:
                self.handle_endtag(tag)
        self._main_ended()
        # Not by a pattern for spaces before a line end: one long run of spaces would take it minutes.
        return "\n".join(line.rstrip(" ") for line in "".join(self._out).split("\n")).strip()


def page_markdown(source: str, *, base: str = "", links: bool = False, markdown: bool = True) -> tuple[str, str]:
    """``(title, text)`` of an HTML page, without scripts and navigation.

    Headings, lists and code are Markdown, table cells are divided by ``|``, and with ``links`` a link has its
    address, made absolute with ``base``. Of a page that marks its main part only that part is given.
    """
    page = title = ""
    for furniture in (False, True):    # A page of nothing but navigation is given with it.
        parser = _Page(base=base, links=links, markdown=markdown, furniture=furniture)
        try:
            parser.feed(source)
            parser.close()
        except (ValueError, AssertionError):    # it keeps what it parsed before
            _log.debug("HTML parsing stopped early", exc_info=True)
        page, title = parser.text(), parser.title
        main = parser.main.strip()
        if len(main) >= 200:
            page = main
        if page:
            break
    return title, page


__all__ = ["page_markdown", "page_source"]
