"""The XML of a part as a tree that is written back byte for byte where nothing was changed.

A program that reads and writes the XML with a common library renames its
prefixes, and Word refuses a file whose ``mc:Ignorable`` names a prefix that
is gone. Here every tag and every text keeps the characters it had.
"""
from __future__ import annotations

from collections.abc import Iterator
import copy
from html import unescape
import re

from ooxml import esc

_TOKEN = re.compile(r"""<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?.*?\?>|<!(?!--|\[CDATA\[)[^>]*>"""
                    r"""|<(?P<end>/)?(?P<name>[^\s<>/]+)(?P<given>[^<>"']*(?:"[^"]*"[^<>"']*|'[^']*'[^<>"']*)*)>""", re.DOTALL)
_GIVEN = re.compile(r"""\s([^\s=]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")


class Element:
    """A tag with its attributes as they are written (``given``) and what it holds: texts and elements."""

    __slots__ = ("name", "given", "held")

    def __init__(self, name: str, given: str = "", held: list[str | Element] | None = None):
        self.name, self.given, self.held = name, given, held if held is not None else []

    @property
    def local(self) -> str:
        """The name without its prefix."""
        return self.name.rpartition(":")[2]

    @property
    def prefix(self) -> str:
        """The prefix with its colon, or ""."""
        return self.name[:-len(self.local)] if ":" in self.name else ""

    def children(self) -> list[Element]:
        return [node for node in self.held if isinstance(node, Element)]

    def child(self, *path: str) -> Element | None:
        """The first child of that local name; more names go further down."""
        found: Element | None = self
        for name in path:
            found = next((node for node in found.children() if node.local == name), None) if found is not None else None
        return found

    def walk(self) -> Iterator[Element]:
        """This element and every one inside it, in the order of their start tags."""
        waiting: list[Element] = [self]
        while waiting:
            node = waiting.pop()
            yield node
            waiting.extend(reversed(node.children()))

    def get(self, name: str, default: str = "") -> str:
        """An attribute by its local name; one without a prefix is preferred."""
        found = [(key, double or single) for key, double, single in _GIVEN.findall(self.given)]
        for key, value in found:
            if key == name:
                return unescape(value)
        return next((unescape(value) for key, value in found if key.endswith(":" + name)), default)

    def set(self, name: str, value: str) -> None:
        """Writes an attribute under its full name."""
        written = f'{name}="{esc(value)}"'
        changed, count = re.subn(rf"""(\s){re.escape(name)}\s*=\s*(?:"[^"]*"|'[^']*')""", lambda match: match[1] + written, self.given, count=1)
        self.given = changed if count else f"{self.given.rstrip()} {written}"

    def drop(self, pattern: str) -> None:
        """Takes away the attributes whose full name matches ``pattern``."""
        self.given = re.sub(rf"""\s(?:{pattern})\s*=\s*(?:"[^"]*"|'[^']*')""", "", self.given)

    def text(self) -> str:
        """The characters directly in this element."""
        out = []
        for part in self.held:
            if isinstance(part, str):
                if part.startswith("<![CDATA["):
                    out.append(part[9:-3])
                elif not part.startswith(("<!--", "<?")):
                    out.append(unescape(part))
        return "".join(out)

    def copy(self) -> Element:
        return copy.deepcopy(self)

    def xml(self) -> str:
        out: list[str] = []
        _write(self, out)
        return "".join(out)


def _write(node: Element, out: list[str]) -> None:
    if not node.held:
        out.append(f"<{node.name}{node.given}/>")
        return
    out.append(f"<{node.name}{node.given}>")
    for part in node.held:
        if isinstance(part, str):
            out.append(part)
        else:
            _write(part, out)
    out.append(f"</{node.name}>")


class Part:
    """An XML part: ``root`` and what stands before and after it."""

    def __init__(self, data: bytes | str):
        text = data if isinstance(data, str) else decoded(data)
        self.before, self.after = "", ""
        self.root = Element("")
        open_: list[Element] = []
        at = 0
        for match in _TOKEN.finditer(text):
            if match.start() > at:
                self._add(open_, text[at:match.start()])
            at = match.end()
            name = match["name"]
            if name is None:
                self._add(open_, match[0])
            elif match["end"]:
                if not open_ or open_[-1].name != name:
                    raise ValueError(f"the XML is damaged: </{name}> closes nothing")
                node = open_.pop()
                if not node.held:
                    node.held.append("")
            else:
                given = match["given"]
                alone = given.endswith("/")
                node = Element(name, given[:-1] if alone else given)
                if open_:
                    open_[-1].held.append(node)
                elif self.root.name:
                    raise ValueError("the XML is damaged: it has two roots")
                else:
                    self.root = node
                if not alone:
                    open_.append(node)
        if open_ or not self.root.name:
            raise ValueError("the XML is damaged: it ends too early")
        self.after += text[at:]

    def _add(self, open_: list[Element], text: str) -> None:
        if open_:
            open_[-1].held.append(text)
        elif self.root.name:
            self.after += text
        else:
            self.before += text

    def data(self) -> bytes:
        return (self.before + self.root.xml() + self.after).encode("utf-8")


def decoded(data: bytes) -> str:
    """A part as text. It is written back as UTF-8, and its first line says so."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16")
        return re.sub(r"""^(<\?xml[^>]*?encoding\s*=\s*)["'][^"']*["']""", r'\1"UTF-8"', text)
    return data.decode("utf-8-sig")


def fragment(text: str) -> list[Element]:
    """The elements of a piece of XML. Its prefixes are those of the part it goes into."""
    return Part(f"<held>{text}</held>").root.children()


def new(like: Element, name: str, given: str = "", held: list[str | Element] | None = None) -> Element:
    """An element with the prefix of ``like``."""
    return Element(like.prefix + name, f" {given}" if given else "", held)
