"""Shared OpenProgram permission-mode and rule evaluation for external harnesses.

Ensures ACP-based harnesses (DeepSeek, Hermes, Gemini CLI) and CLI harnesses
(Cursor, Antigravity) honor ``req.permission_rules`` (``deny > ask > allow``)
and all five permission modes (``plan``, ``ask``, ``acceptEdits``, ``auto``,
``bypass``) consistently with :mod:`openprogram.runtime.permissions.policy`.
"""
from __future__ import annotations

import os
import shlex
from typing import Any

from openprogram.runtime.permissions import identity
from openprogram.runtime.permissions.modes import global_default_permission
from openprogram.runtime.permissions.policy import _tool_name_matches, match_rule
from openprogram.runtime.permissions.rule import parse_rule

_READ_KINDS = frozenset({"read", "search", "fetch", "think"})
_EDIT_KINDS = frozenset({"edit", "write"})
_MUTATING_KINDS = frozenset({"execute", "edit", "write", "delete", "move"})

_TOOL_NAME_MAP: dict[str, str] = {
    "bash": "bash",
    "sh": "bash",
    "zsh": "bash",
    "shell": "bash",
    "terminal": "bash",
    "command": "bash",
    "run_command": "bash",
    "execute": "bash",
    "exec": "bash",
    "powershell": "bash",
    "pwsh": "bash",
    "cmd": "bash",
    "edit": "edit",
    "edit_file": "edit",
    "replace_file_content": "edit",
    "multi_replace_file_content": "edit",
    "patch": "edit",
    "apply_patch": "edit",
    "write": "write",
    "write_file": "write",
    "write_to_file": "write",
    "create_file": "write",
    "read": "read",
    "read_file": "read",
    "view_file": "read",
    "glob": "read",
    "grep": "read",
    "ls": "read",
    "list_dir": "read",
    "list_files": "read",
    "search": "read",
    "find_by_name": "read",
    "grep_search": "read",
}

_READ_NAMES = frozenset(k for k, v in _TOOL_NAME_MAP.items() if v == "read")
_EDIT_NAMES = frozenset(k for k, v in _TOOL_NAME_MAP.items() if v in {"edit", "write"})
#: The names agents give the argument that is a shell call's command line.
_COMMAND_KEYS = ("command", "cmd", "command_line", "commandLine", "CommandLine", "shell_command", "script")
_PATH_KEYS = ("path", "file_path", "target_file", "file", "notebook_path")


def normalize_acp_tool_name(tool: str, kind: str = "") -> str:
    """Normalize an ACP tool title/kind into OpenProgram's canonical rule name."""
    raw = str(tool or "").strip().lower()
    if raw in _TOOL_NAME_MAP:
        return _TOOL_NAME_MAP[raw]
    kind_low = str(kind or "").strip().lower()
    if kind_low == "execute":
        return "bash"
    if kind_low in ("edit", "write"):
        return kind_low
    if kind_low in _READ_KINDS:
        return "read"
    if kind_low == "delete":
        return "delete"
    return raw or kind_low or "tool"


def names_a_tool(name: str) -> bool:
    """Whether ``name`` is the usual name of a tool, and not a text an agent wrote about one call."""
    return str(name or "").strip().lower() in _TOOL_NAME_MAP


def _with_command(args: dict[str, Any]) -> dict[str, Any]:
    """A shell call's arguments with its command line as ``command``, which the rules and the risk
    tiers read. An agent may name it otherwise, or send a program and a list of its arguments."""
    for key in _COMMAND_KEYS:
        value = args.get(key)
        words = value if isinstance(value, list) else None
        line = shlex.join(str(word) for word in words) if words else value if isinstance(value, str) else ""
        if line.strip():
            rest = args.get("args")
            if words is None and isinstance(rest, list) and rest:
                line = f"{line} {shlex.join(str(word) for word in rest)}"
            return {**args, "command": line}
    return {key: value for key, value in args.items() if key != "command"}


def _rules_read_the_command(rules: Any, names: tuple[str, ...]) -> bool:
    """Whether a deny or ask rule for the shell depends on what the command is."""
    parsed = [parse_rule(raw) for raw in (*(getattr(rules, "deny", None) or ()), *(getattr(rules, "ask", None) or ()))]
    return any(rule.pattern is not None and any(_tool_name_matches(rule.tool_name, name) for name in names if name)
               for rule in parsed)


def command_shell_of(tool: str, kind: str = "") -> str | None:
    """The Windows shell an outside agent's command runs in, or None for the host shell.

    Its PowerShell or cmd tool does not run where OpenProgram's own commands
    do, which may be Git Bash. A tool that names no shell (``run_command``, a
    call of ACP kind ``execute``) is read as PowerShell on Windows, the
    stricter reading: Gemini CLI, for one, runs its commands there.
    """
    raw = str(tool or "").strip().lower()
    if raw in ("powershell", "pwsh"):
        return "powershell"
    if raw == "cmd":
        return "cmd"
    if os.name != "nt" or raw in ("bash", "sh", "zsh") or normalize_acp_tool_name(tool, kind) != "bash":
        return None
    return "powershell"


def is_read_only_acp_call(tool: str, kind: str = "") -> bool:
    """Return True when an ACP tool call only reads/searches/thinks."""
    kind_low = str(kind or "").strip().lower()
    if kind_low in _MUTATING_KINDS:
        return False
    if kind_low in _READ_KINDS:
        return True
    raw = str(tool or "").strip().lower()
    return raw in _READ_NAMES or normalize_acp_tool_name(tool, kind) == "read"


def is_edit_acp_call(tool: str, kind: str = "") -> bool:
    """Return True when an ACP tool call modifies files without arbitrary shell execution."""
    kind_low = str(kind or "").strip().lower()
    if kind_low in ("execute", "delete", "move"):
        return False
    if kind_low in _EDIT_KINDS:
        return True
    raw = str(tool or "").strip().lower()
    return raw in _EDIT_NAMES or normalize_acp_tool_name(tool, kind) in {"edit", "write"}


def _edit_paths_are_safe(norm_tool: str, args: dict[str, Any], req: Any) -> bool:
    """Check whether all target file paths in ``args`` stay inside safe writable dirs."""
    paths = args.get("paths")
    if isinstance(paths, list) and paths:
        checked = False
        for entry in paths:
            if isinstance(entry, str) and entry.strip():
                checked = True
                if not identity.path_is_safe(norm_tool, {"path": entry}, req):
                    return False
        if checked:
            return True
    for key in _PATH_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return identity.path_is_safe(norm_tool, {"path": val}, req)
    return identity.path_is_safe(norm_tool, args, req)


def _match_rules_across_names(
    rules: Any,
    candidates: tuple[str, ...],
    args: dict[str, Any],
    shell: str | None = None,
) -> tuple[str | None, str | None]:
    """Evaluate permission rules over raw and normalized tool names (deny > ask > allow)."""
    if rules is None:
        return None, None
    seen: list[str] = []
    for name in candidates:
        if name and name not in seen:
            seen.append(name)
    best_ask: tuple[str, str | None] | None = None
    best_allow: tuple[str, str | None] | None = None
    for name in seen:
        verdict, rule = match_rule(rules, name, args, shell=shell)
        if verdict == "deny":
            return "deny", rule
        if verdict == "ask" and best_ask is None:
            best_ask = ("ask", rule)
        elif verdict == "allow" and best_allow is None:
            best_allow = ("allow", rule)
    if best_ask is not None:
        return best_ask
    if best_allow is not None:
        return best_allow
    return None, None


def evaluate_harness_permission(
    req: Any,
    *,
    tool: str,
    arguments: dict[str, Any] | None = None,
    kind: str = "",
) -> tuple[str, str]:
    """Return ``(verdict, reason)`` where ``verdict`` is ``allow``, ``deny``, or ``ask``.

    Precedence matches native :func:`permission_decision`:
    1. Explicit ``deny`` rules (even in ``bypass`` mode).
    2. ``plan`` mode denies non-read-only operations (outranking ``ask``/``allow`` rules).
    3. Explicit ``ask`` then ``allow`` rules.
    4. Active permission mode fallback (``bypass``, ``plan``, ``acceptEdits``, ``auto``, ``ask``).

    A shell call whose command the agent did not send cannot be compared with a rule or rated: where
    either would decide, the person is asked.
    """
    mode = str(getattr(req, "permission_mode", None) or global_default_permission())
    rules = getattr(req, "permission_rules", None)
    args = arguments if isinstance(arguments, dict) else {}
    norm = normalize_acp_tool_name(tool, kind)

    names = (str(tool or ""), norm)
    if norm == "bash":
        args = _with_command(args)
    unseen = norm == "bash" and not args.get("command")

    verdict, _rule = _match_rules_across_names(rules, names, args, command_shell_of(tool, kind))
    if verdict == "deny":
        return "deny", "RULE_DENY"
    if mode == "plan" and not is_read_only_acp_call(tool, kind):
        return "deny", "PLAN_READ_ONLY"
    if verdict == "ask":
        return "ask", "RULE_ASK"
    if unseen and _rules_read_the_command(rules, names):
        return "ask", "COMMAND_UNKNOWN"
    if verdict == "allow":
        return "allow", "RULE_ALLOW"

    if mode == "bypass":
        return "allow", "MODE_UNRESTRICTED"
    if mode == "plan":
        return "allow", "PLAN_READ_ONLY_SAFE"
    if mode == "acceptEdits":
        if is_read_only_acp_call(tool, kind):
            return "allow", "SAFE_READ"
        if is_edit_acp_call(tool, kind) and _edit_paths_are_safe(norm, args, req):
            return "allow", "SAFE_EDIT"
        return "ask", "MODE_APPROVAL"
    if mode == "auto":
        if is_read_only_acp_call(tool, kind):
            return "allow", "SAFE_READ"
        if unseen:
            return "ask", "COMMAND_UNKNOWN"
        return _auto_verdict(req, norm, args)
    return "ask", "MODE_APPROVAL"


def _auto_verdict(req: Any, norm: str, args: dict[str, Any]) -> tuple[str, str]:
    """Auto mode for an outside agent's call, by the risk tiers OpenProgram's own
    calls go by: the person is asked only about what is destructive, or what
    follows suspicious outside input, or what is high-risk (sudo, a recursive
    delete, a forced push). With ``tools.auto_mode_review`` = ``model`` a high-risk
    call is reviewed first and asked about only when the review does not pass it."""
    from openprogram.runtime.security.taint import session_taint
    from openprogram.runtime.permissions.auto_mode.risk_tier import assess_tool_risk

    session_id = getattr(req, "session_id", None)
    try:
        assessment = assess_tool_risk(norm, args, taint=session_taint(session_id))
    except Exception:  # noqa: BLE001 - what cannot be assessed is asked about
        return "ask", "MODE_APPROVAL"
    if assessment.escalation == "ask":
        return "ask", "TAINT_ESCALATION" if assessment.tainted else "AUTO_HIGH_RISK"
    if assessment.tier != "high":
        return "allow", "AUTO_LOW_RISK"
    from openprogram.runtime.permissions.modes import auto_review_by_model
    if auto_review_by_model() and _reviewed_safe(norm, args, session_id):
        return "allow", "AUTO_CLASSIFIER_ALLOW"
    return "ask", "AUTO_HIGH_RISK"


def _reviewed_safe(norm: str, args: dict[str, Any], session_id: Any) -> bool:
    """Whether the Auto review passes a high-risk call. It runs on a thread of
    its own (the engine's thread may hold a running loop); no answer is a no."""
    import asyncio
    import threading

    passed: list[bool] = []

    def run() -> None:
        try:
            from openprogram.runtime.permissions.auto_mode.classifier import auto_classify_tool
            result = asyncio.run(auto_classify_tool(norm, args, session_id=session_id))
            passed.append(not result.blocked)
        except Exception:  # noqa: BLE001
            passed.append(False)

    worker = threading.Thread(target=run, name="harness-auto-review", daemon=True)
    worker.start()
    worker.join(_REVIEW_SECONDS)
    return bool(passed and passed[0])


#: How long a high-risk call waits for its review before the person is asked.
_REVIEW_SECONDS = 40.0

#: Modes in which an agent that asks anyway (its own mode did not take, or the
#: mode was changed while it ran) is answered here instead of by the person.
_ANSWERED_HERE = frozenset({"auto", "bypass"})


def current_request(req: Any) -> Any:
    """``req`` with the permission mode and rules chosen now: a mode changed
    while the turn runs decides the agent's next request."""
    try:
        from openprogram.runtime.permissions.approvals.lifecycle import current_permission_request
        return current_permission_request(req)
    except Exception:  # noqa: BLE001 - the turn's own mode still decides
        return req


def live_verdict(req: Any, *, tool: str, arguments: dict[str, Any] | None = None,
                 kind: str = "") -> tuple[str, str]:
    """What to answer an agent that has its own permission modes (Claude Code,
    Codex) when it asks: ``allow`` or ``deny`` without a card, or ``ask``.

    Such an agent decides by itself what to ask about, so outside Auto and
    Bypass the person is asked as before. In Auto and Bypass the mode chosen
    here decides: the agent asks when its own mode did not take (Claude Code
    without its auto mode asks about every call) or was changed mid-turn.
    """
    current = current_request(req)
    verdict, reason = evaluate_harness_permission(current, tool=tool, arguments=arguments, kind=kind)
    if reason == "RULE_DENY":
        return "deny", reason
    mode = str(getattr(current, "permission_mode", None) or global_default_permission())
    if verdict == "allow" and (mode in _ANSWERED_HERE or reason == "RULE_ALLOW"):
        return "allow", reason
    return "ask", reason


def allowed_now(req: Any, *, tool: str, arguments: dict[str, Any] | None = None,
                kind: str = ""):
    """For a card that is waiting: whether a mode chosen since allows the call
    (Bypass, or a rule). Auto is not asked again: it already sent the card."""
    def check() -> bool:
        current = current_request(req)
        mode = str(getattr(current, "permission_mode", None) or global_default_permission())
        if mode != "bypass":
            return False
        verdict, _ = evaluate_harness_permission(current, tool=tool, arguments=arguments, kind=kind)
        return verdict == "allow"
    return check


def has_deny_rules(req: Any) -> bool:
    """Return True when ``req`` carries explicit deny permission rules."""
    rules = getattr(req, "permission_rules", None)
    return bool(getattr(rules, "deny", None))


def plan_mode_prefix(req: Any) -> str:
    """Return the read-only instruction prefix when ``req.permission_mode == 'plan'``."""
    mode = str(getattr(req, "permission_mode", None) or global_default_permission())
    if mode == "plan":
        return (
            "[Plan mode: read-only. Inspect and plan only; "
            "do not edit files, create/delete files, or run mutating commands.]"
        )
    return ""


__all__ = [
    "allowed_now",
    "command_shell_of",
    "current_request",
    "evaluate_harness_permission",
    "live_verdict",
    "names_a_tool",
    "has_deny_rules",
    "is_edit_acp_call",
    "is_read_only_acp_call",
    "normalize_acp_tool_name",
    "plan_mode_prefix",
]
