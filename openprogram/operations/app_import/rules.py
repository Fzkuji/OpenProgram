"""What another agent may do without a question, as permission rules and modes here.

Claude Code's rules (``permissions`` in ``settings.json`` and
``settings.local.json``), Codex's (``rules/*.rules`` and ``config.toml``),
Cursor's (``cli-config.json`` / ``.cursor/cli.json``), Antigravity's
(``config.json`` / ``settings.json``), and Hermes's (``config.yaml``) are
translated where an exact counterpart exists here. A rule that would allow
more here than there, or that names something OpenProgram has no word for,
is left out and counted.
"""
from __future__ import annotations

import ast
import itertools
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Iterable

from openprogram.runtime.harnesses.permissions import (
    antigravity_permission_mode,
    claude_permission_mode,
    codex_effective_permission_fields,
    codex_permission_mode,
    hermes_permission_mode,
)
from openprogram.runtime.permissions.claude_rules import _paths, claude_rule
from openprogram.runtime.permissions.rule import PermissionRuleValue, rule_to_string

#: More than this from one Codex rule is a generated list, not a rule a person reads.
_MAX_FROM_ONE = 24
_RULE = re.compile(r"([A-Za-z_]+)(?:\((.*)\))?", re.DOTALL)
_WILD = re.compile(r"[*?\[{]")
_DOMAIN = re.compile(r"^(?:localhost|(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,})$")


def translated(
    rules: Iterable[Any],
    behavior: str,
    settings_folder: Path,
    *,
    folder: Path | None = None,
) -> tuple[list[str], int]:
    """Claude Code's rules as OpenProgram rules, and how many of ``rules`` have none."""
    kept: list[str] = []
    left = 0
    for rule in rules:
        here = claude_rule(rule, behavior, settings_folder, folder=folder)
        kept += [r for r in here if r not in kept]
        left += not here
    return kept, left


_DECISIONS = {"allow": "allow", "prompt": "ask", "forbidden": "deny"}


def codex_rules(text: str) -> tuple[dict[str, list[str]], int]:
    """The ``prefix_rule(...)`` calls of one ``.rules`` file by behavior, and how many are left out.

    The file is Starlark; its calls are read as Python's grammar reads them
    and never run. Raises ``SyntaxError`` for a file that is neither.
    """
    found: dict[str, list[str]] = {"deny": [], "ask": [], "allow": []}
    left = 0
    for statement in ast.parse(text).body:
        call = statement.value if isinstance(statement, ast.Expr) else None
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.func.id != "prefix_rule":
            continue
        try:
            given = {k.arg: ast.literal_eval(k.value) for k in call.keywords if k.arg in ("pattern", "decision")}
        except ValueError:
            left += 1
            continue
        behavior = _DECISIONS.get(given.get("decision", "allow"))
        words = [part if isinstance(part, (list, tuple)) else [part] for part in given.get("pattern") or ()]
        prefixes = [" ".join(map(str, one)) for one in itertools.islice(itertools.product(*words), _MAX_FROM_ONE + 1)]
        # A word with a blank or a quote in it has no spelling in a prefix.
        if not behavior or not words or len(prefixes) > _MAX_FROM_ONE \
                or any(re.search(r"[\s\"'()\\]", str(word)) for part in words for word in part):
            left += 1
            continue
        found[behavior] += [f"bash({prefix}:*)" for prefix in prefixes if f"bash({prefix}:*)" not in found[behavior]]
    return found, left


def _shell_rule(pattern: str) -> list[str]:
    """Translate a Cursor ``Shell(...)`` or Antigravity ``command(...)`` pattern into ``bash(...)``."""
    text = pattern.strip()
    if not text or text.lower().startswith("regex:"):
        return []
    if text in ("*", "**"):
        return ["bash"]
    if text.endswith(":*") or _WILD.search(text):
        return [rule_to_string(PermissionRuleValue("bash", text))]
    # Cursor's ``Shell(cmd)`` and agy's ``command(cmd)`` use prefix matching.
    # Leave ambiguous single-token ``cmd:arg`` syntax out rather than misreading it.
    if ":" in text and " " not in text and "://" not in text:
        return []
    return [rule_to_string(PermissionRuleValue("bash", f"{text}:*"))]


def _web_fetch_rule(pattern: str | None) -> list[str]:
    if pattern is None or pattern.strip() in ("*", "**"):
        return ["web_fetch"]
    text = pattern.strip()
    if not text:
        return []
    if text.startswith("domain:"):
        host = text.removeprefix("domain:").strip()
        return [f"web_fetch(domain:{host})"] if _DOMAIN.fullmatch(host) else []
    if _DOMAIN.fullmatch(text):
        return [f"web_fetch(domain:{text})"]
    return []


def _mcp_rule(pattern: str) -> list[str]:
    text = pattern.strip()
    if not text or text in ("*", "**") or "(" in text or ")" in text:
        return []
    if ":" in text:
        server, _, tool = text.partition(":")
        server, tool = server.strip(), tool.strip()
        return [f"{server}__{tool}"] if server and tool and server != "*" else []
    if "__" in text:
        server, _, tool = text.partition("__")
        server, tool = server.strip(), tool.strip()
        return [f"{server}__{tool}"] if server and tool and server != "*" else []
    return [f"{text}__*"]


def _file_rules(
    tools: tuple[str, ...],
    pattern: str | None,
    behavior: str,
    settings_folder: Path,
    folder: Path | None,
) -> list[str]:
    if pattern is None or pattern.strip() in ("*", "**"):
        return list(tools)
    paths = _paths(pattern.strip(), settings_folder, allow=behavior == "allow", folder=folder)
    return [rule_to_string(PermissionRuleValue(tool, path)) for tool in tools for path in paths]


def cursor_rule(
    rule: Any,
    behavior: str = "deny",
    settings_folder: Path | None = None,
    folder: Path | None = None,
) -> list[str]:
    """One rule of Cursor CLI (``cli-config.json`` / ``.cursor/cli.json``) as OpenProgram rules."""
    if not isinstance(rule, str):
        return []
    text = rule.strip()
    match = _RULE.fullmatch(text)
    if match is None:
        return []
    name, pattern = match[1], match[2]
    root = settings_folder or Path.home() / ".cursor"
    if name == "Shell":
        return ["bash"] if pattern is None else _shell_rule(pattern)
    if name == "Read":
        return _file_rules(("read",), pattern, behavior, root, folder)
    if name in ("Write", "Edit"):
        return _file_rules(("edit", "write", "apply_patch"), pattern, behavior, root, folder)
    if name == "WebFetch":
        return _web_fetch_rule(pattern)
    if name == "Mcp":
        return [] if pattern is None else _mcp_rule(pattern)
    return []


def cursor_rules(
    rules: Iterable[Any],
    behavior: str,
    settings_folder: Path,
    *,
    folder: Path | None = None,
) -> tuple[list[str], int]:
    """Cursor CLI's rules as OpenProgram rules, and how many of ``rules`` have none."""
    kept: list[str] = []
    left = 0
    for rule in rules:
        here = cursor_rule(rule, behavior, settings_folder, folder=folder)
        kept += [r for r in here if r not in kept]
        left += not here
    return kept, left


def antigravity_rule(
    rule: Any,
    behavior: str = "deny",
    settings_folder: Path | None = None,
    folder: Path | None = None,
) -> list[str]:
    """One rule of Antigravity CLI (``agy`` ``settings.json``) as OpenProgram rules."""
    if not isinstance(rule, str):
        return []
    text = rule.strip()
    if text.startswith("mcp__"):
        return claude_rule(text, behavior, settings_folder, folder=folder)
    match = _RULE.fullmatch(text)
    if match is None:
        return []
    name, pattern = match[1], match[2]
    low = name.lower()
    root = settings_folder or Path.home() / ".gemini" / "antigravity-cli"
    if low in ("command", "run_command", "bash", "shell"):
        return ["bash"] if pattern is None else _shell_rule(pattern)
    if low in ("read_file", "read", "view_file"):
        return _file_rules(("read",), pattern, behavior, root, folder)
    if low in ("write_file", "edit_file", "write", "edit"):
        return _file_rules(("edit", "write", "apply_patch"), pattern, behavior, root, folder)
    if low in ("web_fetch", "webfetch", "read_url_content"):
        return _web_fetch_rule(pattern)
    if low == "mcp":
        return [] if pattern is None else _mcp_rule(pattern)
    return []


def antigravity_rules(
    rules: Iterable[Any],
    behavior: str,
    settings_folder: Path,
    *,
    folder: Path | None = None,
) -> tuple[list[str], int]:
    """Antigravity CLI's rules as OpenProgram rules, and how many of ``rules`` have none."""
    kept: list[str] = []
    left = 0
    for rule in rules:
        here = antigravity_rule(rule, behavior, settings_folder, folder=folder)
        kept += [r for r in here if r not in kept]
        left += not here
    return kept, left


def codex_permission_summary(config: Mapping[str, Any]) -> str:
    """Short human-readable summary of the Codex permission fields that produced a mapped mode."""
    approval, sandbox, reviewer = codex_effective_permission_fields(config)
    parts = [
        f"{key} = {value}"
        for key, value in (
            ("approval_policy", approval),
            ("sandbox_mode", sandbox),
            ("approvals_reviewer", reviewer),
        )
        if isinstance(value, str) and value.strip()
    ]
    return ", ".join(parts)


__all__ = [
    "antigravity_permission_mode",
    "antigravity_rule",
    "antigravity_rules",
    "claude_permission_mode",
    "claude_rule",
    "codex_permission_mode",
    "codex_permission_summary",
    "codex_rules",
    "cursor_rule",
    "cursor_rules",
    "hermes_permission_mode",
    "translated",
]
