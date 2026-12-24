"""Claude Code's permission rules as the rules here that mean the same.

Read by the import of its settings (``operations.app_import``) and by the
condition of a hook (``if``, ``events.claude_hooks``), which is one such rule.
A rule that would allow more here than there, or that names something
OpenProgram has no word for, has no counterpart.
"""
from __future__ import annotations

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
        name = pattern.removeprefix("./").removeprefix("**/")
        if allow or not name:
            return []
        if "/" not in name.rstrip("/"):
            whole = f"*/{name}"
        elif folder is None:
            return []
        else:
            whole = f"{_folder(folder)}/{pattern.removeprefix('./')}"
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
        server, _, tool = rule.removeprefix("mcp__").partition("__")
        return [f"{server}__{tool or '*'}"] if server and "(" not in rule else []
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


__all__ = ["claude_rule", "fits"]
