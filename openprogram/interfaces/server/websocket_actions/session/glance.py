"""What a conversation is about and doing now, for the card a pointer over it shows.

Wire format::

    in:  {"action": "get_session_glance", "session_id": "...", "request_id"?: "..."}
    out: {"type": "session_glance", "data": {"session_id", "request_id", "action",
          "turns": <messages the user sent>,
          "prompt": "<the latest of them>",
          "reply": "<the end of the latest answer, as plain text, or why it failed>",
          "started_at", "completed_at",
          "tool": {"name", "input"} | null,      # the call that runs now
          "steps": {"title", "done", "total", "current"} | null,
          "question": "<what it waits for>"}}

Everything is read from the selected branch as it is stored, which a reply
that is being written is too.
"""
from __future__ import annotations

import json
import re

from openprogram.host import runtime_facts
from openprogram.host.language import tr

from .load import _session_io

PROMPT_CHARS = 240
REPLY_CHARS = 360
TOOL_INPUT_CHARS = 2_000
#: Rows read at a time from the branch's end, looking for the latest prompt and answer.
_TAIL = 12

_ATTACHMENT = re.compile(r"\[attachment: ([^\s(\]]+)[^\]]*\]")
_FENCE = re.compile(r"^\s*```.*$", re.MULTILINE)
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_LINE_MARK = re.compile(r"^\s{0,3}(?:#{1,6}\s+|>\s?)", re.MULTILINE)
_DIRECTIVE = re.compile(r"^::[\w-]+(?:\{.*)?$", re.MULTILINE)
_TABLE_ROW = re.compile(r"^[ \t]*\|(.+)\|[ \t]*$", re.MULTILINE)
_TABLE_RULE = re.compile(r"^[ \t]*\|?[ \t:|-]*-[ \t:|-]*\|[ \t:|-]*$", re.MULTILINE)


def _plain(text: str) -> str:
    """Markdown as the words it shows."""
    text = _LINK.sub(r"\1", _FENCE.sub("", _DIRECTIVE.sub("", _TABLE_RULE.sub("", text))))
    text = _TABLE_ROW.sub(lambda row: " · ".join(cell.strip() for cell in row[1].split("|") if cell.strip()), text)
    text = _LINE_MARK.sub("", text).replace("**", "").replace("`", "")
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def _end_of(text: str, limit: int) -> str:
    """The last lines of ``text`` that fit ``limit``: where an answer says what
    came of it, and where one that is being written is now."""
    if len(text) <= limit:
        return text
    tail = text[-limit:]
    line = tail.find("\n")
    return tail[line + 1:] if 0 <= line < limit // 2 else "…" + tail


def _prompt(text: str) -> str:
    from openprogram.state.authority import unwrap_owner_input
    from openprogram.state.store.session.reading.text_clip import shorten
    from openprogram.state.store.session.session_store.preview import _PASTED_TAG

    words = _PASTED_TAG.sub(" ", unwrap_owner_input(text))
    return shorten(_ATTACHMENT.sub(r"\1", words), PROMPT_CHARS)


def _latest(db, session_id: str, ids: list[str]) -> tuple[dict | None, dict | None]:
    """The branch's latest user message and, when one came after it, the answer."""
    reply = None
    for end in range(len(ids), 0, -_TAIL):
        for row in reversed(db.get_messages_by_id(session_id, ids[max(0, end - _TAIL):end])):
            if row.get("role") == "user":
                return row, reply
            if row.get("role") == "assistant" and reply is None:
                reply = row
    return None, reply


def _tool_input(row: dict) -> str:
    from openprogram.state.store.session.reading.parts import call_of

    args = call_of(row).seen_input
    if not isinstance(args, dict):
        return str(args or "")[:TOOL_INPUT_CHARS]
    # Still JSON after the cut: a client reads the command or path out of it.
    return json.dumps({key: value[:400] if isinstance(value, str) else value for key, value in args.items()
                       if isinstance(value, (str, int, float, bool))}, ensure_ascii=False)[:TOOL_INPUT_CHARS]


def _counted_steps(title: str, steps: list[tuple[str, str]]) -> dict | None:
    if not steps:
        return None
    return {
        "title": title,
        "done": sum(status == "completed" for _, status in steps),
        "total": len(steps),
        "current": next((subject for subject, status in steps if status == "in_progress"), ""),
    }


def _steps(session_id: str, calls: list[dict]) -> dict | None:
    """The open task's progress, or the list an outside agent keeps with ``todo_write``."""
    runtime_facts.load_programs()
    from openprogram.programs.tools.planning.todo import shared as todo
    from openprogram.state.store.session.reading.parts import call_of

    task = next((t for t in reversed(todo.load_tasks(session_id)) if t.get("status") == "open"), None)
    if task is not None:
        kept = todo.counted(todo.steps_of(todo.load(session_id), str(task.get("id"))))
        return _counted_steps(str(task.get("title") or ""),
                              [(str(s.get("subject") or ""), str(s.get("status") or "")) for s in kept])
    for call in reversed(calls):
        if call.get("function") != "todo_write":
            continue
        args = call_of(call).seen_input
        items = args.get("todos") if isinstance(args, dict) else None
        if isinstance(items, list):
            return _counted_steps("", [(str(i.get("content") or i.get("subject") or ""), str(i.get("status") or ""))
                                       for i in items if isinstance(i, dict)])
    return None


def _question(session_id: str, *, execution_id: str | None = None) -> str:
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.waits import DurableWaitStore
    from openprogram.state.store.session.reading.text_clip import shorten

    for wait in DurableWaitStore(default_store()).list_open(session_id=session_id, execution_id=execution_id):
        request = wait.request
        questions = request.get("questions") or [{}]
        first = questions[0] if isinstance(questions[0], dict) else {}
        asked = request.get("prompt") or first.get("question") or first.get("prompt") or request.get("detail")
        if asked:
            return shorten(asked, PROMPT_CHARS)
    return ""


def session_glance(db, session_id: str) -> dict:
    """The card's facts about one conversation."""
    from openprogram.state.messages.failure_text import words_of

    ids = db.get_branch_ids(session_id)
    on_branch = set(ids)
    prompt, reply = _latest(db, session_id, ids)
    calls = [row for row in db.transcript_children(session_id, reply["id"]) if row.get("role") == "tool"] if reply else []
    # Calls made together start together; an older one still marked running was left so.
    newest = max((float(row.get("timestamp") or 0) for row in calls), default=0.0)
    running = next((row for row in reversed(calls) if row.get("status") == "running"
                    and float(row.get("timestamp") or 0) >= newest - 1), None)
    return {
        "turns": sum(node.is_user() for node in db.graph(session_id).messages() if node.id in on_branch),
        "prompt": _prompt(str((prompt or {}).get("content") or "")),
        "reply": _end_of(_plain(tr(*words_of(reply or {}, str((reply or {}).get("content") or "")))), REPLY_CHARS),
        "started_at": (reply or {}).get("started_at"),
        "completed_at": (reply or {}).get("completed_at"),
        "tool": {"name": str(running.get("function") or ""), "input": _tool_input(running)} if running else None,
        "steps": _steps(session_id, calls),
        "question": _question(session_id),
    }


async def handle_get_session_glance(ws, cmd: dict) -> None:
    """Answer with ``session_glance`` of one conversation."""
    from openprogram.interfaces.server.ws_errors import OperationError
    from openprogram.runtime.context.session_database import default_db

    session_id = cmd.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise OperationError("invalid_request", scope="session")
    data = await _session_io(session_glance, default_db(), session_id)
    await ws.send_text(json.dumps({"type": "session_glance", "data": {
        **data, "session_id": session_id, "request_id": cmd.get("request_id"), "action": "get_session_glance",
    }}, ensure_ascii=False, default=str))
