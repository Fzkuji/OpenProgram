"""What a conversation is about and doing now, for the card a pointer over it shows.

Wire format::

    in:  {"action": "get_session_glance", "session_id": "...", "request_id"?: "..."}
    out: {"type": "session_glance", "data": {"session_id", "request_id", "action",
          "turns": <messages the user sent>,
          "prompt": "<the latest of them>",
          "reply": "<the end of the latest answer, as plain text, or why it failed>",
          "started_at", "completed_at",
          "now": <blocks as the transcript has them, inputs and text cut> | null,
          "steps": {"title", "done", "total", "current"} | null,
          "question": "<what it waits for>"}}

Everything is read from the selected branch as it is stored, which a reply
that is being written is too. ``now`` is null unless one is: then its calls
that are not over and its last block, from which a client says what the reply
is doing (``components/chat/messages/execution/doing.ts``).
"""
from __future__ import annotations

import json
import re
from itertools import zip_longest
from typing import Any

from openprogram.host import runtime_facts
from openprogram.host._platform.language import read, tr
from openprogram.state.messages.call_state import OPEN

from .load import _session_io

PROMPT_CHARS = 240
REPLY_CHARS = 360
TOOL_INPUT_CHARS = 2_000
NOW_TEXT_CHARS = 80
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
            # A notice of the runtime's own (a background command ended) is nobody's message.
            if row.get("role") == "user" and row.get("display") != "runtime":
                return row, reply
            if row.get("role") == "assistant" and reply is None:
                reply = row
    return None, reply


def _tool_input(sent: Any) -> str:
    from openprogram.state.store.session.reading.parts import arguments_of, input_text

    args = arguments_of(sent)
    if not args:
        return input_text(sent)[:TOOL_INPUT_CHARS]
    # Still JSON after the cut: a client reads the command or path out of it.
    return json.dumps({key: value[:400] if isinstance(value, str) else value for key, value in args.items()
                       if isinstance(value, (str, int, float, bool))}, ensure_ascii=False)[:TOOL_INPUT_CHARS]


def _now(reply: dict | None) -> list[dict] | None:
    """The calls of a reply that are not over and its last block, while it is being written."""
    from openprogram.interfaces.server.transcript.blocks import project_blocks
    from openprogram.interfaces.server.transcript.status import is_open_status
    from openprogram.state.store.session.reading.parts import blocks_of, call_states_of

    if reply is None or not is_open_status(reply.get("status")):
        return None
    stated = zip_longest(blocks_of(reply), call_states_of(reply))
    drawn, _, _ = project_blocks(str(reply["id"]), [{**block, **(state or {})} for block, state in stated if block])
    return [{**{key: block[key] for key in ("type", "tool", "state", "reason", "note") if key in block},
             **({"input": _tool_input(block["input"])} if block["type"] == "tool"
                else {"text": str(block.get("text") or "")[:NOW_TEXT_CHARS]})}
            for at, block in enumerate(drawn, 1) if at == len(drawn) or block.get("state") in OPEN]


def _counted_steps(title: str, steps: list[tuple[str, str]]) -> dict | None:
    if not steps:
        return None
    return {
        "title": title,
        "done": sum(status == "completed" for _, status in steps),
        "total": len(steps),
        "current": next((subject for subject, status in steps if status == "in_progress"), ""),
    }


def _steps(session_id: str, reply: dict | None) -> dict | None:
    """The open task's progress, or the list an outside agent keeps with ``todo_write``."""
    runtime_facts.load_programs()
    from openprogram.programs.tools.planning.todo import shared as todo
    from openprogram.state.store.session.reading.parts import arguments_of, calls_of

    task = next((t for t in reversed(todo.load_tasks(session_id)) if t.get("status") == "open"), None)
    if task is not None:
        kept = todo.counted(todo.steps_of(todo.load(session_id), str(task.get("id"))))
        return _counted_steps(str(task.get("title") or ""),
                              [(str(s.get("subject") or ""), str(s.get("status") or "")) for s in kept])
    for call in reversed(calls_of(reply) if reply else []):
        if call.name != "todo_write":
            continue
        items = arguments_of(call.seen_input).get("todos")
        if isinstance(items, list):
            return _counted_steps("", [(str(i.get("content") or i.get("subject") or ""), str(i.get("status") or ""))
                                       for i in items if isinstance(i, dict)])
    return None


def _question(session_id: str, *, execution_id: str | None = None) -> str:
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.waits import DurableWaitStore, shown_request
    from openprogram.state.store.session.reading.text_clip import shorten

    for wait in DurableWaitStore(default_store()).list_open(session_id=session_id, execution_id=execution_id):
        request = shown_request(wait.kind, wait.request)
        questions = request.get("questions") or [{}]
        first = questions[0] if isinstance(questions[0], dict) else {}
        asked = read(request, "prompt") or first.get("question") or first.get("prompt") or request.get("detail")
        if asked:
            return shorten(asked, PROMPT_CHARS)
    return ""


def _count_turns(db, session_id: str, ids: list[str]) -> int:
    """Count visible non-runtime user turns on the selected branch."""
    if not ids:
        return 0
    counter = getattr(db, "count_branch_user_turns", None)
    if callable(counter):
        return int(counter(session_id, ids))
    on_branch = set(ids)
    return sum(
        node.is_user() and (node.metadata or {}).get("display") != "runtime"
        for node in db.graph(session_id).messages()
        if node.id in on_branch
    )


def session_glance(db, session_id: str) -> dict:
    """The card's facts about one conversation."""
    from openprogram.state.messages.failure_text import words_of
    from openprogram.state.store.session.reading.one_look import one_reading

    with one_reading():
        ids = db.get_branch_ids(session_id)
        prompt, reply = _latest(db, session_id, ids)
        turns = _count_turns(db, session_id, ids)
    return {
        "turns": turns,
        "prompt": _prompt(str((prompt or {}).get("content") or "")),
        "reply": _end_of(_plain(tr(*words_of(reply or {}, str((reply or {}).get("content") or "")))), REPLY_CHARS),
        "started_at": (reply or {}).get("started_at"),
        "completed_at": (reply or {}).get("completed_at"),
        "now": _now(reply),
        "steps": _steps(session_id, reply),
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
