"""The text of an HTML page or mail, a line for each block."""
from __future__ import annotations

from html.parser import HTMLParser
import re


class _Text(HTMLParser):
    _DROP = {"script", "style", "noscript", "iframe", "template", "svg"}
    _BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "section", "article", "td",
              "table", "ul", "ol", "header", "footer", "main", "nav", "option", "dt", "dd"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.title = ""
        self._dropped = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in self._DROP:
            self._dropped += 1
        elif tag == "title" and not self.title:
            self._in_title = True
        elif tag in self._BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._DROP:
            self._dropped = max(0, self._dropped - 1)
        elif tag == "title":
            self._in_title = False
        elif tag in self._BLOCK:
            self.out.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._dropped:
            self.out.append(data)


def text_of(html: str) -> tuple[str, str]:
    """(title, text) of ``html``."""
    parser = _Text()
    parser.feed(html)
    parser.close()
    lines = (re.sub(r"\s+", " ", line).strip() for line in "".join(parser.out).split("\n"))
    return " ".join(parser.title.split()), "\n".join(line for line in lines if line)


__all__ = ["text_of"]
