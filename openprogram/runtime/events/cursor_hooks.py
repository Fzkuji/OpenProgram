"""Cursor's hook format: the events of its ``hooks.json``, the input its commands read and their answers.

An entry with ``"cursor_event": "beforeShellExecution"`` is a command written
for that event of Cursor. It is asked at the moment of :data:`CURSOR_EVENTS`
here, for the tools the event is about, reads Cursor's fields
(:func:`hook_input`) and answers in Cursor's words (:func:`directive`):
``permission``, ``user_message``, ``agent_message``, ``continue``,
``followup_message``, ``additional_context``, ``updated_input``.

Cursor's events about typing suggestions, thinking, and the opening and
closing of a window or a conversation have no moment here.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from openprogram.runtime.events.claude_hooks import project_dir, session_of, subagent_of
from openprogram.runtime.events.hook_protocol import HookDirective

_EDITS = ("edit", "write", "apply_patch")
#: Cursor's events: the bus event, and the tools of an event that is about some alone (``mcp`` for every MCP tool).
CURSOR_EVENTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "preToolUse": ("tool.before", ()),
    "postToolUse": ("tool.finished", ()),
    "postToolUseFailure": ("tool.finished_with_error", ()),
    "beforeShellExecution": ("tool.before", ("bash",)),
    "afterShellExecution": ("tool.finished", ("bash",)),
    "beforeMCPExecution": ("tool.before", ("mcp",)),
    "afterMCPExecution": ("tool.finished", ("mcp",)),
    "beforeReadFile": ("tool.before", ("read",)),
    "afterFileEdit": ("tool.finished", _EDITS),
    "beforeSubmitPrompt": ("turn.before", ()),
    "sessionStart": ("session.context", ()),
    "stop": ("turn.stop", ()),
    "subagentStart": ("subagent.start", ()),
    "subagentStop": ("subagent.stop", ()),
    "preCompact": ("context.pre_compact", ()),
}
#: Those whose answer Cursor does not read.
_TELLS_ONLY = frozenset({"afterShellExecution", "afterMCPExecution", "afterFileEdit", "preCompact", "subagentStop"})
#: How often in a row a ``stop`` command has the conversation go on when its entry does not say.
LOOP_LIMIT = 5
_TOOL_TYPES = {"read": "Read", "write": "Write", "edit": "Write", "apply_patch": "Write", "bash": "Shell",
               "grep": "Grep", "agent": "Task"}


def _tool_type(tool: str) -> str:
    return f"MCP:{tool.partition('__')[2]}" if "__" in tool else _TOOL_TYPES.get(tool, tool)


def _payload(event: Any) -> dict[str, Any]:
    return getattr(event, "payload", None) or {}


def _arguments(event: Any) -> dict[str, Any]:
    arguments = _payload(event).get("args")
    return arguments if isinstance(arguments, dict) else {}


def fits(name: str, matcher: str, event: Any) -> bool:
    """Whether the entry for Cursor's event ``name`` runs for ``event``."""
    tools = CURSOR_EVENTS[name][1]
    tool = str(_payload(event).get("tool") or "")
    if tools and not (tool in tools or "mcp" in tools and "__" in tool):
        return False
    matcher = (matcher or "").strip()
    if matcher in ("", "*"):
        return True
    if name in ("beforeShellExecution", "afterShellExecution"):
        subject = str(_arguments(event).get("command") or "")
    elif tool:
        subject = _tool_type(tool)
    elif name.startswith("subagent"):
        subject = subagent_of(event)
    else:
        subject = {"beforeSubmitPrompt": "UserPromptSubmit", "stop": "Stop"}.get(name, "")
    try:
        return not subject or re.search(matcher, subject) is not None
    except re.error:
        return False


def spent(name: str, limit: Any, event: Any) -> bool:
    """Whether a ``stop`` command has had the conversation go on as often as its ``loop_limit`` lets it."""
    if name != "stop" or limit is None:
        return False
    most = limit if isinstance(limit, int) and not isinstance(limit, bool) else LOOP_LIMIT
    return int(_payload(event).get("continuations") or 0) >= most


def _edits(arguments: dict[str, Any]) -> list[dict[str, str]]:
    return [{"old_string": str(arguments.get("old_string") or ""),
             "new_string": str(arguments.get("new_string") or arguments.get("content") or arguments.get("patch") or "")}]


def hook_input(name: str, event: Any) -> dict[str, Any]:
    """The fields Cursor gives a command for its event ``name``."""
    payload, arguments, session, folder = _payload(event), _arguments(event), session_of(event), project_dir(event)
    fields: dict[str, Any] = {
        "conversation_id": session, "session_id": session,
        "generation_id": str(payload.get("user_msg_id") or getattr(event, "id", "") or ""),
        "hook_event_name": name, "workspace_roots": [folder] if folder else [], "cwd": folder,
    }
    tool = str(payload.get("tool") or "")
    said = payload.get("result_text") or payload.get("error_text") or ""
    if name in ("preToolUse", "postToolUse", "postToolUseFailure"):
        fields.update(tool_name=_tool_type(tool), tool_input=arguments, tool_use_id=payload.get("tool_call_id") or "")
        if name == "postToolUse":
            fields["tool_output"] = said
        elif name == "postToolUseFailure":
            fields.update(error_message=said, failure_type="error", is_interrupt=False)
    elif name.endswith("ShellExecution"):
        fields["command"] = str(arguments.get("command") or "")
        if name.startswith("after"):
            fields["output"] = said
    elif name.endswith("MCPExecution"):
        server, _, own = tool.partition("__")
        fields.update(tool_name=own, mcp_server_name=server, tool_input=json.dumps(arguments, ensure_ascii=False, default=str))
        if name.startswith("after"):
            fields["result_json"] = said
    elif name == "beforeReadFile":
        fields.update(file_path=str(arguments.get("file_path") or ""), attachments=[])
        fields["content"] = _content(fields["file_path"], folder)
    elif name == "afterFileEdit":
        fields.update(file_path=str(arguments.get("file_path") or ""), edits=_edits(arguments))
    elif name == "beforeSubmitPrompt":
        fields.update(prompt=payload.get("text") or "", attachments=[])
    elif name == "sessionStart":
        fields["is_background_agent"] = False
    elif name == "stop":
        fields.update(status="completed", loop_count=int(payload.get("continuations") or 0))
    elif name.startswith("subagent"):
        fields.update(subagent_type=subagent_of(event), task=payload.get("description") or "")
        if name == "subagentStop":
            fields["status"] = "completed"
    elif name == "preCompact":
        fields.update(trigger=payload.get("trigger") or "", context_tokens=payload.get("tokens") or 0)
    return fields


def _content(path: str, folder: str) -> str:
    """The file about to be read, "" for one that is no text or is large."""
    from pathlib import Path

    from openprogram.state.files.text_encoding import text_or_none

    try:
        place = Path(folder or ".") / Path(path).expanduser()
        return (text_or_none(place) or "") if place.stat().st_size <= 1024 * 1024 else ""
    except (OSError, ValueError):
        return ""


def _text(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def directive(name: str, printed: str, command: str) -> Optional[HookDirective]:
    """What a command that ended with 0 answered, ``None`` when it answered nothing Cursor reads."""
    if name in _TELLS_ONLY:
        return None
    try:
        said = json.loads(printed)
    except ValueError:
        return None
    if not isinstance(said, dict):
        return None
    message = _text(said.get("agent_message")) or _text(said.get("user_message"))
    permission = str(said.get("permission") or "").lower()
    if name == "beforeSubmitPrompt" and said.get("continue") is False:
        permission = "deny"
    followup = _text(said.get("followup_message")) if name == "stop" else None
    if followup:
        permission, message = "deny", followup
    decision = permission if permission in ("allow", "deny", "ask") else "continue"
    if name == "subagentStart" and decision == "ask":
        decision = "deny"
    updated = said.get("updated_input")
    return HookDirective(
        decision=decision, reason=message or ("denied by hook" if decision == "deny" else None),
        updated_input=dict(updated) if name == "preToolUse" and isinstance(updated, dict) else None,
        additional_context=_text(said.get("additional_context")), hook_name=command,
        updated_output=_text(said.get("updated_mcp_tool_output")) if name == "postToolUse" else None,
    )


__all__ = ["CURSOR_EVENTS", "directive", "fits", "hook_input", "spent"]
