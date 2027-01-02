"""OpenProgram Sessions & Collaboration Bus: sessions and rooms as an MCP server.

After yetone/magpie ``internal/gateway/sessions_mcp.go``
(``sessionsMCPCall``, ``sessionsMCPTools``, ``sessionsSearch``,
``sessionsRead``, ``flexFlag``) and ``internal/sessions/said_text.go``
(``SaidText``, ``SessionText``, ``partText``, ``textNear``, ``textChars``)
(MIT License, Copyright (c) yetone).

Served at ``/gateway/mcp/openprogram/sessions`` (``mcp_serve.py``) and over
stdio via ``python -m openprogram.models.gateway.mcp.serve sessions``.
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import Any

from . import serve as mcp_serve
from .. import own_mcp_port
from .memory import flex_count, flex_flag

NAME = "sessions"
SERVER_NAME = "openprogram-sessions"
TITLE = "OpenProgram Sessions"
SEARCH_TOOL = "search_sessions"
READ_TOOL = "read_session"
LIST_TOOL = "list_sessions"
SEND_MESSAGE_TOOL = "send_message"
SEND_TOOL = "send_to_session"
CREATE_TOOL = "create_session"
MANAGE_TOOL = "manage_session"
STOP_TOOL = "stop_session"
ROOM_MANAGE_TOOL = "room_manage"
BOARD_POST_TOOL = "board_post"
BOARD_READ_TOOL = "board_read"
WORK_ITEM_TOOL = "work_item"
ROOM_TOOLS = (
    ROOM_MANAGE_TOOL,
    BOARD_POST_TOOL,
    BOARD_READ_TOOL,
    WORK_ITEM_TOOL,
)
TOOLS = (
    SEARCH_TOOL,
    READ_TOOL,
    LIST_TOOL,
    SEND_MESSAGE_TOOL,
    SEND_TOOL,
    CREATE_TOOL,
    MANAGE_TOOL,
    STOP_TOOL,
    *ROOM_TOOLS,
)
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
ROOMS_UNREGISTERED_TEXT = "Rooms service not yet registered"


def _send_schema(*, default_wait: bool, require_session_key: bool) -> dict[str, Any]:
    properties: dict[str, Any] = {
        "to": {
            "type": "string",
            "description": (
                "Target session id, SID:HEAD branch, @role, <room>:@<role>, "
                "<machine>:<session_id>, agent:id, or exact title"
            ),
        },
        "session": {
            "type": "string",
            "description": "Alias for `to` (target session id, agent:id, or exact title)",
        },
        "message": {
            "type": "string",
            "description": "Message to deliver (may be empty when notify_when_idle=true)",
        },
        "from_session": {
            "type": "string",
            "default": "",
            "description": "Caller session id or title for attribution, cycle checks, and reply wakeup",
        },
        "bus_token": {
            "type": "string",
            "default": "",
            "description": "Ephemeral turn bus token binding the caller identity",
        },
        "wait_for_reply": {
            "type": "boolean",
            "default": default_wait,
            "description": "Block up to timeout_seconds and return the target's reply inline",
        },
        "wait": {
            "type": "boolean",
            "default": default_wait,
            "description": "Alias for wait_for_reply",
        },
        "notify_when_idle": {
            "type": "boolean",
            "default": False,
            "description": "Receive one wakeup notice with the latest reply when a busy target goes idle",
        },
        "steer": {
            "type": "boolean",
            "default": False,
            "description": "Inject mid-turn if busy on a steerable engine instead of queueing in inbox",
        },
        "timeout_seconds": {
            "type": "number",
            "minimum": 1,
            "maximum": 1800,
            "default": 180.0,
            "description": "Maximum seconds to wait when wait_for_reply/wait is true",
        },
        "cwd": {
            "type": "string",
            "default": "",
            "description": "Caller working directory for external thread auto-binding",
        },
        "external_thread_id": {
            "type": "string",
            "default": "",
            "description": "Caller external harness thread id for external thread auto-binding",
        },
    }
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if require_session_key:
        schema["required"] = ["session", "message"]
    return schema


def tools() -> list[dict[str, Any]]:
    """The tools as ``tools/list`` gives them."""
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
         "description": "Reads a session's conversation or execution_id output as text: the prompts, the replies, and "
                        "the tools called, shortened. With find, it starts a few messages before where those words "
                        "were said; from goes on where the last read ended; full gives each message and tool call "
                        f"whole, where a read otherwise cuts a message at {PART_MAX} characters.",
         "inputSchema": {"type": "object", "properties": {
             "session": {"type": "string", "description": "The session (agent:id, SID, SID:HEAD, or execution_id)"},
             "target": {"type": "string", "description": "Alias for session"},
             "head_id": {"type": "string", "description": "Optional branch head message id"},
             "start_turn": {"type": "integer", "description": "1-based start turn (negative counts from the end)"},
             "end_turn": {"type": "integer", "description": "1-based end turn (0 means last)"},
             "no_tools": {"type": "boolean", "default": False, "description": "Omit tool calls when true"},
             "find": {"type": "string", "description": "Start a few messages before where these words were said"},
             "from": {"type": "integer", "minimum": 0, "description": "Start at this message, as a read before says"},
             "max_chars": {"type": "integer", "minimum": 1000, "maximum": READ_MOST, "default": READ_CHARS},
             "full": {"type": "boolean", "default": False,
                      "description": f"Each message whole, never cut at {PART_MAX} characters"}}},
         "annotations": {"readOnlyHint": True, "openWorldHint": False}},
        {"name": LIST_TOOL, "title": "List sessions",
         "description": "Lists active sessions on this computer (OpenProgram native chats plus Codex, Claude Code, "
                        "Antigravity, Cursor, Gemini CLI, DeepSeek Harness, and Hermes sessions) with harness/model, "
                        "busy/idle state, working directory, and session ids.",
         "inputSchema": {"type": "object", "properties": {
             "agent": {"type": "string", "description": "Filter by harness/agent (openprogram, codex, claude-code, ...)"},
             "harness": {"type": "string", "description": "Alias for agent harness filter"},
             "status": {"type": "string", "enum": ["busy", "idle"], "description": "Filter by live busy/idle state"},
             "query": {"type": "string", "description": "Substring filter against id, title, or working directory"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
             "include_preview": {"type": "boolean", "default": False},
             "sync": {"type": "boolean", "default": False, "description": "Sync external harness apps first"},
             "from_session": {"type": "string", "default": ""},
             "bus_token": {"type": "string", "default": ""}}},
         "annotations": {"readOnlyHint": True, "openWorldHint": False}},
        {"name": SEND_MESSAGE_TOOL, "title": "Send message on the collaboration bus",
         "description": "Sends a message across the Unified Agent Bus to any OpenProgram or external harness session, "
                        "branch (SID:HEAD), room role (@role or room:@role), or paired computer (machine:session). "
                        "Defaults to asynchronous delivery (wait_for_reply=false) with automatic reply wakeup.",
         "inputSchema": _send_schema(default_wait=False, require_session_key=False),
         "annotations": {"readOnlyHint": False, "openWorldHint": True}},
        {"name": SEND_TOOL, "title": "Send message to session",
         "description": "Sends a prompt/message to another OpenProgram or external harness session (resuming its real "
                        "thread) and returns its reply (wait=true) or queues/starts it asynchronously (wait=false). "
                        "Alias for send_message with wait=true by default.",
         "inputSchema": _send_schema(default_wait=True, require_session_key=True),
         "annotations": {"readOnlyHint": False, "openWorldHint": True}},
        {"name": CREATE_TOOL, "title": "Create session",
         "description": "Creates a new OpenProgram session bound to any installed harness (openprogram, codex, "
                        "claude-code, antigravity, cursor, gemini-cli, deepseek-harness, hermes) and optional prompt.",
         "inputSchema": {"type": "object", "properties": {
             "title": {"type": "string"},
             "harness": {"type": "string", "description": "Execution harness id"},
             "model": {"type": "string"},
             "working_dir": {"type": "string"},
             "agent_id": {"type": "string"},
             "permission_mode": {"type": "string"},
             "prompt": {"type": "string", "description": "Optional opening prompt to run immediately"},
             "wait": {"type": "boolean", "default": True},
             "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 1800, "default": 180.0},
             "from_session": {"type": "string", "default": ""},
             "bus_token": {"type": "string", "default": ""},
             "cwd": {"type": "string", "default": ""},
             "external_thread_id": {"type": "string", "default": ""}}},
         "annotations": {"readOnlyHint": False, "openWorldHint": True}},
        {"name": MANAGE_TOOL, "title": "Manage session or harnesses",
         "description": "Inspect installed harnesses ('harnesses'), inspect one session ('inspect'), update a "
                        "session's title/harness/model/workdir/permission/archive state ('update'), or sync external "
                        "apps ('sync').",
         "inputSchema": {"type": "object", "properties": {
             "action": {"type": "string", "enum": ["harnesses", "inspect", "update", "sync"]},
             "session": {"type": "string"},
             "title": {"type": "string"},
             "harness": {"type": "string"},
             "model": {"type": "string"},
             "working_dir": {"type": "string"},
             "agent_id": {"type": "string"},
             "permission_mode": {"type": "string"},
             "archived": {"type": "boolean"},
             "refresh": {"type": "boolean", "default": False},
             "from_session": {"type": "string", "default": ""},
             "bus_token": {"type": "string", "default": ""},
             "cwd": {"type": "string", "default": ""},
             "external_thread_id": {"type": "string", "default": ""}},
             "required": ["action"]},
         "annotations": {"readOnlyHint": False, "openWorldHint": False}},
        {"name": STOP_TOOL, "title": "Stop or archive session",
         "description": "Cancels running work in a target session, and optionally archives it.",
         "inputSchema": {"type": "object", "properties": {
             "session": {"type": "string"},
             "archive": {"type": "boolean", "default": False},
             "reason": {"type": "string"},
             "from_session": {"type": "string", "default": ""},
             "bus_token": {"type": "string", "default": ""},
             "cwd": {"type": "string", "default": ""},
             "external_thread_id": {"type": "string", "default": ""}},
             "required": ["session"]},
         "annotations": {"destructiveHint": True, "openWorldHint": False}},
        {"name": ROOM_MANAGE_TOOL, "title": "Manage multi-agent collaboration room",
         "description": "Create, list, inspect, spawn members into, attach existing sessions to, or close a "
                        "multi-agent collaboration room across OpenProgram and external harnesses.",
         "inputSchema": {"type": "object", "properties": {
             "action": {"type": "string", "description": "Room action (create, list, inspect, spawn, attach, detach, close)"},
             "room": {"type": "string", "description": "Room id or name"},
             "title": {"type": "string"},
             "role": {"type": "string", "description": "Member role name (addressed as @role)"},
             "session": {"type": "string", "description": "Session id to attach or detach"},
             "harness": {"type": "string"},
             "model": {"type": "string"},
             "working_dir": {"type": "string"},
             "isolation": {"type": "string"},
             "prompt": {"type": "string"},
             "from_session": {"type": "string", "default": ""},
             "bus_token": {"type": "string", "default": ""},
             "cwd": {"type": "string", "default": ""},
             "external_thread_id": {"type": "string", "default": ""}},
             "required": ["action"]},
         "annotations": {"readOnlyHint": False, "openWorldHint": False}},
        {"name": BOARD_POST_TOOL, "title": "Post to shared room message board",
         "description": "Posts a message to a collaboration room's shared message board and wakes @mentioned role "
                        "members via the Unified Agent Bus.",
         "inputSchema": {"type": "object", "properties": {
             "text": {"type": "string", "description": "Message body (supports @role and @all mentions)"},
             "message": {"type": "string", "description": "Alias for text"},
             "room": {"type": "string", "description": "Target room id or name"},
             "channel": {"type": "string", "default": "main"},
             "from_session": {"type": "string", "default": ""},
             "bus_token": {"type": "string", "default": ""},
             "cwd": {"type": "string", "default": ""},
             "external_thread_id": {"type": "string", "default": ""}}},
         "annotations": {"readOnlyHint": False, "openWorldHint": False}},
        {"name": BOARD_READ_TOOL, "title": "Read shared room message board",
         "description": "Reads messages (or roster status) from a collaboration room's shared message board, oldest first.",
         "inputSchema": {"type": "object", "properties": {
             "room": {"type": "string", "description": "Room id or name"},
             "channel": {"type": "string", "default": "main"},
             "since": {"type": "integer", "minimum": 0, "description": "Return messages strictly after this seq"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
             "seqs": {"type": "array", "items": {"type": "integer"}},
             "status": {"type": "boolean", "default": False, "description": "Return room roster status instead of messages"},
             "from_session": {"type": "string", "default": ""},
             "bus_token": {"type": "string", "default": ""},
             "cwd": {"type": "string", "default": ""},
             "external_thread_id": {"type": "string", "default": ""}}},
         "annotations": {"readOnlyHint": True, "openWorldHint": False}},
        {"name": WORK_ITEM_TOOL, "title": "Manage room work board items",
         "description": "Create, list, claim, hand off, update, or complete structured work items on a project/room work board.",
         "inputSchema": {"type": "object", "properties": {
             "action": {"type": "string", "description": "Work item action (create, list, claim, handoff, complete, update, status)"},
             "room": {"type": "string"},
             "item_id": {"type": "string"},
             "title": {"type": "string"},
             "description": {"type": "string"},
             "assignee": {"type": "string"},
             "to_role": {"type": "string"},
             "status": {"type": "string"},
             "depends_on": {"type": "array", "items": {"type": "string"}},
             "note": {"type": "string"},
             "from_session": {"type": "string", "default": ""},
             "bus_token": {"type": "string", "default": ""},
             "cwd": {"type": "string", "default": ""},
             "external_thread_id": {"type": "string", "default": ""}},
             "required": ["action"]},
         "annotations": {"readOnlyHint": False, "openWorldHint": False}},
    ]


def _store():
    from openprogram.state.store.current import current_store
    return current_store()


_DEFAULT_STORE = _store


def agent_of(row: dict[str, Any]) -> str:
    """The agent/harness a session runs on: active harness else imported agent else OpenProgram."""
    harness = row.get("harness")
    if harness:
        return str(harness).replace("_", "-")
    provider = str(row.get("provider_override") or "")
    if provider.endswith("-harness"):
        return provider.removesuffix("-harness")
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
    pending = store.unindexed_count()
    unsearched = f"\nNot searched yet, because they are still being indexed: {pending} session(s)." if pending else ""
    if not sessions:
        return f"No session says {said}." + unsearched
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
    return "\n".join(lines) + unsearched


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
    named = str(args.get("session") or args.get("target") or "").strip()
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


INSTRUCTIONS = (
    "List, search, read, create, configure, stop, collaborate in rooms, and exchange messages with sessions on "
    "this computer — across OpenProgram's own chats and Codex, Claude Code, Antigravity, Cursor, Gemini CLI, "
    "DeepSeek Harness, and Hermes."
)


def _list_fallback(args: dict[str, Any]) -> str:
    want = str(args.get("agent") or args.get("harness") or "").strip().lower().replace("_", "-")
    query = str(args.get("query") or "").strip().casefold()
    limit = min(max(flex_count(args.get("limit")) or 20, 1), 100)
    rows = _store().list_sessions(limit=200) or []
    lines = []
    for row in rows:
        ag = agent_of(row)
        if want and ag != want:
            continue
        sid = str(row.get("id") or "")
        title = _cut(str(row.get("title") or "(untitled)"), 120)
        where = str(row.get("work_dir") or "")
        if query and not any(query in p.casefold() for p in (sid, title, where) if p):
            continue
        lines.append(f"- {ag}:{sid}  {title}" + (f"  dir={where}" if where else ""))
        if len(lines) >= limit:
            break
    if not lines:
        return "(no matching sessions)"
    return "\n".join([f"{len(lines)} session(s):", *lines])


async def _run_sync(fn, *args, **kwargs):
    return await asyncio.to_thread(fn, *args, **kwargs)


def _caller_fields(call: mcp_serve.Call, args: dict[str, Any]) -> dict[str, Any]:
    bus_token = str(args.get("bus_token") or "").strip() or call.bus_token
    from_session = str(args.get("from_session") or "").strip() or call.caller_session_id
    return {
        "bus_token": bus_token,
        "from_session": from_session,
        "external_agent": call.agent or "external-agent",
        "external_thread_id": str(args.get("external_thread_id") or "").strip(),
        "cwd": str(args.get("cwd") or "").strip(),
        "local": bool(call.local),
    }


def _resolve_wait_flag(args: dict[str, Any], *, default: bool) -> bool:
    if "wait_for_reply" in args and args["wait_for_reply"] is not None:
        return flex_flag(args["wait_for_reply"])
    if "wait" in args and args["wait"] is not None:
        return flex_flag(args["wait"])
    return default


def _resolve_timeout(args: dict[str, Any], *, default: float = 180.0) -> float:
    raw = args.get("timeout_seconds")
    if raw is None:
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return max(1.0, min(val, 1800.0))


async def handle(call: mcp_serve.Call) -> mcp_serve.Result:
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
    args = call.arguments
    caller_kw = _caller_fields(call, args)

    if call.tool == SEARCH_TOOL:
        return mcp_serve.tool_result(search(args)), None

    if call.tool == READ_TOOL:
        use_magpie_reader = (
            _store is not _DEFAULT_STORE
            or any(k in args for k in ("from", "full"))
            or not own_mcp_port.has("session_read")
        )
        if use_magpie_reader:
            return mcp_serve.tool_result(read(args)), None
        try:
            text = await _run_sync(
                own_mcp_port.session_read,
                session=str(args.get("session") or args.get("target") or ""),
                head_id=str(args.get("head_id") or ""),
                start_turn=int(args.get("start_turn") or 0),
                end_turn=int(args.get("end_turn") or 0),
                no_tools=flex_flag(args.get("no_tools")),
                find=str(args.get("find") or ""),
                max_chars=min(max(flex_count(args.get("max_chars")) or READ_CHARS, 1000), READ_MOST),
                **caller_kw,
            )
        except ValueError as exc:
            raise mcp_serve.ToolFailed(str(exc)) from None
        return mcp_serve.tool_result(text), None

    if call.tool == LIST_TOOL:
        if own_mcp_port.has("sessions_list"):
            text = await _run_sync(
                own_mcp_port.sessions_list,
                agent=str(args.get("agent") or args.get("harness") or ""),
                status=str(args.get("status") or ""),
                query=str(args.get("query") or ""),
                limit=flex_count(args.get("limit")) or 20,
                include_preview=flex_flag(args.get("include_preview")),
                sync=flex_flag(args.get("sync")),
                **caller_kw,
            )
            return mcp_serve.tool_result(text), None
        return mcp_serve.tool_result(_list_fallback(args)), None

    if call.tool in (SEND_MESSAGE_TOOL, SEND_TOOL):
        if not own_mcp_port.has("session_send"):
            raise mcp_serve.ToolFailed("OpenProgram session bridge isn't loaded in this process")
        default_wait = call.tool == SEND_TOOL
        target = str(args.get("to") or args.get("session") or "").strip()
        wait_for_reply = _resolve_wait_flag(args, default=default_wait)
        try:
            text = await _run_sync(
                own_mcp_port.session_send,
                session=target,
                to=target,
                message=str(args.get("message") or ""),
                sender_label=call.agent or "external-agent",
                wait=wait_for_reply,
                wait_for_reply=wait_for_reply,
                notify_when_idle=flex_flag(args.get("notify_when_idle")),
                timeout_seconds=_resolve_timeout(args, default=300.0 if default_wait else 180.0),
                steer=flex_flag(args.get("steer")),
                **caller_kw,
            )
        except ValueError as exc:
            raise mcp_serve.ToolFailed(str(exc)) from None
        return mcp_serve.tool_result(text), None

    if call.tool == CREATE_TOOL:
        if not own_mcp_port.has("session_create"):
            raise mcp_serve.ToolFailed("OpenProgram session bridge isn't loaded in this process")
        try:
            text = await _run_sync(
                own_mcp_port.session_create,
                title=str(args.get("title") or ""),
                harness=str(args.get("harness") or ""),
                model=str(args.get("model") or ""),
                working_dir=str(args.get("working_dir") or ""),
                agent_id=str(args.get("agent_id") or ""),
                permission_mode=str(args.get("permission_mode") or ""),
                prompt=str(args.get("prompt") or ""),
                sender_label=call.agent or "external-agent",
                wait=_resolve_wait_flag(args, default=True),
                timeout_seconds=_resolve_timeout(args, default=180.0),
                **caller_kw,
            )
        except ValueError as exc:
            raise mcp_serve.ToolFailed(str(exc)) from None
        return mcp_serve.tool_result(text), None

    if call.tool == MANAGE_TOOL:
        if not own_mcp_port.has("session_manage"):
            raise mcp_serve.ToolFailed("OpenProgram session bridge isn't loaded in this process")
        try:
            text = await _run_sync(
                own_mcp_port.session_manage,
                action=str(args.get("action") or ""),
                session=str(args.get("session") or ""),
                title=str(args.get("title") or ""),
                harness=str(args.get("harness") or ""),
                model=str(args.get("model") or ""),
                working_dir=str(args.get("working_dir") or ""),
                agent_id=str(args.get("agent_id") or ""),
                permission_mode=str(args.get("permission_mode") or ""),
                archived=args.get("archived") if isinstance(args.get("archived"), bool) else None,
                refresh=flex_flag(args.get("refresh")),
                **caller_kw,
            )
        except ValueError as exc:
            raise mcp_serve.ToolFailed(str(exc)) from None
        return mcp_serve.tool_result(text), None

    if call.tool == STOP_TOOL:
        if not own_mcp_port.has("session_stop"):
            raise mcp_serve.ToolFailed("OpenProgram session bridge isn't loaded in this process")
        try:
            text = await _run_sync(
                own_mcp_port.session_stop,
                session=str(args.get("session") or ""),
                archive=flex_flag(args.get("archive")),
                reason=str(args.get("reason") or ""),
                **caller_kw,
            )
        except ValueError as exc:
            raise mcp_serve.ToolFailed(str(exc)) from None
        return mcp_serve.tool_result(text), None

    if call.tool in ROOM_TOOLS:
        if not own_mcp_port.has(call.tool):
            return mcp_serve.tool_result(ROOMS_UNREGISTERED_TEXT, False), None
        port_fn = getattr(own_mcp_port, call.tool)
        forward_args = {
            k: v
            for k, v in args.items()
            if k not in ("bus_token", "from_session", "external_thread_id", "cwd")
        }
        try:
            text = await _run_sync(port_fn, **forward_args, **caller_kw)
        except LookupError:
            return mcp_serve.tool_result(ROOMS_UNREGISTERED_TEXT, False), None
        except ValueError as exc:
            raise mcp_serve.ToolFailed(str(exc)) from None
        return mcp_serve.tool_result(text), None

    return mcp_serve.invalid(f"unknown tool {call.tool}")


SERVER = mcp_serve.register(mcp_serve.Server(NAME, "OpenProgram's sessions", handle))

__all__ = [
    "BOARD_POST_TOOL", "BOARD_READ_TOOL", "CREATE_TOOL", "LIST_TOOL",
    "MANAGE_TOOL", "NAME", "READ_TOOL", "ROOMS_UNREGISTERED_TEXT",
    "ROOM_MANAGE_TOOL", "ROOM_TOOLS", "SEARCH_TOOL", "SEND_MESSAGE_TOOL",
    "SEND_TOOL", "SERVER", "STOP_TOOL", "TOOLS", "WORK_ITEM_TOOL",
    "agent_of", "handle", "read", "search", "tools",
]
