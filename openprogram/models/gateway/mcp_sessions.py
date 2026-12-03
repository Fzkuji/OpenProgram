"""OpenProgram Sessions: what was said in every session, as an MCP server.

After yetone/magpie ``internal/gateway/sessions_mcp.go``
(``sessionsMCPCall``, ``sessionsMCPTools``, ``sessionsSearch``,
``sessionsRead``, ``flexFlag``) and ``internal/sessions/said_text.go``
(``SaidText``, ``SessionText``, ``partText``, ``textNear``, ``textChars``)
(MIT License, Copyright (c) yetone).

Served at ``/gateway/mcp/openprogram/sessions`` (``mcp_serve.py``):
``search_sessions`` and ``read_session``, so an agent finds what was said
in any session on this computer, its own or another agent's, and reads it.
The sessions are OpenProgram's session store (``state/store/session``):
its own chats and the outside agents' sessions it imports (Claude Code,
Codex and the others ``external_import`` reads, as Settings imports them).
A session is named ``<agent>:<id>``: the agent an imported session came
from, ``openprogram`` for OpenProgram's own. What was said is the user's
other conversations, so only an agent on this computer reads it.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Optional

from . import mcp_serve
from .mcp_memory import flex_count, flex_flag

NAME = "sessions"
SERVER_NAME = "openprogram-sessions"
TITLE = "OpenProgram Sessions"
SEARCH_TOOL = "search_sessions"
READ_TOOL = "read_session"
TOOLS = (SEARCH_TOOL, READ_TOOL)
#: How much of a session a read gives when not told, and the most it gives
#: (magpie ``TextReadChars``, ``TextReadMost``).
READ_CHARS = 20_000
READ_MOST = 100_000
#: Where a message is cut unless read whole, what is shown of a tool's call
#: or answer, and how many messages before the found one a read starts.
PART_MAX = 8000
TOOL_CHARS = 400
LEAD = 3
#: The agent OpenProgram's own sessions are named by.
OWN = "openprogram"


def tools() -> list[dict[str, Any]]:
    """The tools as ``tools/list`` gives them (magpie ``sessionsMCPTools``)."""
    return [
        {"name": SEARCH_TOOL, "title": "Search sessions",
         "description": "Searches what was said (the user's prompts and the agents' replies) in the sessions on this "
                        "computer: OpenProgram's own and those of the coding agents it imports (Claude Code, Codex "
                        "and the others). Use it to find an earlier conversation, a decision or a fix from another "
                        "session or another agent. The newest sessions come first. Read one with " + READ_TOOL + ".",
         "inputSchema": {"type": "object", "properties": {
             "query": {"type": "string", "description": "The words to find, as they were said"},
             "agent": {"type": "string", "description": "Only this agent's sessions (openprogram, claude-code, "
                                                        "codex, …)"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}},
             "required": ["query"]},
         "annotations": {"readOnlyHint": True, "openWorldHint": False}},
        {"name": READ_TOOL, "title": "Read session",
         "description": "Reads a session's conversation as text: the prompts, the replies, and the tools called, "
                        "shortened. With find, it starts a few messages before where those words were said; from "
                        "goes on where the last read ended; full gives each message and tool call whole, where a "
                        f"read otherwise cuts a message at {PART_MAX} characters.",
         "inputSchema": {"type": "object", "properties": {
             "session": {"type": "string", "description": "The session, as " + SEARCH_TOOL + " names it (agent:id)"},
             "find": {"type": "string", "description": "Start a few messages before where these words were said"},
             "from": {"type": "integer", "minimum": 0, "description": "Start at this message, as a read before says"},
             "max_chars": {"type": "integer", "minimum": 1000, "maximum": READ_MOST, "default": READ_CHARS},
             "full": {"type": "boolean", "default": False,
                      "description": f"Each message whole, never cut at {PART_MAX} characters"}},
             "required": ["session"]},
         "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    ]


def _store():
    from openprogram.state.store.current import current_store
    return current_store()


def agent_of(row: dict[str, Any]) -> str:
    """The agent a session is of: the one it was imported from, else OpenProgram."""
    imported = row.get("imported_from")
    if isinstance(imported, dict) and imported.get("agent"):
        return str(imported["agent"]).replace("_", "-")
    return OWN


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _flat(text: str) -> str:
    return " ".join((text or "").split())


def _cut(text: str, most: int) -> str:
    text = _flat(text)
    return text if len(text) <= most else text[:most - 1].rstrip() + "…"


def _stamp(value: Any) -> str:
    try:
        return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def search(args: dict[str, Any]) -> str:
    """``search_sessions`` (magpie ``sessionsSearch``, ``SaidText``)."""
    query = " ".join(str(args.get("query") or "").split())
    if not query:
        raise mcp_serve.ToolFailed("query is empty: say the words to find")
    if not re.search(r"\w", query):
        raise mcp_serve.ToolFailed("the query has no words to find (letters or digits)")
    limit = min(max(flex_count(args.get("limit")), 0), 50) or 10
    want = str(args.get("agent") or "").strip().lower().replace("_", "-")
    store = _store()
    found = store.search_messages(re.escape(query), limit=max(limit * 20, 200))
    sessions: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    cut = False
    for hit in found:
        sid = str(hit.get("session_id") or "")
        if not sid or sid in sessions:
            continue
        row = store.get_session(sid) or {"id": sid}
        if want and agent_of(row) != want:
            continue
        if len(sessions) == limit:
            cut = True
            break
        sessions[sid] = (row, hit)
    said = json_quote(query)
    if not sessions:
        return f"No session says {said}."
    lines = [f"1 session says {said}:" if len(sessions) == 1
             else f"{len(sessions)} sessions say {said}, the newest first:"]
    for i, (sid, (row, hit)) in enumerate(sessions.items(), 1):
        lines.append("")
        title = _cut(str(row.get("title") or ""), 120)
        lines.append(f"{i}. {agent_of(row)}:{sid}" + (f" · {title}" if title else ""))
        where = str(row.get("work_dir") or "")
        when = _stamp(hit.get("timestamp") or row.get("updated_at"))
        lines.append("   " + " · ".join(x for x in (where, when) if x))
        text = _flat(_text(hit))
        at = text.lower().find(query.lower())
        if at < 0:
            lines.append(f"   {hit.get('role') or 'message'}: {_cut(text, 500)}")
        else:
            before = text[max(0, at - 200):at]
            after = text[at + len(query):at + len(query) + 300]
            lines.append(f"   {hit.get('role') or 'message'}: {before}[{text[at:at + len(query)]}]{after}")
    if cut:
        lines.append("\nThere may be more: ask for a higher limit, or more words.")
    lines.append("\nRead one with " + READ_TOOL + "(session, find).")
    return "\n".join(lines)


def json_quote(text: str) -> str:
    import json
    return json.dumps(text, ensure_ascii=False)


def _parts(store: Any, sid: str) -> list[tuple[str, str, str]]:
    """The session's messages in order, each ``(kind, role or tool, text)``:
    the conversation's turns with the tools each called after it."""
    branch = store.get_branch(sid) or []
    calls: dict[str, list[dict[str, Any]]] = {}
    for message in store.get_messages(sid) or []:
        if message.get("role") == "tool" and message.get("caller"):
            calls.setdefault(str(message["caller"]), []).append(message)
    out = []
    for message in branch:
        if message.get("display") in ("root", "runtime"):
            continue
        role = "user" if message.get("role") == "user" else "assistant"
        out.append(("text", role, _text(message)))
        for call in calls.get(str(message.get("id") or ""), []):
            out.append(("tool_use", str(call.get("function") or call.get("name") or "a tool"),
                        str(call.get("input") or call.get("arguments") or "")))
            out.append(("tool_result", "", _text(call) or str(call.get("output") or "")))
    return out


def _part_text(n: int, part: tuple[str, str, str], whole: bool) -> tuple[str, int]:
    """One part as a read shows it, and how much of it was cut (magpie ``partText``)."""
    kind, who, text = part
    text = (text or "").strip()
    cut = 0
    if kind == "text":
        if not text:
            return "", 0
        if not whole and len(text) > PART_MAX:
            cut, text = len(text) - PART_MAX, text[:PART_MAX]
        return f"\n[{n}] {who}:\n{text}\n", cut
    if kind == "tool_use":
        return (f"\n[{n}] assistant called {who}:\n{text}\n" if whole
                else f"\n[{n}] assistant called {who}: {_cut(text, TOOL_CHARS)}\n"), 0
    return (f"[{n}] tool answered:\n{text}\n" if whole else f"[{n}] tool answered: {_cut(text, TOOL_CHARS)}\n"), 0


def read(args: dict[str, Any]) -> str:
    """``read_session`` (magpie ``sessionsRead``, ``SessionText``)."""
    named = str(args.get("session") or "").strip()
    agent, sep, sid = named.partition(":")
    if not sep:
        agent, sid = "", named
    if not sid:
        raise mcp_serve.ToolFailed("session is agent:id, as " + SEARCH_TOOL + " names it")
    store = _store()
    row = store.get_session(sid)
    if row is None or agent and agent_of(row) != agent.replace("_", "-"):
        raise mcp_serve.ToolFailed(f"no session {named}")
    whole = flex_flag(args.get("full"))
    most = min(max(flex_count(args.get("max_chars")) or READ_CHARS, 1000), READ_MOST)
    parts = _parts(store, sid)
    start = max(flex_count(args.get("from")), 0)
    find = " ".join(str(args.get("find") or "").split()).lower()
    if find and start == 0:
        for n, (kind, _who, text) in enumerate(parts):
            if kind == "text" and find in _flat(text).lower():
                start = max(0, n - LEAD)
                break
    head = f"{agent_of(row)}:{sid}"
    title = _cut(str(row.get("title") or ""), 200)
    lines = [head + (f" · {title}" if title else "")]
    span = " to ".join(x for x in (_stamp(row.get("created_at")), _stamp(row.get("updated_at"))) if x)
    where = str(row.get("work_dir") or "")
    if where or span:
        lines.append(" · ".join(x for x in (where, span) if x))
    if start > 0:
        lines.append(f"(messages before {start} left out)")
    out = "\n".join(lines) + "\n"
    again = ", full=true" if whole else ""
    end = start
    for n in range(start, len(parts)):
        text, cut = _part_text(n, parts[n], whole)
        if not text:
            end = n + 1
            continue
        if cut:
            text += f"(cut: {cut} more characters of this message; {READ_TOOL} with from={n}, full=true)\n"
        if len(out) + len(text) > most and end > start:
            return out + f"\n(more: {READ_TOOL} with from={n}{again})"
        out += text
        end = n + 1
    if len(parts) == 0:
        out += "(no messages)"
    return out


INSTRUCTIONS = ("What was said in the sessions on this computer: OpenProgram's own and the coding agents' it imports. "
                "Search it for an earlier conversation, decision or fix, in this agent or another, and read the "
                "session it is in.")


def handle(call: mcp_serve.Call) -> mcp_serve.Result:
    """One request (magpie ``sessionsMCPCall``)."""
    if call.method == "initialize":
        return mcp_serve.initialize(call, SERVER_NAME, TITLE, INSTRUCTIONS), None
    if call.method == "ping":
        return {}, None
    if call.method == "tools/list":
        return {"tools": tools()}, None
    if call.method != "tools/call":
        return mcp_serve.not_found(call.method)
    if not call.local:
        # what was said in this computer's sessions: only its own agents read it
        return mcp_serve.tool_result("OpenProgram's sessions MCP server answers the agents on this computer alone",
                                     True), None
    if call.tool == SEARCH_TOOL:
        return mcp_serve.tool_result(search(call.arguments)), None
    if call.tool == READ_TOOL:
        return mcp_serve.tool_result(read(call.arguments)), None
    return mcp_serve.invalid(f"unknown tool {call.tool}: this server has {SEARCH_TOOL} and {READ_TOOL}")


SERVER = mcp_serve.register(mcp_serve.Server(NAME, "OpenProgram's sessions", handle))

__all__ = ["NAME", "SERVER", "TOOLS", "agent_of", "handle", "read", "search", "tools"]
