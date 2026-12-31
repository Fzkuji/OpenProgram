"""What a tool call says was searched and read.

``seen(tool, arguments, text, ...)`` turns one ended call into a
:class:`Seen`: the query and the results of a search, or the address and the
text of what was read. A search result is not a source: nothing but the title
and a line of the page was seen. It becomes one when the page is read, or when
the provider's own search cites it (``cited``).

The names are those of OpenProgram's tools and of the outside agents (Claude
Code, Codex, Antigravity, Gemini CLI). A tool of an MCP server counts as a
reader when its name says so and its arguments hold one web address.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

#: The search in the person's knowledge collections, whose passages are text of their documents.
KNOWLEDGE_TOOL = "search_knowledge"
SEARCH_TOOLS = frozenset({"web_search", "websearch", "google_web_search", "search_web", KNOWLEDGE_TOOL})
PAGE_TOOLS = frozenset({"web_fetch", "webfetch", "read_url_content", "fetch", "fetch_url"})
FILE_TOOLS = frozenset({"read", "read_file", "view_file", "pdf"})
_MCP_READER = re.compile(r"fetch|scrape|crawl|extract|read|browse|get_page|open_page", re.IGNORECASE)
_MCP_SEARCH = re.compile(r"search", re.IGNORECASE)

#: How a source was read. ``page`` and ``file``: its text went to the model and
#: is kept. ``excerpt``: the provider's search read it and cites it. ``opened``:
#: an outside agent opened it and does not say what it read.
KINDS = ("page", "file", "excerpt", "opened")

#: The most text of one source that is kept: more than ``web_fetch`` returns.
MAX_TEXT = 200_000

_ADDRESS = re.compile(r"https?://[^\s<>\"'`|\\^{}\[\]]+")
_TRACKING = re.compile(r"utm_\w+|gclid|fbclid|mc_[ce]id|ref_src|igshid", re.IGNORECASE)
_RESULT = re.compile(r"^\s*(?:\d+\.\s+\*\*(?P<bold>.+?)\*\*|(?P<plain>.+?)) — (?P<url>https?://\S+)\s*$", re.MULTILINE)
_PAGE_HEAD = re.compile(r"^# (?P<url>https?://\S+)\n\(content-type: [^)\n]*\)\n(?:Title: (?P<title>[^\n]*)\n)?\n*", re.MULTILINE)
_HEADING = re.compile(r"^#{1,3}\s+(?P<text>\S.*?)\s*#*$", re.MULTILINE)
_LINE_NUMBER = re.compile(r"^ *\d+\t", re.MULTILINE)
_NOT_A_PAGE = re.compile(r"unsupported Content-Type 'application/octet-stream|the PDF at \S+ is larger than|this PDF has no text layer")


@dataclass
class Seen:
    """What one call saw. ``reads`` holds :class:`Read` entries, ``found`` search results by address."""

    query: str = ""
    found: dict[str, str] = field(default_factory=dict)
    reads: list["Read"] = field(default_factory=list)
    failed: str = ""
    #: The address of a PDF that is downloaded and read as a file.
    pdf: str = ""


@dataclass
class Read:
    address: str
    kind: str
    #: Of a file, its name when its path does not tell it.
    title: str = ""
    text: str = ""


def key_of(address: str) -> str:
    """What makes two addresses the same source: no fragment, tracking arguments or closing slash."""
    if not re.match(r"(?i)https?://", address):
        return os.path.normcase(os.path.normpath(address))
    parts = urlsplit(address)
    query = urlencode([(name, value) for name, value in parse_qsl(parts.query, keep_blank_values=True)
                       if not _TRACKING.fullmatch(name)])
    host = parts.netloc.lower().removeprefix("www.")
    return urlunsplit(("https", host, parts.path.rstrip("/"), query, ""))


def addresses(text: str) -> list[str]:
    """The web addresses in a text, in order, without the punctuation of the sentence around them."""
    return [found.group().rstrip(".,;:!?)*_，。；：！？）") for found in _ADDRESS.finditer(text or "")]


def exact(address: str) -> str:
    """An address as it is asked for: no fragment, closing slash or punctuation of a sentence; all else counts."""
    address = str(address or "").strip().partition("#")[0].rstrip(".,;:!?)*_，。；：！？）").rstrip("/")
    scheme, _, rest = address.partition("://")
    host = re.match(r"[^/?]*", rest).group()
    return f"{scheme.lower()}://{host.lower()}{rest[len(host):]}"


def _arguments(value: Any) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _first(arguments: dict, *names: str) -> str:
    for name in names:
        value = arguments.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, list) and value and isinstance(value[0], str):
            return value[0].strip()
    return ""


def name_of(address: str) -> str:
    """How a source without a title is called: its file name, or its host and path."""
    if not re.match(r"(?i)https?://", address):
        return os.path.basename(address.rstrip("/\\")) or address
    parts = urlsplit(address)
    path = unquote(parts.path).strip("/")
    return f"{parts.netloc.removeprefix('www.')}/{path}" if path else parts.netloc.removeprefix("www.")


def _heading(text: str) -> str:
    match = _HEADING.search(text[:4000])
    title = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", match.group("text")) if match else ""
    title = re.sub(r"[*_`]+", "", title).strip()
    return title if 3 <= len(title) <= 200 else ""


def _results(text: str) -> dict[str, str]:
    found = {match["url"]: (match["bold"] or match["plain"] or "").strip() for match in _RESULT.finditer(text)}
    if not found:
        found = {address: "" for address in addresses(text)[:50]}
    return found


def _own_file(path: str) -> bool:
    """Whether a path is OpenProgram's own record (a kept tool result, a skill), which is no source."""
    from openprogram.state.paths import get_state_dir

    try:
        state = os.path.normcase(os.path.realpath(get_state_dir()))
        return os.path.normcase(os.path.realpath(path)).startswith(state + os.sep)
    except (OSError, ValueError):
        return False


def _attached(path: str) -> str:
    """The name of a file a person attached to a message, by the place the conversation keeps it at; else ``""``."""
    from openprogram.state.store.record.database import StoreError
    from openprogram.state.store.record.record import record_at

    folder, stored = os.path.split(os.path.realpath(path))
    if os.path.basename(folder) != "files":
        return ""
    try:
        rows = record_at(os.path.dirname(folder)).read(lambda db: db.execute(
            "SELECT f.name FROM file f JOIN node n ON n.n=f.node WHERE f.stored=? AND n.role='user' LIMIT 1", (stored,)).fetchall())
    except (OSError, StoreError):
        return ""
    return str(rows[0][0] or stored) if rows else ""


#: A passage of ``search_knowledge``: its link, a line about it, its text.
_PASSAGE = re.compile(r"^\[\d+\] \[(?P<label>.*)\]\((?P<target>\S+)\)(?P<web> \(web page\))?(?: \(note\))?$", re.MULTILINE)
_PLACE = re.compile(r", (?:page|slide|sheet|chapter|cell|rows?|lines?) \S.*$")
_FILE_LINE = re.compile(r"(?:^|; )file: (?P<path>.+?)(?:; it (?:has changed|cannot be reached)|$)", re.MULTILINE)


def _passages(text: str) -> list["Read"]:
    """The documents a search in the knowledge collections gave passages of."""
    heads = list(_PASSAGE.finditer(text))
    reads: dict[str, Read] = {}
    for at, head in enumerate(heads):
        body = text[head.end():heads[at + 1].start() if at + 1 < len(heads) else len(text)].strip("\n")
        about, _, passage = body.partition("\n")
        named = _FILE_LINE.search(about)
        if not named and not re.match(r"(?:collection|section|text): ", about):
            passage = body
        address = named["path"] if named else unquote(head["target"].partition("#")[0]) if not head["web"] else head["target"]
        kept = reads.setdefault(key_of(address), Read(address, "page" if head["web"] else "file", _PLACE.sub("", head["label"])))
        kept.text = f"{kept.text}\n\n{passage}".strip()[:MAX_TEXT]
    return list(reads.values())


def tool_kind(tool: str, arguments: Any = None) -> str:
    """``search``, ``page``, ``file`` or ``""`` for a tool that neither searches nor reads."""
    from openprogram.runtime.security.taint import is_mcp_tool, mcp_raw_tool_name

    name = str(tool or "").strip()
    mcp = is_mcp_tool(name)
    short = mcp_raw_tool_name(name) if mcp else name
    lowered = short.lower()
    if lowered in SEARCH_TOOLS:
        return "search"
    if lowered in PAGE_TOOLS:
        return "page"
    if mcp:
        held = _arguments(arguments)
        if _MCP_READER.search(short) and re.match(r"(?i)https?://", _first(held, "url", "uri", "link", "urls")):
            return "page"
        return "search" if _MCP_SEARCH.search(short) and _first(held, "query", "q") else ""
    return "file" if lowered in FILE_TOOLS else ""


def target_of(tool: str, arguments: Any) -> str:
    """What the call is about: the query, the address or the path."""
    held = _arguments(arguments)
    kind = tool_kind(tool, held)
    if kind == "search":
        return _first(held, "query", "q", "search_term")
    if kind == "page":
        return _first(held, "url", "Url", "URL", "uri", "link", "urls")
    return _first(held, "file_path", "path", "AbsolutePath", "absolute_path") if kind == "file" else ""


def seen(tool: str, arguments: Any, text: str, *, is_error: bool = False, outside: bool = False,
         provider: bool = False) -> Seen | None:
    """What an ended call saw, or None when it neither searched nor read.

    ``provider`` marks a search the model's provider ran, ``outside`` a call of
    an outside agent, which can name a page it opened without the page's text."""
    kind = tool_kind(tool, arguments)
    if not kind:
        return None
    target, text = target_of(tool, arguments), str(text or "")
    failed = is_error or text.startswith("Error:")
    if kind == "search":
        if failed:
            return Seen(query=target, failed=target or "search")
        if tool == KNOWLEDGE_TOOL:
            passages = _passages(text) if target else []
            return Seen(query=target, found={read.address: read.title for read in passages}, reads=passages) if target else None
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if outside and provider and lines and all(_ADDRESS.fullmatch(line) for line in lines):
            return Seen(query=target, reads=[Read(line, "opened") for line in lines[:20]])
        return Seen(query=target, found=_results(text))
    if kind == "page":
        head = _PAGE_HEAD.search(text)
        if failed:
            pdf = target if _NOT_A_PAGE.search(text) else ""
            return Seen(failed="" if pdf else target or "page", pdf=pdf)
        address = head["url"] if head else target
        if not address:
            return None
        body = text[head.end():] if head else text
        return Seen(reads=[Read(address, "page", (head and head["title"]) or _heading(body), body[:MAX_TEXT])] if body.strip() else [],
                    failed="" if body.strip() else address)
    if failed or not target:
        return Seen(failed=target) if target else None
    path = os.path.expanduser(target)
    # On another machine, reached by SSH, a path is one of that system.
    if not (os.path.isabs(path) or path.startswith("/")):
        return None
    name = _attached(path)
    if not name and _own_file(path):
        return None
    # The numbers ``read`` puts before the lines are not of the file.
    return Seen(reads=[Read(path, "file", name, _LINE_NUMBER.sub("", text)[:MAX_TEXT])])


def cited(citations: Any) -> Seen | None:
    """The pages a provider's search cites for a text block, each with the sentence it stands for."""
    reads = []
    for one in citations if isinstance(citations, list) else []:
        address = str(one.get("url") or "") if isinstance(one, dict) else ""
        if not re.match(r"(?i)https?://", address):
            continue
        excerpt = str(one.get("cited_text") or "")
        reads.append(Read(address, "excerpt", str(one.get("title") or ""), excerpt))
    return Seen(reads=reads) if reads else None


__all__ = ["KINDS", "MAX_TEXT", "Read", "Seen", "addresses", "cited", "key_of", "name_of", "seen", "target_of", "tool_kind"]
