"""Shared OpenProgram permission-mode and rule evaluation for external harnesses.

Ensures ACP-based harnesses (DeepSeek, Hermes, Gemini CLI) and CLI harnesses
(Cursor, Antigravity) honor ``req.permission_rules`` (``deny > ask > allow``)
and all five permission modes (``plan``, ``ask``, ``acceptEdits``, ``auto``,
``bypass``) consistently with :mod:`openprogram.runtime.permissions.policy`.
"""
from __future__ import annotations

from typing import Any

from openprogram.runtime.permissions import identity
from openprogram.runtime.permissions.modes import global_default_permission
from openprogram.runtime.permissions.policy import match_rule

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
        verdict, rule = match_rule(rules, name, args)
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
    """
    mode = str(getattr(req, "permission_mode", None) or global_default_permission())
    rules = getattr(req, "permission_rules", None)
    args = arguments if isinstance(arguments, dict) else {}
    norm = normalize_acp_tool_name(tool, kind)

    verdict, _rule = _match_rules_across_names(rules, (str(tool or ""), norm), args)
    if verdict == "deny":
        return "deny", "RULE_DENY"
    if mode == "plan" and not is_read_only_acp_call(tool, kind):
        return "deny", "PLAN_READ_ONLY"
    if verdict == "ask":
        return "ask", "RULE_ASK"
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
        return "ask", "MODE_APPROVAL"
    return "ask", "MODE_APPROVAL"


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
    "evaluate_harness_permission",
    "has_deny_rules",
    "is_edit_acp_call",
    "is_read_only_acp_call",
    "normalize_acp_tool_name",
    "plan_mode_prefix",
]
