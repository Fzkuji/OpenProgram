"""Claude Code's hook format: its event names, its matchers and the input its commands read.

A hook written for Claude Code, or for Codex, which uses the same format,
runs here unchanged. Its event names stand for bus events
(:data:`CLAUDE_EVENTS`). Its ``matcher`` selects tools by Claude Code's names
as well as OpenProgram's (:func:`matches`). Its command reads ``tool_name``,
``tool_input`` and the other fields of Claude Code's input beside
OpenProgram's own (:func:`hook_input`), and finds the conversation's folder
in ``CLAUDE_PROJECT_DIR`` (:func:`project_dir`).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

#: Claude Code hook events and the bus events they subscribe to.
CLAUDE_EVENTS: dict[str, str] = {
    "PreToolUse": "tool.before",
    "PostToolUse": "tool.finished",
    "PostToolUseFailure": "tool.finished_with_error",
    "PermissionRequest": "permission.request",
    "PermissionDenied": "security.permission_denied",
    "FileChanged": "file.changed",
    "UserPromptSubmit": "turn.before",
    "Stop": "turn.stop",
    "StopFailure": "turn.failed",
    "SessionStart": "session.context",
    "SessionEnd": "session.end",
    "SubagentStart": "subagent.start",
    "SubagentStop": "subagent.stop",
    "PreCompact": "context.pre_compact",
    "PostCompact": "context.compacted",
    "Notification": "notification.emit",
    "WorktreeCreate": "worktree.created",
    "WorktreeRemove": "worktree.removed",
}
#: The notify events of the same moments, for an entry that names one: it is told in the
#: background, reads the same input and answers nothing.
_TOLD = {"tool.after": "PostToolUse", "tool.failed": "PostToolUseFailure",
         "chat.before_send": "UserPromptSubmit", "session.start": "SessionStart"}
_CLAUDE_NAMES = {**_TOLD, **{event: name for name, event in CLAUDE_EVENTS.items()}}

#: OpenProgram's tools by the names Claude Code has for the same work, the
#: one its input says first. ``apply_patch`` is Codex's, whose matchers name
#: it ``Edit`` and ``Write`` too.
CLAUDE_TOOLS: dict[str, tuple[str, ...]] = {
    "read": ("Read",), "write": ("Write",), "edit": ("Edit", "MultiEdit"), "apply_patch": ("Edit", "Write"),
    "bash": ("Bash",), "glob": ("Glob",), "grep": ("Grep",), "list": ("LS",),
    "web_fetch": ("WebFetch",), "web_search": ("WebSearch",), "agent": ("Agent", "Task"), "skill": ("Skill",),
    "ask_user": ("AskUserQuestion",), "exit_plan_mode": ("ExitPlanMode",),
}
#: Tools whose own name another agent's input has as well.
_SAME_NAME = frozenset({"apply_patch"})
#: A matcher of these characters alone is a list of names, any other one a regular expression.
_NAMES = re.compile(r"[\w\s,|-]*")


def tool_names(tool: str) -> tuple[str, ...]:
    """Every name a matcher may use for ``tool``."""
    names = [tool, *CLAUDE_TOOLS.get(tool, ())]
    if tool == "bash" and sys.platform == "win32":
        names.append("PowerShell")
    if "__" in tool and not tool.startswith("mcp__"):
        names.append(f"mcp__{tool}")
    return tuple(names)


def _claude_tool(tool: str) -> str:
    if tool in _SAME_NAME:
        return tool
    if "__" in tool and not tool.startswith("mcp__"):
        return f"mcp__{tool}"
    return CLAUDE_TOOLS.get(tool, (tool,))[0]


def _notification(payload: dict[str, Any]) -> str:
    """Claude Code's name for what a notification is about."""
    kind = str(payload.get("kind") or "")
    return "elicitation_dialog" if kind == "mcp.elicitation" else kind


def subagent_of(event: Any) -> str:
    return str((getattr(event, "payload", None) or {}).get("agent") or "")


def _subjects(event: Any) -> tuple[str, ...]:
    """What a matcher is compared with for ``event``."""
    payload = getattr(event, "payload", None) or {}
    kind = str(getattr(event, "type", "") or "")
    if kind.startswith("tool.") or kind in ("permission.request", "security.permission_denied"):
        return tool_names(str(payload.get("tool") or ""))
    if kind == "file.changed":
        raw_path = str(payload.get("path") or "")
        names = [raw_path]
        if raw_path:
            base = Path(raw_path).name
            if base and base not in names:
                names.append(base)
        op = str(payload.get("op") or "")
        if op and op not in names:
            names.append(op)
        return tuple(name for name in names if name)
    if kind in ("worktree.created", "worktree.removed"):
        names = (str(payload.get("branch") or ""), str(payload.get("path") or ""))
        return tuple(name for name in names if name)
    if kind == "session.end":
        return (str(payload.get("reason") or ""),)
    if kind.startswith("subagent."):
        return (subagent_of(event),)
    if kind == "notification.emit":
        names = (_notification(payload), payload.get("level"), payload.get("title"))
        return tuple(str(name) for name in names if name) or ("",)
    if kind in ("context.pre_compact", "context.compacted"):
        return (str(payload.get("trigger") or ""),)
    if kind in ("session.context", "session.start"):
        return (str(payload.get("source") or "startup"),)
    if kind == "turn.failed":
        return (str(payload.get("error_type") or ""),)
    return ()


def matches(matcher: str, event: Any) -> bool:
    """Whether a hook with ``matcher`` runs for ``event``, by Claude Code's rules.

    Empty and ``*`` match everything. Names joined with ``|`` or ``,`` match
    exactly; anything else is a regular expression found anywhere in the
    name. An event with nothing to compare ignores the matcher.
    """
    matcher = (matcher or "").strip()
    subjects = _subjects(event)
    if matcher in ("", "*") or not subjects:
        return True
    if _NAMES.fullmatch(matcher):
        wanted = {name.strip() for name in re.split(r"[|,]", matcher)}
        return any(subject in wanted for subject in subjects)
    try:
        pattern = re.compile(matcher)
    except re.error:
        return False
    return any(pattern.search(subject) for subject in subjects)


def matcher_problem(matcher: Any) -> str:
    """Why ``matcher`` cannot select anything, ``""`` for a usable one."""
    if not isinstance(matcher, str):
        return "matcher must be a string"
    if not _NAMES.fullmatch(matcher) and matcher != "*":
        try:
            re.compile(matcher)
        except re.error as exc:
            return f"matcher is no regular expression: {exc}"
    return ""


#: The tool events a condition (``if``) is read on; a hook that has one runs on no other event.
_CONDITIONAL = frozenset({
    "tool.before", "tool.finished", "tool.finished_with_error", "tool.after", "tool.failed",
    "permission.request",
})


def condition_holds(condition: Any, event: Any) -> bool:
    """Whether ``event`` is a call the hook's ``if`` names, a permission rule such as ``Bash(git *)``.

    A rule that has no meaning here is held to the tool it names, so a check
    is asked once too often and never left out.
    """
    from openprogram.runtime.permission_link import rule_fits

    if not isinstance(condition, str) or not condition.strip():
        return True
    if str(getattr(event, "type", "") or "") not in _CONDITIONAL:
        return False
    payload = getattr(event, "payload", None) or {}
    tool = str(payload.get("tool") or "")
    fits = rule_fits(condition, tool, payload.get("args") or {}, project_dir(event))
    return condition.partition("(")[0].strip() in tool_names(tool) if fits is None else fits


def session_of(event: Any) -> str:
    metadata, payload = getattr(event, "metadata", None) or {}, getattr(event, "payload", None) or {}
    return str(metadata.get("session") or payload.get("session_id") or "")


def project_dir(event: Any) -> str:
    """The folder of the conversation ``event`` belongs to, ``""`` when it has none on this computer."""
    from openprogram.host import runtime_facts

    session = session_of(event)
    try:
        folder = runtime_facts.session_workdir(session) if session else None
    except Exception:  # noqa: BLE001 - a hook runs without it
        folder = None
    if not folder:
        payload = getattr(event, "payload", None) or {}
        kind = str(getattr(event, "type", "") or "")
        for key in (
            ("source_repo", "path", "working_dir", "cwd")
            if kind in ("worktree.created", "worktree.removed")
            else ("working_dir", "cwd", "source_repo")
        ):
            raw = payload.get(key)
            if isinstance(raw, str) and raw.strip() and Path(raw).is_dir():
                folder = raw
                break
        if not folder and kind == "file.changed":
            raw_path = payload.get("path")
            if isinstance(raw_path, str) and raw_path.strip():
                parent = Path(raw_path).expanduser().parent
                if parent.is_dir():
                    folder = str(parent)
    if not folder:
        from openprogram.state.paths import configured_workdir
        folder = configured_workdir()
    return str(folder) if folder and Path(folder).is_dir() else ""


def hook_input(event: Any) -> dict[str, Any]:
    """The fields Claude Code gives a hook's command for ``event``, ``{}`` for an event it has none for."""
    kind = str(getattr(event, "type", "") or "")
    name = _CLAUDE_NAMES.get(kind)
    if name is None:
        return {}
    payload = getattr(event, "payload", None) or {}
    fields: dict[str, Any] = {"session_id": session_of(event), "cwd": project_dir(event), "hook_event_name": name}
    if kind.startswith("tool.") or kind == "permission.request":
        fields.update(tool_name=_claude_tool(str(payload.get("tool") or "")), tool_input=payload.get("args") or {},
                      tool_use_id=payload.get("tool_call_id") or "")
    if kind == "permission.request":
        fields.update(approval_reason=payload.get("approval_reason") or "",
                      risk_level=payload.get("risk_level") or "")
    elif kind == "security.permission_denied":
        fields.update(tool_name=_claude_tool(str(payload.get("tool") or "")),
                      reason=payload.get("reason_code") or "",
                      layer=payload.get("layer") or "")
    elif kind == "file.changed":
        fields.update(file_path=payload.get("path") or "",
                      event=payload.get("op") or "change")
    elif kind in ("worktree.created", "worktree.removed"):
        fields.update(worktree_id=payload.get("worktree_id") or "",
                      worktree_path=payload.get("path") or "",
                      branch=payload.get("branch") or "",
                      source_repo=payload.get("source_repo") or "")
        if kind == "worktree.created":
            fields["base_ref"] = payload.get("base_ref") or ""
        else:
            fields["reason"] = payload.get("reason") or ""
    elif kind == "session.end":
        fields["reason"] = payload.get("reason") or ""
    elif kind in ("tool.finished", "tool.after"):
        fields["tool_response"] = payload.get("result_text") or ""
    elif kind in ("tool.finished_with_error", "tool.failed"):
        fields["error"] = payload.get("error_text") or ""
    elif kind in ("turn.before", "chat.before_send"):
        fields["prompt"] = payload.get("text") or ""
    elif kind == "turn.failed":
        fields["error"] = payload.get("error_type") or ""
    elif kind in ("session.context", "session.start"):
        fields["source"] = payload.get("source") or "startup"
    elif kind == "turn.stop":
        fields.update(stop_hook_active=bool(payload.get("stop_hook_active")),
                      last_assistant_message=payload.get("last_text") or "")
    elif kind.startswith("subagent."):
        fields["agent_type"] = payload.get("agent") or ""
    elif kind in ("context.pre_compact", "context.compacted"):
        fields["trigger"] = payload.get("trigger") or ""
    elif kind == "notification.emit":
        fields.update(title=payload.get("title") or "", message=payload.get("message") or "",
                      notification_type=_notification(payload) or payload.get("level") or "")
    return fields


__all__ = ["CLAUDE_EVENTS", "CLAUDE_TOOLS", "condition_holds", "hook_input", "matcher_problem", "matches", "project_dir",
           "session_of", "subagent_of", "tool_names"]
