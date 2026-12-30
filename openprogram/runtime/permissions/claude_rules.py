"""Claude Code's permission rules as the rules here that mean the same.

Read by the import of its settings (``operations.app_import``) and by the
condition of a hook (``if``, ``events.claude_hooks``), which is one such rule.
A rule that would allow more here than there, or that names something
OpenProgram has no word for, has no counterpart.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import glob
import os
import re
from pathlib import Path
from typing import Any

#: Claude Code's tools whose bare name is a rule, by the tools that do the same here.
_TOOLS = {
    "Read": ("read",), "Edit": ("edit", "write", "apply_patch"), "MultiEdit": ("edit", "write", "apply_patch"),
    "Write": ("write",), "Glob": ("glob",), "Grep": ("grep",), "LS": ("list",), "WebFetch": ("web_fetch",),
    "WebSearch": ("web_search",), "Agent": ("agent",), "Task": ("agent",), "Skill": ("skill",), "Bash": ("bash",),
}
#: Extra Claude Code tool names accepted in skill ``allowed-tools`` declarations.
_SKILL_EXTRA_TOOLS = {
    "AskUserQuestion": ("ask_user", "ask_user_question"),
    "ExitPlanMode": ("exit_plan_mode",),
}
#: Those whose rules name files. Edit covers every tool that changes one.
_FILE_TOOLS = {"Read": ("read",), "Edit": ("edit", "write", "apply_patch")}
_RULE = re.compile(r"([A-Za-z_]+)(?:\((.*)\))?", re.DOTALL)
_WILD = re.compile(r"[*?\[{]")


def _folder(path: Path) -> str:
    """A folder as the beginning of a pattern: a ``[`` in its name begins no character class."""
    return glob.escape(path.as_posix())


def _paths(pattern: str, settings_folder: Path, *, allow: bool, folder: Path | None = None) -> list[str]:
    """Claude Code's file pattern as patterns of whole paths, none when it cannot be said here.

    ``//x`` is a whole path, ``~/x`` one in the home folder and ``/x`` one
    beside the settings; anything else is relative to the folder Claude Code
    runs in. Without a ``folder`` to read it from, only a bare name
    (``.env``) has a meaning, in any folder.
    """
    if pattern.startswith("//"):
        drive = re.fullmatch(r"//([A-Za-z])(/.*)?", pattern) if os.name == "nt" else None
        whole = f"{drive[1].upper()}:{drive[2] or '/'}" if drive else pattern[1:]
    elif pattern.startswith("~/"):
        whole = _folder(Path.home()) + pattern[1:]
    elif pattern.startswith("/"):
        whole = _folder(settings_folder) + pattern
    else:
        raw_rel = pattern.removeprefix("./")
        if allow:
            parts = re.split(r"[/\\]+", raw_rel)
            if folder is None or not raw_rel or raw_rel.startswith(("/", "\\", "**/")) or ".." in parts:
                return []
            whole = f"{_folder(folder)}/{raw_rel.replace(chr(92), '/')}"
        else:
            name = raw_rel.removeprefix("**/")
            if not name:
                return []
            if "/" not in name.rstrip("/"):
                whole = f"*/{name}"
            elif folder is None:
                return []
            else:
                whole = f"{_folder(folder)}/{raw_rel}"
    whole = whole.rstrip("/")
    if allow:
        # ``*`` passes over a "/" here: only a whole folder, or one file, is allowed by the same words.
        return [whole] if not _WILD.search(whole.removesuffix("/**")) else []
    return [whole] if whole.endswith("*") else [whole, f"{whole}/**"]


def claude_rule(rule: Any, behavior: str = "deny", settings_folder: Path | None = None,
                folder: Path | None = None) -> list[str]:
    """One rule of Claude Code as the rules here that mean the same, none when there is no such rule."""
    if not isinstance(rule, str):
        return []
    rule = rule.strip()
    if rule.startswith("mcp__"):
        # A server's tools are ``<server>__<tool>`` here; a server alone stands for all of them.
        if "(" in rule:
            return []
        rest = rule.removeprefix("mcp__")
        if rest == "*":
            return ["mcp__*"]
        server, _, tool = rest.partition("__")
        return [f"{server}__{tool or '*'}"] if server else []
    match = _RULE.fullmatch(rule)
    if match is None:
        return []
    name, pattern = match[1], match[2]
    if name == "PowerShell" and os.name == "nt":
        name = "Bash"
    if pattern is None or pattern in ("*", "**") and name != "Bash":
        return list(_TOOLS.get(name, ()))
    if name == "Bash":
        return [f"bash({pattern})"]
    if name == "WebFetch" and pattern.startswith("domain:"):
        return [f"web_fetch({pattern})"]
    if name in _FILE_TOOLS:
        from openprogram.runtime.permissions.rule import PermissionRuleValue, rule_to_string
        paths = _paths(pattern, settings_folder or Path.home() / ".claude", allow=behavior == "allow", folder=folder)
        return [rule_to_string(PermissionRuleValue(tool, path)) for tool in _FILE_TOOLS[name] for path in paths]
    return []


def fits(condition: str, tool: str, arguments: Any, folder: str = "") -> bool | None:
    """Whether a call is one the rule ``condition`` names; ``None`` for a rule that cannot be said here.

    A command fits when any of the commands in it does. A PowerShell command that
    cannot be read but may be the one the rule names fits too.
    """
    from openprogram.runtime.permissions.modes import PermissionRules
    from openprogram.runtime.permissions.policy import match_rule

    rules = claude_rule(condition, folder=Path(folder) if folder else None)
    if not rules:
        return None
    # "ask" is the answer for the command that cannot be read.
    return match_rule(PermissionRules(deny=rules), tool, arguments if isinstance(arguments, dict) else {})[0] is not None


def normalize_skill_allowed_tools(entries: Any, *, folder: Path | None = None) -> list[str]:
    """Split and normalize Claude Code / ClawHub / OpenProgram skill ``allowed-tools`` entries."""
    from openprogram.runtime.security.taint import split_allowed_tools

    out: list[str] = []
    for raw in split_allowed_tools(entries):
        if raw in _SKILL_EXTRA_TOOLS:
            out.extend(_SKILL_EXTRA_TOOLS[raw])
            continue
        converted = claude_rule(raw, behavior="allow", folder=folder)
        if converted:
            out.extend(converted)
        else:
            out.append(raw)
    return list(dict.fromkeys(out))


def skill_rules_allow(
    allowed_entries: Sequence[str] | str | None,
    tool_name: str,
    args: Mapping[str, Any] | None = None,
) -> bool:
    """Evaluate whether *tool_name* with *args* is allowed by skill ``allowed-tools`` entries."""
    from openprogram.runtime.permissions.modes import PermissionRules
    from openprogram.runtime.permissions.policy import match_rule
    from openprogram.state.worktree.context import current_worktree_path

    worktree = current_worktree_path() or os.getcwd()
    folder = Path(worktree) if worktree else None
    normalized = normalize_skill_allowed_tools(allowed_entries, folder=folder)
    if not normalized:
        return False
    verdict, _rule = match_rule(
        PermissionRules(allow=normalized),
        tool_name,
        dict(args) if isinstance(args, Mapping) else {},
    )
    return verdict == "allow"


__all__ = ["claude_rule", "fits", "normalize_skill_allowed_tools", "skill_rules_allow"]
