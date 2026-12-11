"""OpenProgram's web search as an MCP server of the gateway's own.

After yetone/magpie ``internal/gateway/search_mcp.go`` (``searchMCP``,
``searchMCPCall``, ``searchMCPSchema``, ``searchCountArg``,
``searchMCPRun``), ``internal/gateway/search_fetch.go`` (``fetchTool``,
``fetchMCPRun``, ``fetchPart``) and ``internal/gateway/searchopts.go``
(``searchArgs``, ``searchScoped``, ``searchScopeSchema``) (MIT License,
Copyright (c) yetone).

The web search OpenProgram gives its models (its saved default backend
first, then every other one that is set up) is also an MCP server, so
Claude Desktop, Cursor and any other agent can mount it as a ``web_search``
tool: streamable HTTP at ``/gateway/mcp/openprogram/web-search``
(``mcp_serve``). ``web_search`` takes the query, how many results (1 to
:data:`MOST`, :data:`DEFAULT_COUNT` when not given; a number in a string is
taken, anything else is as if not given) and the sites to keep to or leave
out, which go into the query as ``site:`` operators, as magpie asks a
searcher that has no such fields; how recent, images and how much of each
page are taken and not used, as OpenProgram's searchers have no such
fields. Its second tool, ``web_fetch``, reads a page it found by its URL,
through OpenProgram's web fetch (from the addresses it may reach), in parts
of ``max_chars`` characters (:data:`FETCH_CHARS` by default, at most
:data:`FETCH_MOST`), ``offset`` naming where the next starts.
"""
from __future__ import annotations

import asyncio
import math
import re
from typing import Any, Optional
from urllib.parse import urlparse

from . import serve as mcp_serve
from .. import own_mcp_port
from .serve import Call, ToolFailed

NAME = "web-search"
SEARCH_TOOL = "web_search"
FETCH_TOOL = "web_fetch"
#: How many results a search that names no count is answered with, and the
#: most one may ask for (magpie ``SearchCountDefault``, ``SearchCountMost``).
DEFAULT_COUNT = 6
MOST = 20
#: web_fetch's part of a page: by default, and at most (magpie
#: ``webFetchChars``, ``webFetchMaxChars``).
FETCH_CHARS = 20000
FETCH_MOST = 100000

DESCRIPTION = ("Search the web for current information: news, releases, documentation, prices, anything "
               "after your training or that you are unsure of. Returns what the pages found say, with their "
               "URLs. Cite the URLs you use.")

_SCOPE = {
    "allowed_domains": {"type": "array", "items": {"type": "string"},
                        "description": "Only return pages from these sites, e.g. [\"docs.python.org\"]"},
    "blocked_domains": {"type": "array", "items": {"type": "string"},
                        "description": "Leave out pages from these sites"},
    "recency_days": {"type": "integer", "minimum": 1, "description": "Only pages from the last this many days"},
    "images": {"type": "boolean", "description": "Search for images instead of pages"},
    "search_context_size": {"type": "string", "enum": ["low", "medium", "high"],
                            "description": "How much of each page to return"},
}


def search_schema(n: int = DEFAULT_COUNT) -> dict[str, Any]:
    """web_search's input (magpie ``searchMCPSchema``)."""
    return {"type": "object", "properties": {
        "query": {"type": "string", "description": "What to search for"},
        "count": {"type": "integer", "minimum": 1, "maximum": MOST, "default": n,
                  "description": f"How many results to return, 1 to {MOST} ({n} when not given)"},
        **_SCOPE}, "required": ["query"]}


def fetch_tool() -> dict[str, Any]:
    """web_fetch as tools/list gives it (magpie ``fetchTool``)."""
    return {
        "name": FETCH_TOOL,
        "title": "Web fetch",
        "description": ("Fetch a web page by its http(s) URL and return its text (an HTML page as Markdown, with "
                        "its links). A long page comes in parts: the answer says the offset to read on from."),
        "inputSchema": {"type": "object", "properties": {
            "url": {"type": "string", "description": "The page's http:// or https:// URL"},
            "max_chars": {"type": "integer",
                          "description": f"At most this many characters (default {FETCH_CHARS}, at most {FETCH_MOST})"},
            "offset": {"type": "integer",
                       "description": "The character to start from, to read on in a long page (default 0)"}},
            "required": ["url"]},
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    }


def count_arg(value: Any) -> Optional[int]:
    """The count a call names: a number, or a number in a string, as a model
    may write it; ``None`` when it names none or something else (magpie
    ``searchCountArg``)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if not isinstance(value, (int, float)) or math.isnan(value) or math.isinf(value):
        return None
    return int(max(min(value, 1e6), -1e6))


def held_count(count: Optional[int]) -> int:
    """The results a search is answered with: the count asked, held to 1
    through :data:`MOST`, else :data:`DEFAULT_COUNT`."""
    if count is None:
        return DEFAULT_COUNT
    return max(1, min(count, MOST))


def _sites(values: Any) -> list[str]:
    """The sites a list names, each as a host (magpie ``sitesOf``): a URL's
    host, lower-cased, at most 20."""
    out: list[str] = []
    for value in values if isinstance(values, list) else []:
        if not isinstance(value, str):
            continue
        site = value.strip().lower()
        if "://" in site:
            site = urlparse(site).hostname or ""
        site = site.strip("/")
        if site and re.fullmatch(r"[a-z0-9.\-_:]+", site) and site not in out:
            out.append(site)
        if len(out) == 20:
            break
    return out


def scoped(query: str, arguments: dict[str, Any]) -> str:
    """The query with the sites to keep to and leave out as ``site:``
    operators (magpie ``searchScoped``)."""
    allowed, blocked = _sites(arguments.get("allowed_domains")), _sites(arguments.get("blocked_domains"))
    if allowed:
        query += " (" + " OR ".join("site:" + site for site in allowed) + ")"
    for site in blocked:
        query += " -site:" + site
    return query


def fetch_part(final: str, title: str, text: str, offset: int, limit: int) -> str:
    """What web_fetch answers: where the page was read from, its title, and
    its text from ``offset``, at most ``limit`` characters, saying where the
    rest starts (magpie ``fetchPart``)."""
    out = f"URL: {final}\n"
    if title:
        out += f"Title: {title}\n"
    out += "\n"
    if offset >= len(text):
        if not text:
            return out + "(the page has no text)"
        return out + f"(the page has {len(text)} characters, none from offset {offset})"
    end = min(offset + limit, len(text))
    out += text[offset:end]
    if end < len(text):
        out += f"\n\n[{len(text) - end} more characters: call {FETCH_TOOL} with offset={end} to read on]"
    return out


def _title(text: str) -> str:
    """A Markdown page's first heading."""
    for line in text.splitlines()[:40]:
        if line.startswith("# "):
            return line[2:].strip()
    return ""


async def search(query: str, count: Optional[int], arguments: dict[str, Any]) -> str:
    """The search's answer, or :class:`ToolFailed` saying why there is none."""
    if not query:
        raise ToolFailed("web_search needs a query")
    if not own_mcp_port.has("web_search"):
        raise ToolFailed("OpenProgram couldn't search the web: its web search isn't loaded in this process")
    try:
        text, _ = await asyncio.to_thread(own_mcp_port.web_search, scoped(query, arguments), held_count(count))
    except LookupError as exc:
        raise ToolFailed(f"OpenProgram couldn't search the web: {exc}") from None
    except Exception as exc:  # noqa: BLE001 - the search's own failure is the call's
        raise ToolFailed(f"OpenProgram couldn't search the web: {type(exc).__name__}: {exc}") from None
    return text


async def fetch(arguments: dict[str, Any]) -> str:
    """web_fetch's answer (magpie ``fetchMCPRun``)."""
    raw = str(arguments.get("url") or "").strip()
    if not raw:
        raise ToolFailed("web_fetch needs a url")
    try:
        parsed = urlparse(raw)
    except ValueError:
        parsed = None
    if parsed is None or parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ToolFailed("web_fetch reads only http:// and https:// URLs, not " + raw)
    offset = count_arg(arguments.get("offset")) or 0
    if offset < 0:
        raise ToolFailed("offset can't be negative")
    limit = count_arg(arguments.get("max_chars")) or 0
    limit = min(limit if limit > 0 else FETCH_CHARS, FETCH_MOST)
    if not own_mcp_port.has("web_fetch"):
        raise ToolFailed("OpenProgram couldn't fetch the page: its web fetch isn't loaded in this process")
    try:
        final, text = await asyncio.to_thread(own_mcp_port.web_fetch, raw)
    except Exception as exc:  # noqa: BLE001 - why the page wasn't read is the call's answer
        raise ToolFailed(f"couldn't fetch {raw}: {exc}") from None
    return fetch_part(final, _title(text), text, offset, limit)


async def handle(call: Call):
    if call.method == "initialize":
        return mcp_serve.initialize(
            call, "openprogram-web-search", "OpenProgram Web Search",
            "web_search searches the web with the search OpenProgram gives its models (Settings → Search). "
            "web_fetch reads a page it found, by its URL."), None
    if call.method == "ping":
        return {}, None
    if call.method == "tools/list":
        return {"tools": [{
            "name": SEARCH_TOOL,
            "title": "Web search",
            "description": DESCRIPTION,
            "inputSchema": search_schema(),
            "annotations": {"readOnlyHint": True, "openWorldHint": True},
        }, fetch_tool()]}, None
    if call.method == "tools/call":
        args = call.arguments
        if call.tool == SEARCH_TOOL:
            return mcp_serve.tool_result(await search(str(args.get("query") or "").strip(),
                                                      count_arg(args.get("count")), args)), None
        if call.tool == FETCH_TOOL:
            return mcp_serve.tool_result(await fetch(args)), None
        return mcp_serve.invalid(f"unknown tool {call.tool}: this server has {SEARCH_TOOL} and {FETCH_TOOL}")
    return mcp_serve.not_found(call.method)


SERVER = mcp_serve.register(mcp_serve.Server(NAME, "OpenProgram's web search", handle, 1 << 20))

__all__ = ["DEFAULT_COUNT", "FETCH_TOOL", "MOST", "NAME", "SEARCH_TOOL", "SERVER", "count_arg", "fetch_part",
           "held_count", "scoped", "search_schema"]
