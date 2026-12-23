"""How a search the provider ran itself, and the sources of a text, are kept in a reply.

Read by name (duck typing), so it works with either pydantic blocks or their
dict dumps and needs nothing from the models package.
"""
from __future__ import annotations

import json
from typing import Any

LOCAL_TOOL_NAME = "web_search"


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def server_tool_name(block: Any) -> str:
    # The client shows every provider search as the web_search tool.
    return LOCAL_TOOL_NAME if not _get(block, "name") else str(_get(block, "name"))


def server_tool_query(block: Any) -> str:
    payload = _get(block, "input") or {}
    query = payload.get("query") if isinstance(payload, dict) else None
    return query if isinstance(query, str) else ""


def server_tool_input(block: Any) -> str:
    """JSON ``{"query": ...}`` the tool card shows as the call's input."""
    return json.dumps({"query": server_tool_query(block)}, ensure_ascii=False)


def server_tool_result(block: Any) -> str:
    """One ``title — url`` line per reported source, or ``completed``."""
    lines = []
    for item in _get(block, "results") or []:
        url = _get(item, "url") or ""
        title = _get(item, "title") or ""
        if not url and not title:
            continue
        lines.append(f"{title} — {url}" if title else str(url))
    return "\n".join(lines) if lines else "completed"


def server_tool_failed(block: Any) -> bool:
    return _get(block, "status") == "failed"


def server_tool_card(block: Any) -> dict:
    """The persisted ordered block for one provider search."""
    return {
        "type": "tool",
        "tool": server_tool_name(block),
        "tool_call_id": str(_get(block, "id") or ""),
        "provider_executed": True,
        "input": server_tool_input(block),
        "result": server_tool_result(block),
        "is_error": server_tool_failed(block),
    }


def text_citations(block: Any) -> list[dict]:
    """``citations`` of a text block as ``[{url, title, start, end}]``."""
    out = []
    for item in _get(block, "citations") or []:
        url = _get(item, "url")
        if not url:
            continue
        out.append({
            "url": url,
            "title": _get(item, "title") or "",
            "start": _get(item, "start"),
            "end": _get(item, "end"),
        })
    return out


__all__ = ["LOCAL_TOOL_NAME", "server_tool_card", "server_tool_failed", "server_tool_input", "server_tool_name",
           "server_tool_query", "server_tool_result", "text_citations"]
